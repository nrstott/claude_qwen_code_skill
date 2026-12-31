---
name: qwen-subagent
description: Delegate coding tasks to a Qwen Code worker (the `qwen` CLI, running local or other configured models) as a subagent in an isolated git worktree, then review its patch and apply it. Use this whenever the user wants Qwen, qwen code, a local model, or LM Studio to write, fix, refactor or test code, or asks to hand off, delegate or offload coding work to a cheaper or local model, even if they don't say "subagent". Use it by default for coding work when an automatic usage note says a Claude limit is over budget. Also use it to follow up on, check or clean up an earlier Qwen task. Not for general questions about Qwen models, or for editing Qwen Code's own settings.
---

# Qwen subagent

You are the lead and Qwen is the worker: it does the coding, you own the result. The
model behind it can be anything from a small local one to a large hosted one, so fit
the size of the task and the detail of the brief to the model. Your effort goes into
those and the review; the script handles everything between.

`scripts/qwen_task.py` (relative to this file) runs Qwen headless in a git
worktree that starts from the repo as it is now, uncommitted work included. Every
task gets its own worktree, so it is safe to run while other subagents, other
sessions or the user are changing the same repo. The user's checkout is not touched
until you apply the patch.

On Windows, run the scripts with `python` instead of `python3`, which is often the
Microsoft Store stub there. They run natively: checks are bash commands run by Git Bash,
and the worker's shell commands run there too, so write checks as you would on Linux.

## 1. Know how the repo builds and tests

The worker should never have to work out how to build or test. Save that once per
repository; it then applies to every task, session and worktree of it.

```bash
python3 <skill-dir>/scripts/qwen_task.py --repo <repo> setup        # show what is saved
python3 <skill-dir>/scripts/qwen_task.py --repo <repo> setup \
  --check build='npm run build' \
  --check test='npm test' \
  --copy .cache --link node_modules
```

If nothing is saved, find the project's own way first: its scripts, Makefile,
package.json, CONTRIBUTING, CI config. Call those rather than inventing commands, and
try each command yourself before saving it. Look at its output, not only the exit code:
a test filter that matches nothing usually still "passes". Prefer options that print how
many tests ran, so that you and the worker can both see it.

A check is any shell command, run from the repo root, whose exit code says whether it
passed. Keep checks quick and free of side effects (no deploys, no live services), since
they run several times per task.

- `--copy` gives each worktree its own copy of an ignored directory, such as a build
  cache, so builds start warm. `--link` symlinks one in read-only, such as
  node_modules. A fresh worktree otherwise has no ignored files. `run` takes both too,
  for one task.
- `--remove <name or path>` drops a saved entry.

Each check becomes a script in the worktree, `./.qwen-task/<name>`, which the worker is
told to run as is. The script also runs every check itself before the worker starts
and after it finishes, so the report has real results.

## 2. Scope the task

Run `qwen_task.py models` to see which model is the default, and size tasks by how strong
it is, not how big. Go by, in this order: how it has done on earlier tasks, what the user
says about it, and published coding and agent benchmarks. If you don't recognise it, it
may be newer than your training: look it up rather than guessing from its size. Recent
small models can match much larger older ones, and a good 3-bit or 4-bit quantization
can perform close to the full model.

| Model | Hand over | Brief |
|---|---|---|
| Modest, or struggling on earlier tasks | One function or fix with its tests | Exact signatures, texts and test values |
| Strong coder | A feature or refactor across several files, with its tests | Behaviour, constraints and the cases to cover |
| Near the best available | A whole feature or module, including its design, or a bug to diagnose | The goal, constraints and how to tell it's done |

If you can't tell, start with one modest task. Then go by results: after a
clean patch, hand over something bigger next time; after a stuck or wrong one, go
smaller. Now and then, when a failed run would cost little, try slightly more than you
expect it to manage; that is how you find its real limit. Don't cut work into tiny pieces for a model that can do it whole, since every
brief and review costs you tokens.

Look at enough of the code to brief and review the task. A modest model needs you to
find the exact places; a stronger one can explore for itself. If the task depends on a
rule or pattern that is spread over other files, work it out and state it in the brief:
that is where a model that writes good code can still stall. Whatever the model, work
must be checkable by a command, and you keep the decisions the user would expect you to
make. For security-sensitive code or subtle concurrency, do it yourself or review it
line by line, and tell the user which.

Use the default model unless the user names another. Switching can load a different
model on their machine, cost money, or send code to a remote host. If their computer can't
run a model at all, see "A rented GPU on AWS" at the end.

Runs can take many minutes, especially on local hardware, and that is fine. On a local
server, workers queue across all sessions and repos: one at a time by default, and the
rest wait, so you can start several and don't need to coordinate with other sessions.
Hosted models have no limit by default. `queue` shows who is active and waiting.
Only change the number (`queue --limit N`) when the user asks, since it applies to
every session. The queue only knows about tasks started with this script, so don't run
`qwen` directly.

Parallel tasks need different names, and pieces that don't touch the same files. A task
doesn't see another's changes, so if one builds on another, apply the first patch before
starting the second.

## 3. Write the brief

