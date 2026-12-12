---
name: qwen-subagent
description: Delegate coding tasks to a Qwen Code worker (the `qwen` CLI, running local or other configured models) as a subagent in an isolated git worktree, then review its patch and apply it. Use this whenever the user wants Qwen, qwen code, a local model, or LM Studio to write, fix, refactor or test code, or asks to hand off, delegate or offload coding work to a cheaper or local model, even if they don't say "subagent". Use it by default for coding work when an automatic usage note says a Claude limit is over budget. Also use it to follow up on, check or clean up an earlier Qwen task. Not for general questions about Qwen models, or for editing Qwen Code's own settings.
---

# Qwen subagent

You are the lead; Qwen is a junior worker. It types, you own the result. The
worker is usually a much smaller model than you: good at well-specified changes,
weak at design, ambiguity and judging its own work. So you spend effort in two
places, the brief and the review, and the script handles everything between.

`scripts/qwen_task.py` (relative to this file) runs Qwen headless in a git
worktree that starts from the repo as it is now, uncommitted work included. Every
task gets its own worktree, so it is safe to run while other subagents, other
sessions or the user are changing the same repo. The user's checkout is not touched
until you apply the patch.

## 1. Know how the repo builds and tests

The worker should never have to work out how to build or test. Save that once per
repository; it then applies to every task, session and worktree of it.

```bash
python3 <skill-dir>/scripts/qwen_task.py --repo <repo> setup        # show what is saved
python3 <skill-dir>/scripts/qwen_task.py --repo <repo> setup \
  --check build='cabal build --project-dir=jc all' \
  --check test='cabal test --project-dir=jc --test-show-details=failures' \
  --copy jc/dist-newstyle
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
  node_modules. A fresh worktree otherwise has no ignored files.
- `--remove <name or path>` drops a saved entry.

Each check becomes a script in the worktree, `./.qwen-task/<name>`, which the worker is
told to run as is. The script also runs every check itself before the worker starts
and after it finishes, so the report has real results.

## 2. Scope the task

Look at the relevant code first; you can't brief or review what you haven't seen.
Delegate pieces that have a clear spec, touch a few files, and can be checked by
a command. Split larger work into such pieces and make the design decisions
yourself. Go small with a local model: one function with its tests is a good size, and
two in one brief has already been enough to get one stuck. If the user asked for Qwen but a piece is a poor fit (subtle
concurrency, security-sensitive code, an unclear spec), say so and suggest doing
that piece yourself.

Small tasks take minutes on a local model. Workers queue for it across all sessions
and repos: one at a time by default, and the rest wait, so you can start several and
don't need to coordinate with other sessions. `queue` shows who is active and waiting.
Only change the number (`queue --limit N`) when the user asks, since it applies to
every session. The queue only knows about tasks started with this script, so don't run
`qwen` directly.

Parallel tasks need different names, and pieces that don't touch the same files. A task doesn't see another's changes, so if one builds
on another, apply the first patch before starting the second.

## 3. Write the brief

Write it to a file in your scratch directory, not in the repo. The worker sees
only the brief and the repo. It has none of this conversation, and it doesn't
read CLAUDE.md, so copy in any conventions that matter.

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

Spell out the test cases. Left to invent them, a small model can spend most of its time
deciding on values.

Don't put build or test commands in the brief: the worker gets the saved checks and
their starting results automatically. For a faster check that only suits this task, add
it to the run: `--check focused='python3 -m pytest -q tests/test_cart.py'`.

Use repo-relative paths. An absolute path points the worker at the user's real
checkout instead of its own copy.

## 4. Run it

```bash
python3 <skill-dir>/scripts/qwen_task.py --repo <repo> run \
  --name cart-quantity --brief <brief.md> --minutes 20
```

Start it with `run_in_background: true`, since runs often outlast the foreground
limit. You'll be notified when it exits. Time spent waiting in the queue doesn't count
against `--minutes`.

- `report <name>` works during a run and shows what the worker is writing at that
  moment. `stop <name>` ends a run and keeps its work.
- A reply that passes `--max-reply` characters (default 60000) without acting is stopped
  automatically. The model was overthinking, so retry with a smaller task, not a higher
  limit.
- `--only <check>` uses just that saved check, plus any `--check` given with this run,
  for when the full set is slow.
- If a check already fails before the worker starts, the run stops there and shows why,
  since the code or the command is broken. When failing is the point, as with a bug that
  has a failing test, pass `--expect-fail <check>`.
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
   cover yourself, in the worktree.
3. Look at `refused`. It often explains a strange workaround or a missing check.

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
python3 <skill-dir>/scripts/qwen_task.py --repo <repo> clean cart-quantity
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
or the user has rejected it. Leave changes uncommitted unless the user asked for a
commit.

Tell the user what changed, what you verified yourself, and what you had to correct
or finish, so they can judge how much to trust the worker next time.
