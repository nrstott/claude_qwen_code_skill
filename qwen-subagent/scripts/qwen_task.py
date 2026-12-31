#!/usr/bin/env python3
"""Run Qwen Code headlessly as a coding subagent in an isolated git worktree.

  qwen_task.py models
  qwen_task.py setup  [--check NAME=COMMAND]... [--copy PATH]... [--link PATH]...
  qwen_task.py run    --name SLUG --brief FILE [--check NAME=COMMAND]...
  qwen_task.py resume SLUG --brief FILE [--allow CMD]...
  qwen_task.py report SLUG     (also while it runs)
  qwen_task.py stop   SLUG
  qwen_task.py clean  [--result applied|partly|rejected] SLUG
  qwen_task.py queue  [--limit N]

Every task starts from a snapshot of the repo as it is now, including
uncommitted and untracked (not ignored) files. The repo itself is never
modified: the result is a patch for the caller to review and apply.

`setup` saves how to build and test a repo, once, for all its worktrees. Each
check becomes a script the worker can run, and this program runs the checks too,
before and after the worker.

Workers take turns on a model server: across all sessions and repos, only --limit of
them use it at once (1 by default for a local server) and the rest wait.

Runs on Linux, and natively on Windows with Git for Windows: there the checks and the
worker's shell commands run in Git Bash, so the same check commands work on both.
Standard library only.
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

WINDOWS = os.name == "nt"
if WINDOWS:
    import ctypes
    import msvcrt
else:
    import fcntl

HOME = Path(os.environ.get("QWEN_SUBAGENT_HOME", Path.home() / ".cache" / "qwen-subagent"))
# Linux has /proc for watching processes; macOS has neither it nor GNU cp's --reflink.
HAS_PROC = Path("/proc/self/stat").exists()
IS_MAC = sys.platform == "darwin"
CORE_TOOLS = ["read_file", "write_file", "edit", "grep_search", "glob",
              "list_directory", "run_shell_command"]
# Tools Qwen registers even when --core-tools is given. Removing them saves
# context and keeps a worker from nesting agents or leaving its worktree.
EXCLUDED_TOOLS = ["agent", "list_agents", "send_message", "task_stop", "skill",
                  "enter_worktree", "exit_worktree", "record_artifact",
                  "report_findings", "get_goal", "update_goal",
                  "tool_search", "tool_call"]
# Build droppings that would otherwise end up in the patch when not ignored.
JUNK = ["**/__pycache__/**", "**/.pytest_cache/**", "**/.mypy_cache/**", "**/.ruff_cache/**"]
# Allowing one of these on its own would allow every command.
CHECK_DIR = ".qwen-task"  # in the worktree; never part of the patch
EFFORT_FILE = ".qwen/settings.json"  # in the worktree, so the user's settings stay as they are
EFFORTS = ["low", "medium", "high", "xhigh", "max"]
MAX_REPLY = 200_000  # characters, about 50k tokens: reasoning models think at length
CLOUD_PORT = int(os.environ.get("QWEN_CLOUD_PORT", 18434))  # qwen_cloud.py's tunnel to AWS
MAX_READING = 80  # tool calls before the first edit; a good 9-file change needed 55
LONG_REPLY, MAX_LOST = 20_000, 2  # stop once this many replies this long were thrown away
TOO_BROAD = {"*", "bash", "sh", "zsh", "fish", "env", "sudo", "xargs", "eval",
             "exec", "python", "python3", "node", "perl", "ruby",
             "cmd", "powershell", "pwsh", "wsl", "py"}  # compared without case or .exe
EXIT_MEANING = {41: "authentication failed", 42: "invalid input",
                44: "sandbox error", 52: "invalid Qwen settings",
                53: "turn limit reached",
                "reading": "stopped: many tool calls without changing a file",
                "lost": "stopped: long replies kept ending before the worker acted; resume "
                        "with one small step at a time",
                "runaway": "stopped: one reply went on too long without acting",
                55: "time or tool-call limit reached"}


def die(msg):
    sys.exit(f"error: {msg}")


def git(cwd, *args, env=None, check=True):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                       env={**os.environ, **(env or {})})
    if check and p.returncode:
        die(f"git {' '.join(args)}: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout


def repo_root(path):
    p = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=path,
                       capture_output=True, text=True, encoding="utf-8")
    if p.returncode:
        die(f"{path} is not in a git repository; tasks need one for isolation")
    return Path(p.stdout.strip())


# Where Windows differs. On Linux each of these does what the code did before.

STOP_FILE = "stop-requested"  # `stop` on Windows, which has no SIGTERM to deliver
LOCK_OFFSET = 1 << 20  # Windows locks a byte range: one far from the text in the file


def git_bash():
    """Git for Windows' bash.exe, which runs the checks and the worker's commands."""
    roots = []
    p = subprocess.run(["git", "--exec-path"], capture_output=True, text=True,
                       encoding="utf-8")
    if p.returncode == 0 and p.stdout.strip():
        roots.append(Path(p.stdout.strip()).parents[2])  # <root>/mingw64/libexec/git-core
    if exe := shutil.which("git"):
        roots.append(Path(exe).resolve().parents[1])  # <root>/cmd/git.exe
    for root in roots:
        for bash in (root / "bin" / "bash.exe", root / "usr" / "bin" / "bash.exe"):
            if bash.is_file():
                return bash
    die("Git Bash was not found next to git; install Git for Windows, which includes it")


def shell_env(env):
    """The environment for the checks and the worker.

    On Windows, Qwen Code runs shell commands in Git Bash when MSYSTEM says it is in
    one, and otherwise in cmd.exe, which can't run the check scripts. Its bash is the
    first bash.exe on PATH, and System32's is WSL, so Git's goes first."""
    if not WINDOWS:
        return env
    bash = git_bash()
    msystem = env.get("MSYSTEM") or ""
    return {**env, "MSYSTEM": msystem if msystem.startswith(("MINGW", "MSYS")) else "MINGW64",
            "PATH": f"{bash.parent}{os.pathsep}{env.get('PATH', '')}"}


def check_argv(name):
    script = f"./{CHECK_DIR}/{name}"
    return [str(git_bash()), script] if WINDOWS else [script]


def detached():
    """Popen arguments giving a child its own process group, to stop it as a whole."""
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


JOBS = {}  # Windows: pid of a child from start() -> its job object


def start(cmd, **kw):
    """subprocess.Popen(cmd, **kw) in a group of its own, so kill_group can end it all.

    On Windows the child also goes into a job object that ends with this program: a
    worker or a check must not outlive qwen_task.py, and taskkill misses processes whose
    parent has already exited, which Git Bash and npm leave behind. Anything the child
    starts joins the job, apart from what it starts in its first instant, before it is
    added; taskkill is still tried for those."""
    p = subprocess.Popen(cmd, **detached(), **kw)
    if WINDOWS:
        with contextlib.suppress(OSError):
            JOBS[p.pid] = windows_job(p._handle)
    return p


def windows_job(process):
    """A job that ends every process in it when its last handle closes, holding this one."""
    class Basic(ctypes.Structure):
        _fields_ = [("user_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                    ("flags", ctypes.c_uint32), ("min_ws", ctypes.c_size_t),
                    ("max_ws", ctypes.c_size_t), ("processes", ctypes.c_uint32),
                    ("affinity", ctypes.c_size_t), ("priority", ctypes.c_uint32),
                    ("scheduling", ctypes.c_uint32)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6),
                    ("limits", ctypes.c_size_t * 4)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                          ctypes.c_uint32]
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    job = k.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    info = Extended()
    info.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            and k.AssignProcessToJobObject(job, int(process))):
        error = ctypes.get_last_error()
        k.CloseHandle(job)
        raise ctypes.WinError(error)
    return job


KILL = getattr(signal, "SIGKILL", signal.SIGTERM)  # Windows has no SIGKILL; it always kills


def kill_group(pid, sig):
    """Stop a child from start(), and everything it started. The group may have exited
    already: macOS then refuses with PermissionError, rather than ProcessLookupError,
    while its leader is a zombie."""
    if WINDOWS:  # no groups to signal: end the job, and the process tree for stragglers
        if job := JOBS.pop(pid, None):
            k = ctypes.WinDLL("kernel32")
            k.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            k.CloseHandle.argtypes = [ctypes.c_void_p]
            k.TerminateJobObject(job, 1)
            k.CloseHandle(job)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        return
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def windows_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    k.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    k.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5  # access denied: it exists, but isn't ours
    try:
        code = ctypes.c_ulong()
        return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
    finally:
        k.CloseHandle(h)


def try_lock(f):
    """Take a slot's lock without waiting; False when another worker holds it."""
    if WINDOWS:
        f.seek(LOCK_OFFSET)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def unlock(f):
    if WINDOWS:
        f.seek(LOCK_OFFSET)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(f, fcntl.LOCK_UN)