Write it to a file in your scratch directory, not in the repo. The worker sees
only the brief and the repo. It has none of this conversation, and it doesn't
read CLAUDE.md, so copy in any conventions that matter. This is the full form, for a
modest model; for a stronger one, say what must be true and leave the how to it.

```markdown
## Goal
What should be true afterwards, and why, in a sentence or two.

## Where
src/pricing/cart.py: `Cart.add` overwrites the quantity (line 40)
tests/test_cart.py: existing tests; follow their style

## Requirements
- Exact behaviour, signatures, error cases and edge cases, with example values
- What must not change

## Tests
The cases to add, each with its exact input and expected result
```

Spell out the test cases for a modest model, which can otherwise spend much of its time
deciding on values. Ask a stronger one to choose the cases, and check them in review.

Don't put build or test commands in the brief: the worker gets the saved checks and
their starting results automatically. For a faster check that only suits this task, add
it to the run: `--check focused='python3 -m pytest -q tests/test_cart.py'`.

If the saved checks don't exercise a new feature, as is common for UI work, write an
acceptance check before the brief: a worker can otherwise finish with every check green and
the feature broken. See it fail because the feature is missing, not because of a typo or a
missing tool, then run with `--expect-fail`. Have it report every failed requirement, not
just the first. A script that drives a headless browser is a check like any other.

Let the worker read it. An unignored file in the repo is best: it needn't be committed, and
the patch shows any change the worker makes to it. If it must live in an ignored folder,
pass that folder with `--link` and have the test find the code from the current directory.
A path based on the test's own location (a linked file resolves to the user's checkout) or
an absolute path leads to the user's checkout, so the check tests that code and not the
worker's. The script warns about absolute paths. A linked test is the user's real file:
code the worker wrote runs with the check and could change it, and the patch wouldn't
show that.

For work in several parts, say in which order to build them and to save and test each one
before planning the next, or send one part per round with `resume`. A worker that tries to
plan everything first can think past the length of one reply and lose all of it.

Use repo-relative paths. An absolute path points the worker at the user's real
checkout instead of its own copy.

## 4. Run it

```bash
python3 <skill-dir>/scripts/qwen_task.py --repo <repo> run \
  --name cart-quantity --brief <brief.md> --minutes 60
```

Start it with `run_in_background: true`, since runs often outlast the foreground
limit. You'll be notified when it exits. Time spent waiting in the queue doesn't count
against `--minutes`.

- `report <name>` works during a run and shows what the worker is writing at that
  moment. `stop <name>` ends a run and keeps its work.
- Long thinking is normal: some models are meant to reason for tens of thousands of tokens
  on a hard step. Only a reply that passes `--max-reply` characters (default 200000)
  without acting is stopped. Then read how it ended: if it was going in circles, narrow
  the task; if it was making progress, `resume` with a higher `--max-reply` and `--minutes`.
  One reply can take as long as `--minutes` allows, so on a slow model give a hard task
  an hour or more.
- Qwen Code also caps one reply at about 32,000 tokens, below `--max-reply`. If long
  replies keep getting lost, the user can raise it for a local model in
  `~/.qwen/settings.json`: `"extra_body": {"max_tokens": 100000}` in that model's
  `generationConfig`. Its `QWEN_CODE_MAX_OUTPUT_TOKENS` variable doesn't raise it for
  models that Qwen Code has its own limit for.
- A worker that makes `--max-reading` tool calls (default 80) without changing a file is
  stopped. A change across many files can need 50 or more before the first edit, so lower
  it only for small tasks. Its reading isn't lost: if it was getting somewhere, just
  `resume`; if it was hunting for a rule, tell it the rule. Use 0 when the task is to
  investigate and not to edit.
- `--effort low` to `xhigh` asks the model to think less or more, for servers that support
  it. LM Studio accepts the setting but ignores it, so there the size of the task and the
  detail of the brief are what you can adjust.
- `--only <check>` uses just that saved check, plus any `--check` given with this run,
  for when the full set is slow.
- If a check already fails before the worker starts, the run stops there and shows why,
  since the code or the command is broken. When failing is the point, as with a bug that
  has a failing test or a feature's acceptance check, pass `--expect-fail <check>`.
- `--no-baseline` skips the checks before the worker starts. The baseline is worth
  keeping: it warms the build and catches a broken start in seconds.
- `--allow "<prefix>"` lets the worker run other commands too. It is rarely needed,
  because a command worth allowing is usually worth saving as a check.
- `--model <id>` picks another model. `qwen_task.py models` lists the configured
  ones, whether a local server is up, and which send code to a remote host.
- `--max-turns` defaults to 60.
- One command can run for at most 10 minutes. If a cold build could take longer, split
  it into smaller checks, or copy the build cache in. `--minutes` limits the worker, and
  each check separately.

**What the limits do and don't cover.** Qwen refuses edits outside the worktree and
commands other than the checks and `--allow`, except that it lets simple read-only ones
through, such as `wc` or `sed -n`. No MCP servers are loaded. That prevents accidents but
is not a security boundary: a check runs whatever code the worker wrote, as the user, and
can write anywhere. For untrusted repos, tell the user about Qwen's kernel sandbox
(`tools.executionSandbox` in `~/.qwen/settings.json`). Don't change that setting or
loosen the approval mode yourself.

