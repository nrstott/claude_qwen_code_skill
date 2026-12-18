# Plan: run Qwen4 on a rented AWS GPU

Status: built and reviewed. No GPU machine has been started yet.
Branch: `cloud-gpu-aws`. Last updated 2026-12-16.

## Goal

Someone whose computer can't run Qwen can use the skill with a GPU machine in their own AWS
account. One command starts it and one removes it. Forgetting about it must never lead to a
large bill.

## Decisions

| Topic | Decision | Why |
|---|---|---|
| Cloud | AWS only | GCP and Azure can come later |
| Tool | CloudFormation | Needs no extra provisioning tool, keeps no state file on the laptop, and lets AWS hold an off switch of its own |
| Model | Unsloth `UD-Q3_K_XL` GGUF of Qwen4-35B-A3B | The file already used locally |
| Server | llama.cpp | vLLM calls its GGUF support highly experimental, and it can't load this two-part file as is |
| Machine | `g5.2xlarge` (A10G 24 GB, 32 GB RAM) | $1.21/hour on demand in us-east-1 |
| Full zones | Try the zone with the best placement score first | A failed stack takes AWS over 2 minutes to clean up, so a full zone can't fail fast. A fleet across all zones would start machines without the stack's tag, which the permissions and the off switch rely on. A capacity reservation is one more thing that bills, and some companies block it |
| Saved disks | None | Nothing is left to bill for; every start downloads the model again |
| Spot | Opt-in (`--spot`) | The price moves and differs by zone (about $0.90/hour on 2026-12-16), and AWS can take the machine back mid-task |

Why not the others:

- **Terraform:** its main benefit was covering several clouds, and we are only building AWS.
- **SkyPilot:** it has idle shutdown built in, but is another tool to install, and we would
  still want a separate off switch inside AWS.

## Billing safety

Each layer works without the ones above it.

1. **Price first.** `up` shows the price per hour and per day, then stops. It creates
   nothing unless it is run again with `--yes`.
2. **Idle shutdown.** The machine deletes itself after 20 minutes without a request. This
   timer starts before anything is downloaded. A request still being answered counts as
   busy, however long it takes.
3. **Failed start.** If setup fails or takes over 40 minutes, the machine deletes itself.
4. **Off switch in AWS.** An EventBridge schedule is always set to terminate the machine
   about an hour from now. Every 5 minutes, the machine pushes it back, but only while
   setup is running or the idle timer says it is in use. If the machine freezes or the timer
   breaks, the pushing stops and AWS terminates it within the hour, even with the laptop off.
5. **Checked removal.** `down` deletes everything, then asks AWS whether the machine is
   really gone. If it can't confirm that, or is signed in to another account than the one the
   machine was started in, it fails with a clear warning.

**A busy machine is never stopped for running too long.** So there is no fixed limit on the
total cost: a machine kept busy all day costs about $29. A forgotten one costs about $0.40
after its last request, or up to about $1.20 if it froze. For a hard limit, `--max-hours H`
stops it after that time even if busy. It is off by default.

A program stuck sending requests would count as busy. Tasks started by the skill can't do
that forever, because each has its own time limit (`--minutes`).

When the machine deletes itself, its disk goes with it. What remains is an empty network,
permissions and a used schedule, which cost nothing. The next `up` or `down` removes them.
The plan uses no NAT gateway, load balancer, Elastic IP or saved disk, because those can
keep billing after a machine is gone.

## Access and credentials

- The user signs in with the AWS CLI, for example `aws sso login`. The skill takes only a
  profile name and never asks for, reads or stores a key.
- The machine accepts no incoming connections. llama.cpp listens only on the machine itself,
  and the laptop reaches it through an AWS Session Manager tunnel to `localhost:18434`.
- There is no separate API key. AWS sign-in controls who can open the tunnel. As with
  LM Studio, other programs on the laptop can use the port while it is open.
- The machine's own role covers only what Session Manager needs. The schedule's role can
  terminate only this machine. The machine can change only its own schedule, to push it back.
- Network connections can be recorded in a bucket the user already has (`--flow-logs ARN`), for
  accounts whose rules ask for it. It is off by default.
- Code does leave the laptop, so `qwen_task.py models` must say so and not call the model
  "local".

### What a user needs once

- The AWS CLI and its Session Manager plugin.
- GPU quota of at least 8 vCPUs. New accounts often start at 0, and approval can take days.
- Permissions. An administrator of their own account needs nothing more. Anyone else needs an
  administrator to deploy `cloud/aws-permissions.yaml` once and attach its `qwen-gpu-user`
  policy to them.

That policy covers only the stack named `qwen-gpu`. The person could put any template in that
stack, so the policy also limits what a template can reach: three machine sizes, disks up to
200 GB, Amazon's own images, and only the network that the stack itself created. It doesn't limit
how many machines run; the GPU quota does. The tunnel is port forwarding only, but the person
chooses the machine's startup script, so the machine should be seen as theirs. Starting the machine creates IAM roles, and permission to create any role would amount
to being an administrator. So the policy only allows roles limited by a second policy,
`qwen-gpu-boundary`. `up` looks for that boundary and uses it if the account has it.

## Commands

```
qwen_cloud.py up      [--profile P] [--region R] [--spot] [--idle MIN] [--max-hours H] [--flow-logs ARN] [--yes]
qwen_cloud.py status    is it running, busy or idle, for how long, cost so far, is the tunnel open
qwen_cloud.py connect   reopen the tunnel, for example after the laptop slept
qwen_cloud.py logs      the machine's startup log
qwen_cloud.py down      remove everything and confirm it is gone
```