def link_in(dst, target):
    """Make dst point at target. Windows allows symlinks only in Developer Mode, so
    there a directory gets a junction, and a file a symlink or else a copy. Either way
    the worker may not edit it, and it is left out of the patch."""
    if not WINDOWS:
        dst.symlink_to(target)
    elif target.is_dir():
        import _winapi
        _winapi.CreateJunction(str(target), str(dst))
    else:
        try:
            dst.symlink_to(target)
        except OSError:
            shutil.copy2(target, dst)


def is_junction(path):
    try:
        # The number, since stat.IO_REPARSE_TAG_MOUNT_POINT exists only on Windows.
        return getattr(os.lstat(path), "st_reparse_tag", 0) == 0xA0000003
    except OSError:
        return False


def remove_links(worktree, made):
    """Take out the links link_in made before the worktree goes, so nothing deletes
    through them. Only those: a path that was already there, such as one reached through
    a symlink the repository tracks, is the user's own, even when it is a link."""
    for p in made:
        dst = worktree / p
        if WINDOWS and is_junction(dst):
            os.rmdir(dst)  # removes the junction, never what it points at
        elif dst.is_symlink():
            dst.unlink()


def windows_launcher(path, depth=0):
    """[program, script] that a .cmd launcher such as qwen.cmd runs.

    A batch file reparses its arguments, which mangles the worker's rules (newlines,
    quotes, %), so the script is started directly. This reads the line that passes on
    %*: the standalone installer's (node.exe, cli-entry.js, through a second .cmd), npm's
    shim ("%_prog%", which is node.exe beside it or else node on PATH) and pnpm's (node.exe
    beside it if there is one, else a bare node)."""
    if depth > 3:
        die(f"cannot work out how {path} starts Qwen Code")
    text = path.read_text(encoding="utf-8", errors="replace")
    names = {"dp0": str(path.parent) + "\\"}

    def expand(s):
        s = s.replace("%~dp0", str(path.parent) + "\\")
        return re.sub(r"%(\w+)%", lambda m: names.get(m[1].lower(), os.environ.get(m[1], m[0])), s)

    env = {}
    for name, value in re.findall(r'(?im)^\s*set\s+"?(\w+)=([^"\r\n]*)"?\s*$', text):
        names[name.lower()] = expand(value)
        if name.upper().startswith("QWEN"):
            env[name] = names[name.lower()]
    for line in text.splitlines():
        if "%*" not in line:
            continue
        # Words of the line, quoted or not; a leading @ only hides the echo.
        words = [expand(q or w.lstrip("@")) for q, w in re.findall(r'"([^"]+)"|(\S+)', line)]
        if nested := [w for w in words if w.lower().endswith((".cmd", ".bat"))]:
            argv, inner = windows_launcher(Path(nested[0]), depth + 1)
            return argv, {**env, **inner}
        at = next((i for i, w in enumerate(words)
                   if w.lower().endswith((".js", ".mjs", ".cjs", ".py"))), 0)
        if at:  # the program is the word before the script
            program = words[at - 1]
            if not Path(program).is_file():
                name = Path(program).name
                beside = path.parent / (name if Path(name).suffix else name + ".exe")
                program = str(beside) if beside.is_file() else shutil.which(name)
            if program:
                return [program, words[at]], env
    die(f"cannot work out how {path} starts Qwen Code")


def qwen_argv():
    """The command that starts Qwen Code, and anything its launcher sets."""
    if not WINDOWS:
        return ["qwen"], {}
    exe = shutil.which("qwen")
    if not exe:
        die("the qwen command is not on PATH")
    if Path(exe).suffix.lower() in (".cmd", ".bat"):
        return windows_launcher(Path(exe))
    return [exe], {}


def stop_requested(td):
    return (td / STOP_FILE).exists()


def wait(p, td, seconds):
    """p.wait(seconds), except that a stop request ends it as Ctrl-C would. Monotonic, as
    p.wait is: time the computer spends asleep doesn't count."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return p.wait(min(1, max(0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise
            if stop_requested(td):
                raise KeyboardInterrupt from None


def task_dir(repo, name):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,50}", name):
        die("the task name must be lowercase letters, digits and hyphens")
    tag = hashlib.sha256(str(repo).encode()).hexdigest()[:8]
    return HOME / f"{repo.name}-{tag}" / name


def profile_path(repo):
    """One profile per repository, shared by all its worktrees."""
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
    return HOME / "profiles" / f"{hashlib.sha256(common.encode()).hexdigest()[:16]}.json"


def project_of(repo):
    """The repository this path belongs to; every worktree of it gives the same name."""
    common = Path(git(repo, "rev-parse", "--path-format=absolute",
                      "--git-common-dir").decode().strip())
    return common.parent.name if common.name == ".git" else common.name.removesuffix(".git")


def remember_project(td, repo):
    """Which project a task folder's group belongs to, so qwen_stats can group tasks."""
    known = read_projects()
    if known is None:  # unreadable, so writing would lose the other names; stats only
        return
    known[td.parent.name] = project_of(repo)
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = HOME / f"projects.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(known), encoding="utf-8")
    replace(tmp, HOME / "projects.json")