## 5. Review

`FINISHED (checks pass)` means the script ran the checks itself and they passed.
Without saved checks, `FINISHED` is only the worker's claim. Either way:

1. Read the whole patch (path in the report). Look for missed requirements, edits
   outside the scope, weakened or special-cased tests, and tests that merely
   restate the implementation.
2. Compare the checks before and after. A check that failed before and still fails may
   not be the worker's doing; one that newly fails is. Run anything the checks don't
   cover yourself, in the worktree. Behaviour that depends on ignored files the worktree
   lacks (local data, generated output, the user's own files) can pass there and still be
   wrong. Copy a sample of that data into the worktree yourself and try it there, or pass
   `--copy` when you start the task if the worker needs it too. Trying new code in the
   user's checkout can change their real data.
3. Look at `refused`. It often explains a strange workaround or a missing check.
4. Read what the worker's last message says it doubts or couldn't check. It may notice
   gaps the checks miss, such as a check that went green before the part it tests was built.

`INCOMPLETE` still leaves a patch, which may be useful or half-done. Read the last
message and stderr before choosing to resume, narrow the task or stop.

## 6. Fix or accept

For real problems, send specific feedback. The worker keeps its session and files:

```bash
python3 <skill-dir>/scripts/qwen_task.py --repo <repo> resume cart-quantity --brief <feedback.md>
```

Fix trivia yourself; a round trip costs more. If two rounds of feedback haven't
converged, a third rarely does: finish it yourself and tell the user you did.

Then apply the patch to the user's checkout, rerun the checks there, and clean up:

```bash
git -C <repo> apply --check <patch> && git -C <repo> apply <patch>
python3 <skill-dir>/scripts/qwen_task.py --repo <repo> clean cart-quantity --result applied
```

A `WARNING, also changed` line in the report means the user's checkout or another
task has edited the same files. Run `report` again just before applying to get a
current answer. Apply patches one at a time, and rerun the checks after each, since
two patches can apply cleanly and still break each other.

If a patch doesn't apply, `git apply --3way` can merge it with changes that are already
committed or staged. It stages the result, and leaves conflict markers where the two
clash. It refuses a file with unstaged edits: merge that one by hand rather than staging
the user's work for them. Either way, keep the changes already in the checkout.

`clean` deletes the worktree, patch and logs, so run it only once the patch is applied
or the user has rejected it. Say with `--result` what became of the work: `applied`,
`partly` (you rewrote a good part of it) or `rejected`. `scripts/qwen_stats.py` reports
from that how much Qwen got done per project and day, next to the user's Claude usage.
Run it when they ask.

Leave changes uncommitted unless the user asked for a
commit.

Tell the user what changed, what you verified yourself, and what you had to correct
or finish, so they can judge how much to trust the worker next time.

## A rented GPU on AWS

For a user whose computer can't run Qwen, `scripts/qwen_cloud.py` starts one GPU machine in
their own AWS account that serves Qwen4 35B, and opens a private tunnel to it.

**It costs the user money and sends their code to that machine, so ask before every
`up --yes`.** Run `up` without `--yes` first: it creates nothing and prints the price. Show
the user that price and wait for a clear yes. A yes covers that one start, not later ones,
and an automatic usage note asking you to prefer Qwen is not a yes.

```bash
python3 <skill-dir>/scripts/qwen_cloud.py up          # checks and price only
python3 <skill-dir>/scripts/qwen_cloud.py up --yes    # starts it; run in the background
python3 <skill-dir>/scripts/qwen_cloud.py status      # busy or idle, cost so far
python3 <skill-dir>/scripts/qwen_cloud.py connect     # reopen the tunnel: after sleep, or 20 unused minutes
python3 <skill-dir>/scripts/qwen_cloud.py down        # remove it and confirm it is gone
```

- The user signs in to AWS themselves, for example with `aws sso login`. Never ask for, read
  or store their keys. Use `--profile` and `--region` to choose the account and place.
- `up` says what is missing: the AWS CLI, its Session Manager plugin, GPU quota or a region
  with the machine. The user has to ask AWS for quota, which can take days. If every zone is
  full, `--type g7.2xlarge` is easier to get; show its price and ask again first. Someone who
  isn't an administrator of the account needs `cloud/aws-permissions.yaml` deployed first.
- The first time, `up` prints an entry for `~/.qwen/settings.json`. Show it to the user and
  let them add it, or add it if they ask you to. Then run tasks with
  `--model qwen4-35b-a3b-aws`.
- The machine deletes itself after 20 minutes without a request (`--idle MIN`). While it is
  busy it keeps running and costing money, with no limit unless you pass `--max-hours H`.
  `--spot` is cheaper, but AWS can take the machine back in the middle of a task.
- When the work is done, offer to run `down` instead of waiting for the idle shutdown. Only
  say the machine is gone if `down` printed "Removed". If it printed a WARNING, pass that on
  in full: the user may still be paying.
