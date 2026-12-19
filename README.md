# qwen-subagent

A Claude Code skill that lets Claude hand coding tasks to Qwen Code, the `qwen` CLI,
running a local or hosted model. The worker codes in an isolated git worktree; Claude
reviews its patch before it is applied to your checkout.

## How it works

1. Claude writes a brief: the goal, where, requirements and test cases. Qwen sees only
   the brief and the repository, not your conversation.
2. `qwen_task.py` snapshots the repo as it is now, uncommitted work included, into its own
   git worktree, and runs your saved build and test checks there.
3. Qwen Code runs headless in that worktree with a restricted tool set: edits stay inside
   the worktree, and only the saved checks and simple read-only commands may run, under
   time, turn and reply limits. When it ends, the script runs the checks again.
4. The result is a patch plus a report: status, diff stat, check results before and after,
   commands run, anything refused. Claude reads the whole patch and weighs that evidence.
5. If it holds up, Claude applies the patch with `git apply`, reruns the checks in your
   checkout, and records what became of the task for the stats.

## What you need

- Linux, or Windows 10 or 11 (see [Windows](#windows)).
- Python 3.9 or later; standard library only.
- git: tasks run in git worktrees, so your project must be a git repository. On Windows,
  Git for Windows, whose Git Bash runs the checks.
- Claude Code.
- The `qwen` command on PATH with at least one model configured — local (such as LM Studio)
  or hosted. If your computer can't run one, you can [rent a GPU on AWS](#optional-no-gpu-rent-one-on-aws).

## Install

Clone it and link the skill folder into Claude Code's skills directory, using the full path
to your clone:

```bash
git clone https://github.com/nrstott/claude_qwen_code_skill.git
ln -s /full/path/to/claude_qwen_code_skill/qwen-subagent ~/.claude/skills/qwen-subagent
```

On Windows, in cmd.exe, a junction does the same and needs no administrator rights:

```bat
mklink /J "%USERPROFILE%\.claude\skills\qwen-subagent" "C:\full\path\to\claude_qwen_code_skill\qwen-subagent"
```

The link keeps that absolute path: move or delete the clone and Claude Code can no longer
find the skill. Create the link again after moving it.

### Windows

The scripts run natively on Windows; nothing needs WSL. What differs:

- Run them with `python` (or `py`), not `python3`, which is often the Microsoft Store stub.
- Checks are bash commands, as on Linux, run by Git Bash. Qwen's own shell commands run
  there too: the script points Qwen Code at Git Bash, so the worker runs the checks
  exactly as on Linux. Windows paths work in a check, such as `.venv/Scripts/python -m pytest`.
- `--link` makes a junction for a folder, since symlinks need Developer Mode. `clean`
  removes the junction before the worktree, so it never deletes into your checkout.
- `qwen` may be a `.cmd` launcher, from the standalone installer or npm. The script starts
  the Node script behind it directly, because cmd.exe would mangle the worker's instructions.
- The queue's slot is a file lock that Windows can't hand to the worker. If `qwen_task.py`
  itself is killed mid-run, its slot frees at once, and the next worker can start while the
  old one finishes. `stop` ends both properly.

## Use

Ask Claude in plain words:

- "Use Qwen to add CSV export to the reports page, with tests."
- "Hand this refactor of the payment module to my local model, and review its work."

Claude writes the brief, runs `qwen_task.py` and applies the reviewed patch. Once per
repository you can save how it builds and tests; those are used for every task:

```bash
python3 qwen-subagent/scripts/qwen_task.py --repo . setup \
  --check build='npm run build' \
  --check test='npm test'
```

Each check becomes a worktree script the worker runs as is, and the script itself runs every
check before and after each task. `setup` with no flags shows what is saved; `--remove NAME`
drops an entry. `qwen_task.py models` lists the configured models and whether local servers
are up.

## Optional: no GPU? Rent one on AWS

If your computer can't run Qwen, `qwen_cloud.py` can start a GPU machine in an AWS account
that serves Qwen4 35B (Unsloth's `UD-Q3_K_XL` file, with llama.cpp). AWS charges by the hour
while it runs, and nothing when it is gone.

There are two parts. An administrator of the AWS account prepares it once, and then each
person sets up their own computer. If the account is yours, do both.

### For administrators: prepare the AWS account

You do this once for each account and region. It starts nothing and costs nothing.

1. Choose the account that will pay, and a region that has the machine, such as us-east-1.
2. Ask AWS for GPU quota in that region: at least 8 vCPUs of "Running On-Demand G and VT
   instances", in the Service Quotas console or with the command below. New accounts often
   start at 0, and approval can take days. For `--spot`, also ask for "All G and VT Spot
   Instance Requests" (`L-3819A6DF`).

   ```bash
   aws service-quotas request-service-quota-increase --service-code ec2 \
     --quota-code L-DB2E81BA --desired-value 8
   ```

3. Give the people who aren't administrators permission. This creates two policies:

   ```bash
   aws cloudformation deploy --stack-name qwen-gpu-permissions \
     --capabilities CAPABILITY_NAMED_IAM \
     --template-file qwen-subagent/cloud/aws-permissions.yaml
   ```

   Attach the `qwen-gpu-user` policy to each person's user or role. With IAM Identity Center,
   add it to their permission set as a customer managed policy of that name. Leave
   `qwen-gpu-boundary` alone: it limits the roles that the machine itself gets.
4. If your account needs network logs, choose an S3 bucket for them and give it
   [the policy AWS needs](https://docs.aws.amazon.com/vpc/latest/userguide/flow-logs-s3-permissions.html).
   Otherwise AWS writes one itself, which can replace the bucket's own policy. Tell each
   person the bucket's ARN, for `--flow-logs`.
5. Tell each person the account, the region and how to sign in.

What the policy allows: GPU machines of three sizes, from Amazon's own images, in a network
that the tool creates, and nothing the account already has. It doesn't limit how many
machines; the GPU quota does. 8 vCPUs is room for one.

### For users: set up your computer and use it

**Set up once.**

1. Install [Qwen Code](https://github.com/QwenLM/qwen-code), which gives you the `qwen`
   command, and this skill as above. You don't need a model yet.
2. Install the AWS CLI v2 and its
   [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html).
3. Sign in to the account your administrator prepared, for example with `aws sso login`.

**Each time you want to work.**

```bash
aws sso login                                      # or however you sign in to AWS
python3 qwen-subagent/scripts/qwen_cloud.py up     # checks and price; creates nothing
python3 qwen-subagent/scripts/qwen_cloud.py up --yes
python3 qwen-subagent/scripts/qwen_cloud.py down   # removes it and confirms it is gone
```

1. Run `up`. It checks the setup, says what is missing and shows the price. Add `--profile`
   and `--region` if they aren't your defaults, and `--flow-logs ARN` if your administrator
   gave you one.
2. Run `up --yes`. The machine is ready about 6 minutes after AWS has one free; each zone
   that is full adds about 6 more.
3. The first time, `up --yes` prints an entry for `~/.qwen/settings.json`. Add it to that file,
   or save it as the file if you have none. It adds the model `qwen4-35b-a3b-aws`.
4. Ask Claude as usual, and say to use the AWS model: "Use Qwen on AWS to add CSV export, with
   tests." Claude runs the task with `--model qwen4-35b-a3b-aws`. You can also ask Claude to
   start and remove the machine; it shows you the price and waits for your yes.
5. Run `down` when you are done, or let the machine delete itself after 20 idle minutes.

`status` shows whether it is busy and the cost so far, and `logs` shows the startup log.
`connect` reopens the tunnel, which closes when your laptop sleeps and, by AWS's default, after
20 minutes without use. The machine doesn't stop when the tunnel does.

`down` says "Removed" only when AWS confirms that no machine is left in the account and region
where `up` started it. If it prints a warning instead, you may still be paying.

If `up --yes` says the quota has no room, a machine was probably removed in the last few
minutes: AWS goes on counting it for 10 minutes or more. Wait and try again.

**Sharing with colleagues.** There is one machine for each AWS account and region, not one
for each person. If a colleague's machine is already running there, `up` says so and stops;
run `connect` to use theirs, and add the same settings entry, which only `up --yes` prints.
It answers one request at a time, so your tasks wait for each other. Any of you can remove it
with `down`, even while someone else is using it.

### Cost and security

**Cost.** The default `g5.2xlarge` is about $1.21 an hour in us-east-1; `up` looks up the
current price for your region. `--spot` is cheaper, but AWS can take the machine back during a
task. If every zone is out of `g5.2xlarge`, try `--type g7.2xlarge`, a faster and easier to
find machine: $2.52 an hour, or about $0.85 with `--spot` (December 2026). The machine deletes
itself after 20 minutes without a request. A busy one is never stopped, so there is no fixed
limit on the cost: about $29 for a full day. `--max-hours H` sets one. A schedule in AWS also
removes the machine within about an hour if it freezes, even when your laptop is off.

**Security.** The skill uses your AWS sign-in and never reads or stores a key. The machine
accepts no incoming connections; your laptop reaches it through an AWS Session Manager tunnel.
Your code and prompts are sent to that machine, and other programs on your laptop can use the
port while the tunnel is open. If your account needs network logs, `--flow-logs ARN` (or
`QWEN_CLOUD_FLOW_LOGS`) records the machine's connections in the S3 bucket your administrator
prepared.

## Optional: usage nudge

Claude Code reports your 5-hour and weekly usage limits only to the status line, so nothing
else can see them. `usage_nudge.py` has two halves that share a file: as the status line it
shows usage and saves the numbers; as a hook on every prompt it reads them back and adds a
note asking Claude to prefer Qwen for coding work while you are over budget. On any problem
both print nothing and succeed, so they never get in the way of a session.

Add both to `~/.claude/settings.json`:

```json
{
  "statusLine": {"type": "command",
    "command": "python3 ~/.claude/skills/qwen-subagent/scripts/usage_nudge.py statusline"},
  "hooks": {
    "UserPromptSubmit": [
      {"hooks": [{"type": "command",
                  "command": "python3 ~/.claude/skills/qwen-subagent/scripts/usage_nudge.py hook"}]}
    ]
  }
}
```

The note appears when a limit goes too fast: above 80% of the 5-hour limit used with more
than an hour left, or above these weekly percentages depending on days until reset — 4 or
more days out: 50%; 3–4 days: 65%; 2–3 days: 75%; fewer than 2: 85%. Change them in
`FIVE_HOUR_PERCENT`, `FIVE_HOUR_LEFT` and `SCHEDULE` at the top of `usage_nudge.py`.

## The report

```bash
python3 qwen-subagent/scripts/qwen_stats.py            # last 7 days, the default
python3 qwen-subagent/scripts/qwen_stats.py --days 30  # a longer window
python3 qwen-subagent/scripts/qwen_stats.py --project my-app
```

The first table has one row per project, most hours first, then a total: tasks each had and
what became of them (applied, partly used, rejected, or no result recorded yet), lines added
and removed in patches applied or partly used, worker hours, tokens written. Runs started
directly with `qwen` outside any worktree are left out and counted separately.

The second table has one row per day: Claude's weekly usage percentage and its growth that
day, next to Qwen's hours and lines used — so you can see whether delegating saves your
Claude budget. Both read the run log Qwen Code keeps in `~/.qwen` plus what this skill leaves
in `~/.cache/qwen-subagent`; broken data never fails the report and bad lines are skipped.

## Limits

- It is not a security sandbox. Qwen Code refuses edits outside the worktree and most
  commands other than the saved checks, but that prevents accidents only: a check runs whatever code
  the worker wrote, as your user, and can write anywhere. For untrusted repositories there is
  Qwen Code's kernel sandbox (`tools.executionSandbox` in `~/.qwen/settings.json`).
- Workers take turns on a model server: on a local server one runs at a time by default and
  the rest wait, across all sessions and repos. `qwen_task.py queue` shows who is active or
  waiting; change that with `queue --limit N`, where 0 means no limit — it applies to every
  session. Hosted models have no limit by default.
- LM Studio accepts `--effort` but ignores it; there the size of the task and the detail of
  the brief are what you can adjust.

## Tests

Each test builds a throwaway git repository and a fake `qwen` command in temporary
directories, so your real home folder is never touched. They need nothing installed; run
them from the repository root:

```bash
python3 -m unittest discover -s tests
```

On Windows, run `python -m unittest discover -s tests` instead. A few tests are skipped
there, each saying why: the scripts in the AWS template run only on the Linux machine, and
Windows has no SIGHUP, catchable SIGTERM or POSIX file modes.

## License

MIT. See [LICENSE](LICENSE).