Before showing the price, `up` checks that:

- the AWS CLI and Session Manager plugin are installed, and the sign-in works
- the account's GPU quota is at least 8 vCPUs (new accounts often start at 0)
- the region offers the machine
- no earlier machine is still running, including in another account or region it has used

`up` then creates the stack, opens the tunnel and waits until the model answers. The first
time, it prints the entry to add to `~/.qwen/settings.json`. It does not edit that file.
After that, tasks use it with `--model qwen4-35b-a3b-aws`.

## Pinned versions

| Item | Version |
|---|---|
| Model | `unsloth/Qwen4-35B-A3B-GGUF` at `3260a77d6f04ad2a5b227b1915b6a1d148140fad`, both files checked by SHA-256 |
| llama.cpp | `ghcr.io/ggml-org/llama.cpp:server-cuda-v1.1.1` at `sha256:e401af28fa80f68225d6190cec7e7d4c2743bb14cbfa0ec201a36abf12a4a620` |
| Machine image | Latest AWS Deep Learning Base GPU image (Amazon Linux 2023), which includes the NVIDIA driver |

The machine image is not pinned, so that it gets security updates.

## Files

| File | Contents | Written by |
|---|---|---|
| `qwen-subagent/cloud/aws.yaml` | CloudFormation template, with the startup script and idle timer | Claude, because it controls access and billing |
| `qwen-subagent/cloud/aws-permissions.yaml` | Policies for users who are not administrators | Claude |
| `qwen-subagent/scripts/qwen_cloud.py` | The commands above; standard library only | Qwen, reviewed line by line |
| `tests/test_qwen_cloud.py` | Tests using a fake `aws` command | Qwen, reviewed |
| `tests/test_cloud_template.py` | Tests for the template's safety rules and the idle timer | Claude |
| `qwen-subagent/scripts/qwen_task.py` | `models` labels the AWS model correctly | Claude |
| `SKILL.md`, `README.md` | How to use it, its cost, and that Claude must ask before every `up --yes` | Claude |

## Steps

- [x] Choose the cloud, tool, model and machine
- [x] Look up versions and prices
- [x] Write the template, startup script and idle timer; check with `cfn-lint` and `shellcheck`
- [x] Write the permissions template
- [x] Write `qwen_cloud.py` and its tests
- [x] Update the label, skill instructions and README
- [x] Independent review, and fixes for what it found
- [x] First test on AWS: start, use, reconnect and `down` (2026-12-17, about $1)
- [x] Try the zones most likely to have a machine first, by AWS's placement score
- [x] Trigger the automatic shutdowns on AWS: idle, off switch and failed setup (2026-12-17, about $1)
- [x] See the machine's own `--max-hours` limit work (2026-12-17)
- [x] Repeat the test as a user with only the `qwen-gpu-user` policy, on a spot `g7.2xlarge` (2026-12-17, under $1); it lacked nothing
- [ ] Merge and push (needs approval)

## What the AWS test must answer

The first test on AWS, as an administrator with a `g5.2xlarge` on demand in us-east-1, answered most of them:

| Question | Answer, or current belief |
|---|---|
| Does 250k context fit in 24 GB? | **Yes**, with about 600 MB to spare. With 234,549 tokens loaded it found a number hidden a third of the way in |
| How fast is it? | **86 tokens/s** on a short prompt, 50 after 120k tokens and 35 after 235k. It reads 2,200 to 2,600 tokens/s |
| How long does a start take? | **5 to 6 minutes** from launch to ready, but `g5.2xlarge` was scarce: 11 of 15 attempts that day found a full zone, at 6 to 7 minutes each. The three full starts took 26, 33 and 39 minutes |
| Does this llama.cpp version run this file well on an A10G? | **Yes**, including tool calls and a small coding task through the skill |
| Does every shutdown layer work? | **Yes.** With `--idle 5`, an 8-minute reply wasn't cut off, and the machine deleted itself 6 minutes after it ended. The AWS off switch ended a busy machine within a minute of its time. A wrong model checksum made setup fail, and the machine deleted itself. The machine's own `--max-hours` limit stopped a busy machine 47 minutes before the off switch was due. (Normally both are set to the same time, and either may win) |
| Does the tunnel survive one long reply? | **Yes**, when it streams: 135,000 tokens over 36 minutes, without a break. A reply that doesn't stream for over 20 minutes wasn't tried |
| Is the `qwen-gpu-user` policy enough? | **Yes.** A role with only that policy started a spot machine, used it, reconnected, interrupted a start with Ctrl-C, and removed both an ended and a running machine. A shell on the machine and remote commands were refused |
| Is `g7.2xlarge` a good choice? | **Yes**, on spot: $0.82 to $0.87 an hour, and both starts found a machine in the first zone. It writes 116 tokens/s on a short prompt, 62 after 118k tokens and 42 after 230k, reads 3,500 to 4,000 tokens/s, and has 32 GB, of which the full context uses 22. On demand it costs $2.52 |
| Can you start again right after `down`? | **Not always.** AWS counts a removed spot machine against the quota for a while, and a quota of 8 vCPUs has room for one machine. A start 6 minutes after the first machine ended was refused; one 17 minutes after it worked. `up` now explains this |
| Do flow logs start with that policy? | **Yes**, with the bucket's policy already in place |

## Not in this version

- GCP and Azure
- Saved disks for faster starts
- More than one machine, or several workers sharing one
- Searching other regions when GPUs are sold out; `up` reports it and suggests `--region`
- A guide to hosted Qwen4 APIs, which cost less per token but don't list this exact file