def read_projects():
    """projects.json, {} when there is none (or it isn't JSON, so it is rewritten whole),
    or None when it can't be read. A refusal is retried, since Windows refuses a read
    while another process replaces the file."""
    for _attempt in range(100):
        try:
            return json.loads((HOME / "projects.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        except PermissionError:
            time.sleep(0.02)
        except OSError:
            return None
    return None


def replace(tmp, dst):
    """tmp.replace(dst), retried while Windows refuses because another process reads dst."""
    for attempt in range(100):
        try:
            tmp.replace(dst)
            return
        except PermissionError:
            if attempt == 99:
                raise
            time.sleep(0.02)


def load_profile(repo):
    f = profile_path(repo)
    p = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
    return {"checks": {}, "copies": [], "links": [], **p}


def parse_checks(items):
    checks = {}
    for item in items:
        name, eq, command = item.partition("=")
        if not eq or not command.strip() or not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", name):
            die(f"--check {item!r} must look like test='command to run'")
        checks[name] = command.strip()
    return checks


def checkout_roots(repo, given=None):
    """Absolute spellings of the user's checkout that a check might use: the repo as found and
    as given (a symlink), every worktree of it (saved checks are shared by all of them), each
    resolved, and ~ and $HOME forms for those under the home folder."""
    paths = {Path(repo)}
    if given:
        paths.add(Path(os.path.abspath(given)))
    p = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=repo,
                       capture_output=True, text=True, encoding="utf-8", errors="surrogateescape")
    paths |= {Path(line[len("worktree "):]) for line in p.stdout.splitlines()
              if line.startswith("worktree ")}
    paths |= {q.resolve() for q in paths}
    roots, home = set(), Path.home()
    for q in paths:
        roots |= {str(q), q.as_posix()}
        if WINDOWS and q.drive:  # Git Bash spells C:/Users as /c/Users
            roots.add("/" + q.drive[0].lower() + q.as_posix()[len(q.drive):])
        for h in {home, home.resolve()}:
            if q.is_relative_to(h) and q != h:
                rel = q.relative_to(h).as_posix()
                roots |= {f"~/{rel}", f"$HOME/{rel}", f"${{HOME}}/{rel}"}
    return roots


def names_checkout(command, roots):
    """The first of `roots` that `command` names as a whole path, not as part of another
    (repo-other, repo.bak, /mnt/backup/repo), or None."""
    for r in sorted(roots, key=len, reverse=True):
        if re.search(r"(?<![\w.-])" + re.escape(r) + r"(?![\w.-])", command,
                     re.IGNORECASE if WINDOWS else 0):
            return r
    return None


def warn_absolute_checks(repo, checks, given=None):
    """Warn about each check that names the user's checkout by absolute path, and return
    their names. Such a check may run code from there, and then tests that code and not the
    worker's."""
    roots, named = checkout_roots(repo, given), []
    for name, command in checks.items():
        if r := names_checkout(command, roots):
            named.append(name)
            print(f"warning: check {name!r} names the user's checkout ({r}). If it runs code "
                  "from there, it tests that code and not the worker's. Use a path relative to "
                  "the repo root, and --link an ignored folder it needs.", file=sys.stderr)
    return named


def missing_ignored(repo, wt, link):
    """Ignored files under `link` in the user's checkout that the worktree doesn't have,
    leaving out Python's __pycache__, which trying a test first can leave behind."""
    p = subprocess.run(["git", "ls-files", "-z", "-o", "-i", "--exclude-standard", "--", link],
                       cwd=repo, capture_output=True, text=True, encoding="utf-8",
                       errors="surrogateescape")  # a file name needn't be valid UTF-8
    return [f for f in p.stdout.split("\0") if f and "__pycache__" not in Path(f).parts
            and not os.path.lexists(wt / f)]


def check_paths(repo, flag, paths):
    for p in paths:
        # An anchor, not is_absolute: on Windows \shared and C:shared aren't absolute, but
        # they don't start at the repo either.
        if Path(p).anchor or ".." in Path(p).parts or not (repo / p).exists():
            die(f"{flag} {p!r} must be an existing path relative to the repo root")


def write_checks(td, task):
    d = td / "worktree" / CHECK_DIR
    d.mkdir(exist_ok=True)
    for name, command in task.get("checks", {}).items():
        f = d / name
        # newline: bash on Windows reads a \r at the end of each line as part of it.
        with open(f, "w", encoding="utf-8", newline="\n") as out:
            out.write(f"""#!/bin/bash
# Runs one check from the top of the worktree. Full output: {CHECK_DIR}/{name}.log
cd "$(dirname "$0")/.." || exit 1
log={CHECK_DIR}/{name}.log
(
{command}
) > "$log" 2>&1 < /dev/null
code=$?
if [ $code -eq 0 ]; then tail -n 15 "$log"; echo "PASSED: {name}"
else tail -n 80 "$log"; echo "FAILED: {name} (exit $code). Full output: $log"; fi
exit $code
""")
        f.chmod(0o755)


def run_checks(td, task):
    results = {}
    for name in task.get("checks", {}):
        began = time.time()
        p = start(check_argv(name), cwd=td / "worktree",
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  env=shell_env({**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}))
        try:
            code = wait(p, td, task["minutes"] * 60)
        except subprocess.TimeoutExpired:
            kill_group(p.pid, KILL)
            p.wait()
            code = "timed out"
        except KeyboardInterrupt:
            kill_group(p.pid, KILL)
            raise
        results[name] = {"code": code, "seconds": round(time.time() - began)}
    return results


def describe(result):
    if result is None:
        return "not run"
    code = result["code"]
    word = ("passed" if code == 0 else code if isinstance(code, str) else f"FAILED (exit {code})")
    return f"{word} in {result['seconds']}s"


def excluded(task):
    return [*task["links"], CHECK_DIR, *([EFFORT_FILE] if task.get("effort") else [])]


def effort_file(worktree):
    """Where the effort is set. Refuses when a symlink is in the way, from --link or from
    the repository, since writing would then change the original file."""
    f = worktree / EFFORT_FILE
    if f.resolve() != worktree.resolve() / EFFORT_FILE:
        die(f"cannot set the effort: {EFFORT_FILE} is reached through a link, so this would "
            "change the original file; leave out --effort or the link")
    if f.parent.exists() and not f.parent.is_dir():
        # Git on Windows checks a tracked symlink out as a file holding its target.
        die(f"cannot set the effort: {f.parent.name} is a file in the repository, not a "
            "folder (on Windows, git checks a tracked symlink out as a file, so it may be "
            "reached through a link elsewhere); leave out --effort")
    return f


def write_effort(td, task):
    """Set how hard the model thinks, for this task only, on top of the project's settings."""
    f = effort_file(td / "worktree")
    try:
        s = json.loads(git(td / "worktree", "show", f"{task['base']}:{EFFORT_FILE}",
                           check=False) or "{}")
        s.setdefault("model", {})["reasoningEffort"] = task["effort"]
    except (ValueError, AttributeError, TypeError):
        die(f"cannot set the effort: the repo's {EFFORT_FILE} is not plain JSON settings")
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps(s, indent=2), encoding="utf-8")


def leave_out(path):
    """Pathspecs that keep a path, and what is in it, out of `git add`.

    They start with a wildcard because git add fails when a path named literally, or a
    folder it is in, is also in .gitignore. Brackets match one character without the
    backslashes that git on Windows would read as slashes. A bracket there matches one
    byte, so a first letter such as an accented one needs several."""
    def one(c):  # "!" and "^" can't come first in brackets; no name has a slash to match
        return {"!": "[/!]", "^": "[/^]", "\\": r"[\\]"}.get(c, f"[{c}]")
    name = Path(path).as_posix()
    p = one(name[0]) * len(os.fsencode(name[0]))
    p += re.sub(r"[*?\[\\]", lambda m: one(m[0]), name[1:])
    return [f":(exclude,glob){p}", f":(exclude,glob){p}/**"]


def snapshot_tree(cwd, index_file, exclude=()):
    """Write the working tree to a git tree without touching the real index."""
    env = {"GIT_INDEX_FILE": str(index_file)}
    index_file.unlink(missing_ok=True)
    if git(cwd, "rev-parse", "-q", "--verify", "HEAD", check=False):
        git(cwd, "read-tree", "HEAD", env=env)
    git(cwd, "add", "-A", "--", ".", *[s for p in exclude for s in leave_out(p)],
        *[f":(exclude,glob){p}" for p in JUNK], env=env)
    tree = git(cwd, "write-tree", env=env).decode().strip()
    index_file.unlink(missing_ok=True)
    return tree


def snapshot_commit(repo, index_file):
    tree = snapshot_tree(repo, index_file)
    head = git(repo, "rev-parse", "-q", "--verify", "HEAD", check=False).decode().strip()
    ident = {f"GIT_{who}_{k}": v for who in ("AUTHOR", "COMMITTER")
             for k, v in (("NAME", "qwen-subagent"), ("EMAIL", "qwen-subagent@localhost"))}
    parent = ["-p", head] if head else []
    return git(repo, "commit-tree", tree, *parent, "-m", "qwen-subagent base",
               env=ident).decode().strip()


def allow_rules(commands):
    rules = []
    for c in commands:
        c = c.strip().removesuffix("*").strip()
        # Windows finds bash.exe for `bash`, and CMD for `cmd`.
        if not c or c.lower().removesuffix(".exe") in TOO_BROAD or re.search(r"[;&|<>`$()\n*]", c):
            die(f"--allow {c!r} is too broad or is not a plain command prefix")
        rules += [f"Bash({c})", f"Bash({c} *)"]
    return rules


def worker_rules(commands, checks=None):
    if checks:
        shell = ("The project's checks are ready-made scripts. Run them exactly like this, "
                 "from the current directory, as often as you need:\n"
                 + "\n".join(f"  ./{CHECK_DIR}/{n}" for n in checks)
                 + "\nSet the shell tool's timeout to 600000 for them. Each prints PASSED or "
                   f"FAILED and the end of its output; all of it is in {CHECK_DIR}/<name>.log. "
                   "Don't work out build or test commands of your own.")
        if commands:
            shell += ("\nYou may also run commands starting with: " + "; ".join(commands)
                      + ". Any other command is refused; do not retry it.")
        else:
            shell += "\nAny other command is refused; do not retry it."
    elif commands:
        shell = ("Shell access is limited to commands starting with:\n"
                 + "\n".join(f"  {c}" for c in commands)
                 + "\nRun them plainly, from the current directory, without cd, pipes, "
                   "redirects or chaining. Anything else is refused; do not retry it.\n"
                   "A command is killed after 2 minutes unless you set the shell tool's "
                   "timeout (milliseconds, at most 600000). Set 600000 for builds and "
                   "full test suites. After a timeout, rerun: most builds continue "
                   "from where they stopped.")
    else:
        shell = "You have no shell access. Do not try to run commands."
    return f"""You are a coding worker running unattended. Nobody can answer questions.
- Work only inside the current directory, and use paths relative to it when you report.
- Do what the task asks and nothing more: no drive-by refactors, reformatting or new dependencies.
- Never make a check pass by weakening, skipping or special-casing tests.
- If the task is ambiguous, take the simplest reading and say which one you took.
- If you cannot finish, stop and say what blocks you. An honest partial result is useful; a false success is not.
{shell}
Finish with a short report: what you changed per file, which commands you ran and their actual outcome, and anything unfinished or doubtful."""


class RunawayReply(Exception):
    pass


class OnlyReading(Exception):
    pass


class LostReplies(Exception):
    pass


class LiveReply:
    """Follows the log to see how long the reply being written is."""

    def __init__(self, log):
        self.log, self.offset, self.text, self.kind = log, 0, "", ""
        self.calls, self.edited = 0, False
        self.ended, self.lost = 0, 0  # length of the last whole reply; replies thrown away

    def update(self):
        with self.log.open("rb") as f:
            f.seek(self.offset)
            data = f.read()
        end = data.rfind(b"\n") + 1  # leave a line that is still being written
        self.offset += end
        for line in data[:end].splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "system" and e.get("subtype") == "retry":
                # Qwen Code starts a reply over when it held neither text nor a tool call.
                self.lost += max(self.ended, len(self.text)) >= LONG_REPLY
                self.ended, self.text = 0, ""
            if e.get("type") == "assistant":
                self.ended, self.text = len(self.text), ""
                content = (e.get("message") or {}).get("content")
                for c in content if isinstance(content, list) else []:
                    if c.get("type") == "tool_use":
                        self.calls += 1
                        self.edited |= c.get("name") in ("edit", "write_file")
            elif e.get("type") == "stream_event":
                delta = (e.get("event") or {}).get("delta") or {}
                for key, kind in (("thinking", "thinking"), ("text", "writing a message"),
                                  ("partial_json", "writing a tool call")):
                    if delta.get(key):
                        self.text, self.kind = self.text + delta[key], kind
        return len(self.text)


def alive(pid):
    """Whether the process runs; one that has exited but isn't collected yet does not."""
    if not pid:
        return False
    if WINDOWS:
        return windows_alive(pid)
    if HAS_PROC:
        try:
            return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] not in "ZX"
        except OSError:
            return False
    try:  # `ps` rather than /proc, which macOS does not have
        p = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    except OSError:
        p = None
    # Trust ps only when it answered: exit 0, or 1 with nothing on stderr (no such process).
    # If it could not start, failed or was killed, the answer is unknown.
    if p is not None and (p.returncode == 0 or (p.returncode == 1 and not p.stderr.strip())):
        state = p.stdout.strip()
        return p.returncode == 0 and bool(state) and state[0] not in "ZX"
    # ps is setuid on macOS, so a sandbox can refuse to run it. Ask the kernel instead;
    # that can't tell a zombie from a live process, but a live task must never look dead.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def make_writable(path):
    """Add the owner's write and search bits to a folder and every folder below it (Go's
    module cache has read-only ones). Folders only, and never a symlink: those point at
    the user's own folders."""
    if not path.is_dir() or path.is_symlink():
        return
    path.chmod(path.stat().st_mode | 0o700)
    for root, dirs, _files in os.walk(path):  # top-down: each folder before its contents
        for d in dirs:
            p = Path(root, d)
            if not p.is_symlink():
                p.chmod(p.stat().st_mode | 0o700)


def remove_path(path):
    """Delete a file, link or folder, read-only folders included (Go's module cache has
    them); raises rather than leaving part of it behind."""
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if not path.exists():
        return
    make_writable(path)
    if not WINDOWS:
        shutil.rmtree(path)
    elif sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=writable_and_retry)
    else:
        shutil.rmtree(path, onerror=writable_and_retry)


def writable_and_retry(func, path, _exc):
    """rmtree's error handler on Windows, where a read-only file can't be deleted."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def copy_in(src, dst):
    """Copy an ignored path into the worktree, copy-on-write where the filesystem has it
    so a big cache costs little. A cache that can't be copied whole is left out, with a
    warning: a missing cache only costs speed, a partial one can break the build."""
    if WINDOWS:
        # A locked file, a path too long, or a symlink without Developer Mode all fail.
        try:
            if src.is_dir():
                shutil.copytree(src, dst, symlinks=True)
            else:
                shutil.copy2(src, dst)
            return
        except OSError as e:  # shutil.Error, from copytree, is one too
            remove_path(dst)
            print(f"warning: could not copy {src} into the worktree, so the worker goes "
                  f"without it: {e}", file=sys.stderr)
            return
    if IS_MAC:
        # macOS cp clones with -c (APFS) and fails where it can't; then copy plainly.
        if subprocess.run(["cp", "-ac", str(src), str(dst)], capture_output=True).returncode == 0:
            return
        remove_path(dst)
        cmd = ["cp", "-a", str(src), str(dst)]
    else:
        cmd = ["cp", "-a", "--reflink=auto", str(src), str(dst)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        remove_path(dst)
        print(f"warning: could not copy {src} into the worktree, so the worker goes "
              f"without it: {p.stderr.strip()}", file=sys.stderr)


def load(td):
    f = td / "task.json"
    if not f.is_file():
        die(f"no task here: {td}")
    return json.loads(f.read_text(encoding="utf-8"))


def save(td, task):
    """Write task.json whole, so that report, queue or stop never read half of it."""
    tmp = td / f"task.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(task, indent=2), encoding="utf-8")
    replace(tmp, td / "task.json")


def settings():
    f = Path(os.environ.get("QWEN_HOME", Path.home() / ".qwen")) / "settings.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        die(f"cannot read {f}: {e}")


def server_url(model=None):
    s = settings()
    model = model or (s.get("model") or {}).get("name")
    for entries in (s.get("modelProviders") or {}).values():
        for m in entries:
            if m["id"] == model:
                return m.get("baseUrl", "").rstrip("/")
    return ""


def server_limit(url):
    """How many workers may use this server at once; 0 means no limit."""
    f = HOME / "limits.json"
    limits = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
    own_hardware = re.match(r"https?://(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|"
                            r"[^/:]+\.local\b)", url)
    return limits.get(url, 1 if own_hardware else 0)


def slot_file(url, i):
    return HOME / "slots" / hashlib.sha256(url.encode()).hexdigest()[:12] / f"{i}.lock"


@contextlib.contextmanager
def model_slot(td, task):
    """Hold one of the server's slots, waiting for one if need be.

    The slots are file locks, so the system frees them if a session dies. Yields the
    descriptors to pass to the worker: a worker that outlives us still holds its slot.
    Windows can't hand a lock to a child; there the worker ends with us instead (start()
    puts it in a job object), and the slot is freed with both.
    """
    url = server_url(task.get("model"))
    while limit := server_limit(url):  # read each time, so a new limit applies to waiters
        for i in range(limit):
            path = slot_file(url, i)
            path.parent.mkdir(parents=True, exist_ok=True)
            f = path.open("a+", encoding="utf-8")
            if not try_lock(f):
                f.close()
                continue
            try:
                f.truncate(0)
                f.write(str(td))
                f.flush()
                yield () if WINDOWS else (f.fileno(),)
            finally:
                unlock(f)
                f.close()
            return
        if not task.get("waiting"):
            task["waiting"] = True
            save(td, task)
        if stop_requested(td):
            raise KeyboardInterrupt
        time.sleep(2)
    yield ()


def execute(td, task, brief, resume=False):
    # Before any waiting, so that a resumed task doesn't look finished in the queue.
    task.update(state="running", pid=os.getpid(), phase="worker", exit_code=None,
                seconds=None, after={}, cut_off=None)
    save(td, task)
    try:
        if stop_requested(td):  # during a check too short for wait() to notice
            raise KeyboardInterrupt
        with model_slot(td, task) as fds:
            task.update(waiting=False, phase="worker")
            code = run_worker(td, task, brief, resume, fds)
    except KeyboardInterrupt:  # stopped while waiting for a slot
        task.update(state="finished", exit_code="stopped", waiting=False)
        save(td, task)
        raise
    # The checks don't use the model, so the next worker can start meanwhile.
    write_checks(td, task)  # as given, whatever happened to the files meanwhile
    task["phase"] = "running the checks after the worker"
    save(td, task)
    task["after"] = {} if code == "stopped" else run_checks(td, task)
    task["state"] = "finished"
    save(td, task)


def run_worker(td, task, brief, resume, fds):
    if task.get("effort"):
        write_effort(td, task)
    n = task["rounds"] = task.get("rounds", 0) + 1
    log, err = td / f"round-{n}.jsonl", td / f"round-{n}.stderr"
    (td / f"round-{n}.brief.md").write_text(brief, encoding="utf-8")
    # Not auto-edit: that mode also approves writes outside the worktree. In default
    # mode only the rules below are approved, and headless runs refuse the rest.
    qwen, launcher_env = qwen_argv()
    cmd = [*qwen, "--approval-mode", "default", "--output-format", "stream-json",
           "--include-partial-messages",  # so report can show a long reply as it grows
           "--max-wall-time", f"{task['minutes']}m",
           "--max-session-turns", str(task["max_turns"]),
           "--append-system-prompt", worker_rules(task["allow"], task.get("checks")),
           # No MCP servers: a worker has no business in the user's accounts.
           "--allowed-mcp-server-names", "none",
           "--core-tools", *CORE_TOOLS, "--exclude-tools", *EXCLUDED_TOOLS,
           # Edits follow symlinks, so without this a linked path is writable.
           *[f"Edit(./{p}{tail})" for p in excluded(task) for tail in ("", "/**")],
           "--allowed-tools", "Edit(./**)", *allow_rules(
               task["allow"] + [f"./{CHECK_DIR}/{n}" for n in task.get("checks", {})]),
           # Linked paths resolve outside the worktree, where reads need a rule too.
           # An absolute path starts with //: //home/me/repo, or //C:/Users/me/repo.
           *[f"Read({root}/{p}{tail})" for p in task["links"]
             for root in (".", "//" + Path(task["repo"]).as_posix().lstrip("/"))
             for tail in ("", "/**")]]
    if task.get("model"):
        cmd += ["--model", task["model"]]
    if resume:
        if not task.get("session_id"):
            die("this task has no session to resume; start a new one")
        cmd += ["--resume", task["session_id"]]

    task.update(state="running", pid=os.getpid(), after={}, cut_off=None)
    save(td, task)
    if stop_requested(td):  # the last moment before the worker would start
        raise KeyboardInterrupt
    began = time.time()
    with log.open("wb") as out, err.open("wb") as errf:
        # The brief goes in on stdin: list-valued flags swallow positional prompts.
        p = start(cmd, cwd=td / "worktree", stdin=subprocess.PIPE, stdout=out,
                  stderr=errf, pass_fds=fds,
                  # Qwen cuts a reply after 15 minutes and starts it over. Our own
                  # limits should decide, unless the user has set this themselves.
                  env=shell_env({"QWEN_STREAM_MAX_LIFETIME_MS":
                                 str(task["minutes"] * 60_000), **launcher_env,
                                 **os.environ, "PYTHONDONTWRITEBYTECODE": "1"}))
        reply = LiveReply(log)
        try:
            # A worker that has exited already refuses the brief: BrokenPipeError, or on
            # Windows a plain OSError. Its exit code then says what happened.
            with contextlib.suppress(OSError):
                p.stdin.write(("Task:\n" + brief).encode())
                p.stdin.close()
            # Qwen enforces its own limit; this is the backstop if it hangs on exit.
            deadline = time.monotonic() + task["minutes"] * 60 + 90  # sleep doesn't count
            while p.poll() is None:
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(cmd, task["minutes"] * 60)
                if reply.update() > task.get("max_reply", MAX_REPLY):
                    raise RunawayReply
                if reply.lost >= MAX_LOST:
                    raise LostReplies
                limit = task.get("max_reading", MAX_READING)
                if limit and not reply.edited and reply.calls >= limit:
                    raise OnlyReading
                if stop_requested(td):
                    raise KeyboardInterrupt
                time.sleep(1)
            code = p.returncode
        except (subprocess.TimeoutExpired, KeyboardInterrupt, RunawayReply, OnlyReading,
                LostReplies, BrokenPipeError) as e:
            # Kept here because Qwen closes the reply off in the log when it is stopped.
            task["cut_off"] = {"kind": reply.kind, "length": len(reply.text),
                               "end": reply.text[-400:]}
            kill_group(p.pid, signal.SIGTERM)
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                kill_group(p.pid, KILL)
                p.wait()
            code = {subprocess.TimeoutExpired: 55, KeyboardInterrupt: "stopped",
                    RunawayReply: "runaway", OnlyReading: "reading",
                    LostReplies: "lost"}.get(type(e), p.returncode)
    task.update(exit_code=code, seconds=round(time.time() - began))
    for e in events(log):
        if e.get("session_id"):
            task["session_id"] = e["session_id"]
            break
    save(td, task)
    return code


def events(log):
    if not log.is_file():
        return
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue  # a line still being written
        if isinstance(e, dict):
            yield e


def overlaps(td, task, tree):
    """Files in this patch that something else has also changed since the task began."""
    repo, notes = Path(task["repo"]), []
    names = lambda *a: set(git(repo, "diff", "--name-only", "-z", *a).decode(
        errors="surrogateescape").split("\0")) - {""}
    mine = names(task["base"], tree)
    now = snapshot_tree(repo, td / "index-repo.tmp")
    if both := mine & names(task["base"], now):
        notes.append("the user's checkout: " + ", ".join(sorted(both)))
    for other in sorted(td.parent.iterdir()):
        if other == td or not (other / "task.json").is_file():
            continue
        o = load(other)
        theirs = names(o["base"], snapshot_tree(
            other / "worktree", td / "index-other.tmp", excluded(o)))
        if both := mine & theirs:
            notes.append(f"task {other.name} ({o['state']}): " + ", ".join(sorted(both)))
    return notes


def report(td):
    task = load(td)
    wt, n = td / "worktree", task.get("rounds", 0)
    final, text, tools, denied, commands, used = None, "", 0, [], {}, 0
    for e in events(td / f"round-{n}.jsonl"):
        if e.get("type") == "result":
            final = e
        if e.get("type") == "assistant":
            used += ((e.get("message") or {}).get("usage") or {}).get("total_tokens") or 0
        content = (e.get("message") or {}).get("content")
        for c in content if isinstance(content, list) else []:
            if c.get("type") == "text" and e["type"] == "assistant":
                text = c["text"]
            elif c.get("type") == "tool_use":
                tools += 1
                if c["name"] == "run_shell_command":
                    commands[c["id"]] = [c["input"].get("command", ""), "no result"]
            elif c.get("type") == "tool_result" and c.get("tool_use_id") in commands:
                timed_out = "Command timed out after" in str(c.get("content"))[:200]
                commands[c["tool_use_id"]][1] = ("timed out" if timed_out else
                                                 "error" if c.get("is_error") else "ran")
    for d in (final or {}).get("permission_denials", []):
        i = d.get("tool_input") or {}
        target = i.get("command") or i.get("file_path") or i.get("path") or ""
        denied.append(f"{d['tool_name']} {target}".strip())

    tree = snapshot_tree(wt, td / "index.tmp", excluded(task))
    patch = td / "changes.patch"
    patch.write_bytes(git(wt, "diff", "--binary", "--no-ext-diff", "--no-textconv",
                          task["base"], tree))
    stat = git(wt, "diff", "--stat", "--no-ext-diff", task["base"], tree).decode(
        errors="replace").rstrip()

    running = task["state"] == "running"
    if running and not alive(task["pid"]):
        running, task["exit_code"] = False, "interrupted"
    code = task.get("exit_code")
    if code == "stopped":
        status = "STOPPED on request"
    elif running and task.get("waiting"):
        status = "WAITING for a free slot on the model server (see queue)"
    elif running and task.get("phase", "worker") != "worker":
        status = f"RUNNING: {task['phase']}"
    elif running:
        status = "RUNNING"
    elif code == 0 and final and not final.get("is_error"):
        status = "FINISHED (worker's own claim; not verified)"
    else:
        status = f"INCOMPLETE: {EXIT_MEANING.get(code, code if isinstance(code, str) else f'exit {code}')}"

    if status.startswith("FINISHED") and not stat and not (final.get("result") or "").strip():
        status = ("INCOMPLETE: the worker ended without changing a file or saying why; resume "
                  "with one small step at a time")
    if status.startswith("INCOMPLETE") and "upstream-wait cap" in text:
        status = ("INCOMPLETE: Qwen Code cut off one long reply, probably more than once; "
                  "raise QWEN_STREAM_MAX_LIFETIME_MS or give it a smaller task")
    after = task.get("after") or {}
    if not running and after:
        bad = [n for n, x in after.items() if x["code"] != 0]
        status = status.replace("worker's own claim; not verified", "checks "
                                + (f"FAIL: {', '.join(bad)}" if bad else "pass; review the patch"))
    print(f"status:   {status}")
    seconds, so_far, began = task.get("seconds"), "", td / f"round-{n}.brief.md"
    if running and task.get("phase", "worker") == "worker" and began.is_file():
        seconds, so_far = round(time.time() - began.stat().st_mtime), " so far"
    total = ((final or {}).get("usage") or {}).get("total_tokens") or used
    print(f"task:     {td.name}, round {n}, {'?' if seconds is None else seconds}s, "
          f"{tools} tool calls, {total} tokens{so_far}"
          + (f", effort {task['effort']}" if task.get("effort") else ""))
    print(f"worktree: {wt}\npatch:    {patch}\nlog:      {td / f'round-{n}.jsonl'}")
    print(f"\nchanges since the task began:\n{stat or '  (none)'}")
    if task.get("checks"):
        print("\nchecks run by this script, before and after the worker:")
        for name, command in task["checks"].items():
            print(f"  {name}: {describe((task.get('before') or {}).get(name))} -> "
                  f"{describe(after.get(name))}   [{command[:120]}]")
            if name in task.get("absolute_checks", ()):
                print("    ^ names the user's checkout: make sure it tested the worktree's code")
        print(f"  full output: {wt / CHECK_DIR}/<name>.log")
    if notes := overlaps(td, task, tree):
        print("\nWARNING, also changed since the task began by:\n"
              + "\n".join(f"  {x}" for x in notes))
    if commands:
        print("\nshell commands ('ran' does not mean it passed):")
        for c, outcome in commands.values():
            print(f"  [{outcome}] {c[:200]}")
    if denied:
        print("\nrefused:\n" + "\n".join(f"  {d[:200]}" for d in denied))
    log = td / f"round-{n}.jsonl"
    reply = LiveReply(log)
    cut = task.get("cut_off")
    if running and log.is_file() and reply.update():
        cut = {"kind": reply.kind, "length": len(reply.text), "end": reply.text[-400:]}
    if cut and cut["length"]:
        print(f"\n{'right now' if running else 'when it was stopped'}: {cut['kind']}, "
              f"{cut['length']} characters into one reply (the limit is "
              f"{task.get('max_reply', MAX_REPLY)}). It ends:\n  ...{cut['end']}")
    print(f"\nworker's last message:\n{((final or {}).get('result') or text or '(none)')[:4000]}")
    stderr = td / f"round-{n}.stderr"
    if not running and code != 0 and stderr.is_file():
        print(f"\nstderr:\n{stderr.read_text(encoding='utf-8', errors='replace')[-1500:]}")
    return 0 if status.startswith(("FINISHED", "RUNNING", "WAITING")) else 1


def remove_task(repo, td, made_links):
    """Delete a finished task's worktree and its folder. The links go first, so that
    nothing below walks or deletes through a junction into the user's own files."""
    remove_links(td / "worktree", made_links)
    if (td / "worktree").is_dir():
        make_writable(td / "worktree")  # git refuses to delete read-only folders
    git(repo, "worktree", "remove", "--force", str(td / "worktree"))
    shutil.rmtree(td)


def cmd_run(a, repo):
    if not shutil.which("qwen"):
        die("the qwen command is not on PATH")
    if WINDOWS:
        qwen_argv(), git_bash()  # fail now rather than after the baseline checks
    brief = read_brief(a.brief)
    allow_rules(a.allow)
    td = task_dir(repo, a.name)
    if td.exists():
        die(f"task {a.name!r} already exists; use resume, clean, or another name")
    check_paths(repo, "--link", a.link)
    check_paths(repo, "--copy", a.copy)
    profile = load_profile(repo)
    extra = parse_checks(a.check)
    checks = {**profile["checks"], **extra}
    if a.only is not None:
        if unknown := set(a.only) - set(checks):
            die(f"no such check: {', '.join(sorted(unknown))}")
        checks = {n: c for n, c in checks.items() if n in a.only or n in extra}
    if unknown := set(a.expect_fail) - set(checks):
        die(f"--expect-fail: no such check: {', '.join(sorted(unknown))}")
    named = warn_absolute_checks(repo, checks, a.repo)
    # A saved path can be missing in this particular checkout; that only costs speed.
    # as_posix drops a trailing slash, which would spoil the rules against editing links.
    saved = lambda key: [p for p in profile[key] if (repo / p).exists()]
    plain = lambda paths: list(dict.fromkeys(Path(p).as_posix() for p in paths))
    links, copies = plain(a.link + saved("links")), plain(a.copy + saved("copies"))
    if a.effort:  # refuse now, before anything is made; effort_file is the backstop
        for link in links:
            if Path(EFFORT_FILE).is_relative_to(link):
                die(f"--effort can't be used while {link} is linked, because it would change "
                    f"your own {EFFORT_FILE}; leave out one of them")
    td.mkdir(parents=True)
    remember_project(td, repo)
    base = snapshot_commit(repo, td / "index.tmp")
    git(repo, "worktree", "add", "--detach", str(td / "worktree"), base)
    for path in copies:
        dst = td / "worktree" / path
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            copy_in(repo / path, dst)
    made = []  # only these are removed again; anything else that was there is the user's
    for link in links:
        dst = td / "worktree" / link
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            link_in(dst, repo / link)
            made.append(link)
        elif missing := missing_ignored(repo, td / "worktree", link):
            why = (f"--link {link}: the worktree already has {link} (it holds tracked or "
                   f"unignored files), so it can't be linked, and {len(missing)} ignored "
                   f"file(s) in it would be missing there, such as {missing[0]}. If the task "
                   "needs them, link those files, or a folder holding only ignored files. If "
                   "not, leave out --link.")
            if link in plain(a.link):
                remove_task(repo, td, made)
                die(why)
            print(f"warning: saved {why} Edits there are refused and left out of the patch.",
                  file=sys.stderr)
    task = dict(repo=str(repo), base=base, allow=a.allow, links=links, made_links=made,
                model=a.model,
                minutes=a.minutes, max_turns=a.max_turns, max_reply=a.max_reply, effort=a.effort,
                max_reading=a.max_reading, checks=checks, absolute_checks=named,
                state="running", pid=os.getpid())
    save(td, task)
    if checks:
        write_checks(td, task)
        if not a.no_baseline:
            task["phase"] = "running the checks before the worker starts"
            save(td, task)
            task["before"] = run_checks(td, task)
            # Stop here, while it has cost seconds, unless the failure is the task itself.
            bad = {n: x for n, x in task["before"].items() if x["code"] != 0
                   and (n not in a.expect_fail or x["code"] in (126, 127))}
            if bad:
                tails = "".join(
                    f"\n--- {n}: {describe(x)}   [{checks[n]}]\n"
                    + (td / "worktree" / CHECK_DIR / f"{n}.log").read_text(
                        encoding="utf-8", errors="replace")[-1500:]
                    for n, x in bad.items())
                remove_task(repo, td, made)
                die("the worker was not started, because these checks fail already. Fix the "
                    "code or the command, or pass --expect-fail NAME if the task is to make "
                    f"it pass.{tails}")
            brief += ("\n\n## The checks before you changed anything\n" + "\n".join(
                f"- ./{CHECK_DIR}/{n}: {describe(x)}" for n, x in task["before"].items()))
    execute(td, task, brief)
    return report(td)


def cmd_setup(a, repo):
    profile = load_profile(repo)
    new_checks = parse_checks(a.check)
    warn_absolute_checks(repo, new_checks, a.repo)
    profile["checks"].update(new_checks)
    check_paths(repo, "--copy", a.copy)
    check_paths(repo, "--link", a.link)
    for key, new in (("copies", a.copy), ("links", a.link)):
        profile[key] = [p for p in dict.fromkeys(profile[key] + new) if p not in a.remove]
    for name in a.remove:
        profile["checks"].pop(name, None)
    f = profile_path(repo)
    if a.check or a.copy or a.link or a.remove:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(profile, indent=2), encoding="utf-8")
    print(f"profile for this repo and its worktrees: {f}")
    for name, command in profile["checks"].items():
        print(f"  check {name}: {command}")
    for key, label in (("copies", "copy"), ("links", "link")):
        for p in profile[key]:
            print(f"  {label}  {p}")
    if not profile["checks"]:
        print("  no checks saved yet")


def cmd_resume(a, repo):
    td = task_dir(repo, a.name)
    task = load(td)
    if a.allow:
        allow_rules(a.allow)
        task["allow"] = list(dict.fromkeys(task["allow"] + a.allow))
    task["minutes"] = a.minutes or task["minutes"]
    task["effort"] = a.effort or task.get("effort")
    if task["effort"]:
        effort_file(td / "worktree")  # refuse before the saved task changes
    if a.max_reading is not None:
        task["max_reading"] = a.max_reading
    task["max_reply"] = a.max_reply or task.get("max_reply", MAX_REPLY)
    brief = read_brief(a.brief)
    # Left by an earlier `stop`. Removed before execute() says it runs, since `stop`
    # refuses a task that doesn't, so no new request can be lost here.
    (td / STOP_FILE).unlink(missing_ok=True)
    execute(td, task, brief, resume=True)
    return report(td)


def cmd_stop(a, repo):
    td = task_dir(repo, a.name)
    task = load(td)
    if task["state"] != "running":
        die("the task is not running")
    if not alive(task["pid"]):
        # Its qwen_task.py was killed before it could record that. On Windows the job
        # object ended the worker with it; elsewhere the worker runs on, on its own.
        die("the task's own process had already ended, so it can't be stopped from here; "
            + ("its worker ended with it. " if WINDOWS else
               "its worker may still be running, until its time limit ends it. ")
            + "The worktree is kept, so you can report, resume or clean")
    if WINDOWS:
        # A signal there would end the script at once, leaving the worker running and
        # the task unrecorded. Instead the script sees this file and stops in turn.
        (td / STOP_FILE).write_text("", encoding="utf-8")
    else:
        with contextlib.suppress(ProcessLookupError):
            os.kill(task["pid"], signal.SIGTERM)
    deadline = time.time() + 30
    while alive(task["pid"]):
        if time.time() > deadline:
            die("it has not stopped after 30s")
        time.sleep(0.2)
    print("stopped; the worktree and patch are kept, so you can report, resume or clean")


def work_stats(td, task):
    """Files and line counts of the patch, made the way report makes it."""
    tree = snapshot_tree(td / "worktree", td / "index-work.tmp", excluded(task))
    out = git(td / "worktree", "diff", "--numstat", "--no-ext-diff", "--no-textconv",
              task["base"], tree).decode(errors="replace")
    files, added, removed = 0, 0, 0
    for line in out.splitlines():
        parts = line.split("\t")
        files += 1
        if len(parts) > 1 and parts[0] != "-":  # a binary file counts with no lines
            added += int(parts[0])
            removed += int(parts[1])
    return files, added, removed


def record_work(td, task, result):
    """One line per cleaned task in work.jsonl, so qwen_stats can say what became of it."""
    known = read_projects() or {}
    repo = Path(task["repo"])
    project = known.get(td.parent.name) or (project_of(repo) if repo.exists() else None)
    files, added, removed = work_stats(td, task)
    entry = {"ts": int(time.time()), "group": td.parent.name, "task": td.name,
             "project": project, "result": result, "rounds": task.get("rounds", 0),
             "files": files, "added": added, "removed": removed}
    with (HOME / "work.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def cmd_clean(a, repo):
    td = task_dir(repo, a.name)
    task = load(td)
    if task["state"] == "running" and alive(task["pid"]):
        die("the task is still running")
    record_work(td, task, a.result)
    made = task.get("made_links")
    if made is None:
        # A task from before made_links was kept: its junctions were made by link_in,
        # since git never makes one; its symlinks may be the user's, and nothing follows
        # them. An empty list is no guess: run made no links.
        made = [p for p in task["links"] if is_junction(td / "worktree" / p)]
    remove_task(repo, td, made)
    print(f"removed {td}")


def cmd_models(_a, _repo):
    s = settings()
    default, servers = (s.get("model") or {}).get("name"), {}
    for entries in (s.get("modelProviders") or {}).values():
        for m in entries:
            url = m.get("baseUrl", "")
            local = re.match(r"https?://(localhost|127\.0\.0\.1)[:/]", url)
            if local and url not in servers:
                try:
                    # Not through the system proxy, which Windows doesn't skip for localhost.
                    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with direct.open(url.rstrip("/") + "/models", timeout=5) as r:
                        servers[url] = "server up" if r.status == 200 else f"HTTP {r.status}"
                except OSError as e:
                    servers[url] = f"SERVER NOT RESPONDING ({e})"
            if local and f":{CLOUD_PORT}/" in url + "/":
                where = f"your AWS machine, {servers[url]}: code is sent there"
            else:
                where = f"local, {servers[url]}" if local else "remote: code is sent to this host"
            print(f"{'*' if m['id'] == default else ' '} {m['id']}  {url}  [{where}]")
    print("* = default")


def cmd_queue(a, _repo):
    url = server_url(a.model)
    if a.limit is not None:
        if a.limit < 0:
            die("the limit must be 0 (none) or more")
        HOME.mkdir(parents=True, exist_ok=True)
        f = HOME / "limits.json"
        limits = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
        f.write_text(json.dumps({**limits, url: a.limit}, indent=2), encoding="utf-8")
    limit = server_limit(url)
    print(f"{url or 'the default server'}: "
          + (f"at most {limit} worker(s) at once" if limit else "no limit"))
    for f in sorted(HOME.glob("*/*/task.json")):
        t = json.loads(f.read_text(encoding="utf-8"))
        if t.get("state") != "running" or not alive(t.get("pid")):
            continue
        if server_url(t.get("model")) == url:
            what = ("waiting " if t.get("waiting") else "active  "
                    if t.get("phase", "worker") == "worker" else "checking")
            print(f"  {what}  {f.parent.name}  in {t['repo']}")


def read_brief(path):
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    return text if text.strip() else die("the brief is empty")


def interrupt(*_):
    raise KeyboardInterrupt


def main():
    # So that stopping this program also stops the worker it started.
    signal.signal(signal.SIGTERM, interrupt)
    if WINDOWS:  # pipes are in the ANSI code page there, which can't carry every reply
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", errors="replace")
        if sys.stdin:
            sys.stdin.reconfigure(encoding="utf-8")  # for --brief -
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=".", help="any path inside the repo (default: .)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("models", help="list configured models")
    q = sub.add_parser("queue", help="show who is using the model server, or set the limit "
                       "('checking' tasks are building or testing, not using the model)")
    q.add_argument("--limit", type=int, help="workers at once on this server; 0 for no limit")
    q.add_argument("--model", help="show the server of this model instead of the default")
    st = sub.add_parser("setup", help="save or show how to build and test this repo")
    st.add_argument("--remove", action="append", default=[], help="a check name or path to drop")
    r = sub.add_parser("run", help="start a task and wait for it")
    r.add_argument("--name", required=True)
    for p in (st, r):
        p.add_argument("--check", action="append", default=[], metavar="NAME=COMMAND",
                       help="shell command run from the repo root; repeatable")
        p.add_argument("--copy", action="append", default=[],
                       help="ignored path to copy in, such as a build cache")
        p.add_argument("--link", action="append", default=[],
                       help="ignored path to symlink in read-only, such as node_modules")
    r.add_argument("--only", action="append", help="use only this saved check; repeatable")
    r.add_argument("--expect-fail", action="append", default=[], metavar="NAME",
                   help="start even though this check fails at first; repeatable")
    r.add_argument("--no-baseline", action="store_true",
                   help="don't run the checks before the worker starts")
    r.add_argument("--model")
    r.add_argument("--max-turns", type=int, default=60)
    c = sub.add_parser("resume", help="send a follow-up to a finished task")
    c.add_argument("name")
    for p, minutes, max_reply in ((r, 60, MAX_REPLY), (c, None, None)):
        p.add_argument("--max-reading", type=int, metavar="CALLS",
                       default=MAX_READING if p is r else None,
                       help="stop the worker after this many tool calls without an edit; 0 for "
                            f"no limit (default: {MAX_READING}, or for resume what the task had)")
        p.add_argument("--effort", choices=EFFORTS,
                       help="how hard the model thinks (default: its own, or for resume what "
                            "the task had). The model server must support it: LM Studio "
                            "accepts it but ignores it (checked December 2026)")
        p.add_argument("--max-reply", type=int, default=max_reply, metavar="CHARS",
                       help=f"stop the worker if one reply grows past this (default: {MAX_REPLY}, "
                            "or for resume what the task had)")
        p.add_argument("--brief", required=True, help="file with the instructions, or -")
        p.add_argument("--allow", action="append", default=[],
                       help="command prefix the worker may run; repeatable")
        p.add_argument("--minutes", type=int, default=minutes)
    cl = sub.add_parser("clean", help="remove a finished task, recording what became of it")
    cl.add_argument("--result", choices=["applied", "partly", "rejected"],
                    help="what the caller did with the patch; recorded in work.jsonl")
    cl.add_argument("name")
    for name in ("report", "stop"):
        sub.add_parser(name).add_argument("name")
    a = ap.parse_args()
    if a.cmd in ("models", "queue"):
        return {"models": cmd_models, "queue": cmd_queue}[a.cmd](a, None)
    repo = repo_root(a.repo)
    if a.cmd == "report":
        return report(task_dir(repo, a.name))
    return {"setup": cmd_setup, "run": cmd_run, "resume": cmd_resume, "stop": cmd_stop, "clean": cmd_clean}[a.cmd](a, repo)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
