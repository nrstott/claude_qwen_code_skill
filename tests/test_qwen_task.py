"""End-to-end tests for qwen-subagent/scripts/qwen_task.py.

Each test builds a fresh git repository and writes a fake `qwen` executable into
temporary directories, puts the fake first on PATH, and points QWEN_SUBAGENT_HOME,
QWEN_HOME and HOME at those temporary directories, so the real home folder is never
touched and the real qwen never runs. The script itself is always run as a
subprocess, the way a user runs it. Environment variables choose how the fake
behaves in each test; its stream-json output matches what `events`, `LiveReply`
and `report` read.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "qwen-subagent" / "scripts" / "qwen_task.py"

# The fake qwen CLI. It reads nothing from stdin (the brief is small enough to fit
# the pipe buffer), records what it was asked to do, and then behaves as the FAKE_*
# environment variables say, printing stream-json lines like the real one does.
FAKE_QWEN = r'''#!@PYTHON@
import json
import os
import sys
import time
from pathlib import Path


def emit(obj):
    print(json.dumps(obj), flush=True)


tag = os.environ.get("FAKE_TAG", "t")
note_file = os.environ.get("FAKE_LOG")


def note(word):
    if note_file:
        with open(note_file, "a") as f:
            f.write("%s-%s\n" % (tag, word))


pid_file = os.environ.get("FAKE_PID")
if pid_file:
    Path(pid_file).write_text(str(os.getpid()))

argv_file = os.environ.get("FAKE_ARGV_FILE")
if argv_file:
    with open(argv_file, "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")  # one JSON line per invocation

env_file = os.environ.get("FAKE_ENV_FILE")
if env_file:
    Path(env_file).write_text(json.dumps(dict(os.environ)))

note("start")
behavior = os.environ.get("FAKE_BEHAVIOR", "edit")

seen_file = os.environ.get("FAKE_SEEN")
if seen_file:
    for name in filter(None, os.environ.get("FAKE_READ", "").split(",")):
        p = Path(name)
        content = p.read_text() if p.is_file() else "<missing>"
        with open(seen_file, "a") as f:
            f.write(json.dumps({"name": name, "content": content}) + "\n")

if behavior == "hold":
    release = os.environ["FAKE_RELEASE"]
    deadline = time.time() + 90
    while not Path(release).exists() and time.time() < deadline:
        time.sleep(0.1)
elif behavior == "longreply":
    emit({"type": "stream_event",
          "event": {"delta": {"text": os.environ.get("FAKE_CHUNK", "y" * 500)}}})
    time.sleep(60)  # the script stops us once the reply grows past --max-reply
elif behavior == "lost":
    for _ in range(4):  # thinks at length, ends without acting, and is started over
        emit({"type": "stream_event", "event": {"delta": {"thinking": "t" * 25000}}})
        emit({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "t"}]}})
        emit({"type": "system", "subtype": "retry"})
        time.sleep(float(os.environ.get("FAKE_SLEEP", "2")))
    sys.exit(0)
elif behavior == "silent":
    emit({"type": "result", "subtype": "success", "is_error": False, "result": ""})
    sys.exit(0)
elif behavior == "cutoff":
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text":
          "Stream exceeded its 900000ms upstream-wait cap after 26545 chunks"}]}})
    sys.exit(1)
elif behavior == "reading":
    tool = os.environ.get("FAKE_TOOL", "read_file")
    for i in range(int(os.environ.get("FAKE_CALLS", "3"))):
        emit({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "call-%d" % i, "name": tool, "input": {}}]}})
        time.sleep(0.2)
    if os.environ.get("FAKE_SLEEP"):
        time.sleep(float(os.environ["FAKE_SLEEP"]))

# The ordinary finish: maybe edit or create a file, then claim success.
if behavior in ("edit", "hold"):
    target = os.environ.get("FAKE_EDIT")
    if target:
        Path(target).write_text(os.environ.get("FAKE_CONTENT", "edited\n"))
    second = os.environ.get("FAKE_EDIT2")
    if second:
        Path(second).write_text(os.environ.get("FAKE_CONTENT2", "new file\n"))
    for name in filter(None, os.environ.get("FAKE_TOUCH", "").split(",")):
        Path(name).write_text("")

emit({"type": "system", "subtype": "init",
      "session_id": os.environ.get("FAKE_SESSION_ID", "sess-test-1")})
emit({"type": "assistant",
      "message": {"content": [{"type": "text", "text": "I made the change."}],
                  "usage": {"total_tokens": 7}}})
emit({"type": "result", "subtype": "success", "is_error": False,
      "result": "Worker claims success.", "usage": {"total_tokens": 9}})
note("end")
'''

# Settings the fake model server is described by: a default model and its provider.
DEFAULT_SETTINGS = {
    "model": {"name": "fake-model"},
    "modelProviders": {"fake": [{"id": "fake-model",
                                 "baseUrl": "https://models.invalid/v1"}]},
}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qwt-test-"))
        self.home = self.tmp / "cache"          # QWEN_SUBAGENT_HOME
        self.qhome = self.tmp / "qhome"         # QWEN_HOME
        self.bin = self.tmp / "bin"             # fake qwen goes here, first on PATH
        for d in (self.home, self.qhome, self.bin):
            d.mkdir(parents=True)
        if os.name == "nt":
            # A .cmd launcher, as Qwen Code installs on Windows; qwen_task.py reads it
            # and starts the script itself.
            (self.bin / "qwen.py").write_text(FAKE_QWEN.replace("@PYTHON@", sys.executable))
            (self.bin / "qwen.cmd").write_text(
                f'@echo off\r\n"{sys.executable}" "{self.bin / "qwen.py"}" %*\r\n')
        else:
            (self.bin / "qwen").write_text(FAKE_QWEN.replace("@PYTHON@", sys.executable))
            (self.bin / "qwen").chmod(0o755)
        self.write_settings(DEFAULT_SETTINGS)
        self.bg_procs = []   # background qwen_task.py runs, cleaned up in tearDown
        self.bg_files = []   # their stdout files
        self.pidfiles = []   # fake-qwen pid files, so no stray worker survives a failure

    def tearDown(self):
        for proc in self.bg_procs:
            if proc.poll() is None:
                proc.terminate()  # qwen_task.py stops its worker when it gets SIGTERM
        deadline = time.time() + 10
        while any(p.poll() is None for p in self.bg_procs) and time.time() < deadline:
            time.sleep(0.1)
        for proc in self.bg_procs:
            if proc.poll() is None:
                proc.kill()
        for f in self.bg_files:
            f.close()
        # Anything the fake wrote a pid for that is still alive must go too.
        for pf in self.pidfiles:
            try:
                os.kill(int(Path(pf).read_text()), getattr(signal, "SIGKILL", signal.SIGTERM))
            except (OSError, ValueError):
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_settings(self, settings):
        (self.qhome / "settings.json").write_text(json.dumps(settings))

    def env(self, **fake_env):
        # Not the caller's Qwen settings: these tests also run inside a Qwen worker.
        e = {**{k: v for k, v in os.environ.items() if not k.startswith("QWEN_")},
             "QWEN_SUBAGENT_HOME": str(self.home),
             "QWEN_HOME": str(self.qhome),
             "HOME": str(self.tmp / "no-such-real-home"),
             "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
             "PYTHONDONTWRITEBYTECODE": "1"}
        e.update({k: str(v) for k, v in fake_env.items()})
        return e

    def git(self, cwd, *args, check=True):
        p = subprocess.run(
            ["git", "-c", "user.name=Test User", "-c", "user.email=test@example.com",
             *map(str, args)],
            cwd=str(cwd), capture_output=True, text=True, encoding="utf-8")
        if check and p.returncode:
            self.fail(f"git {args} failed in {cwd}: {p.stderr}")
        return p.stdout

    def init_repo(self, files):
        """A git repository with `files` (name -> content) committed."""
        self.repo = self.tmp / "repo"
        self.git(self.tmp, "init", "-q", self.repo)
        for name, content in files.items():
            p = self.repo / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", "initial")

    def brief(self, text="Do the work."):
        path = self.tmp / "brief.md"
        path.write_text(text + "\n")
        return str(path)

    def task(self, *args, timeout=120, repo=None, **fake_env):
        """Run qwen_task.py in this repo (or `repo`) and wait for it."""
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(repo or self.repo), *map(str, args)],
            env=self.env(**fake_env), capture_output=True, text=True, encoding="utf-8", timeout=timeout)
        return p

    def start_task(self, name, **fake_env):
        """Run `run --name NAME` in the background; returns (proc, output_path)."""
        out = self.tmp / f"{name}.out"
        f = open(out, "w+b")
        self.bg_files.append(f)
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo),
             "run", "--name", name, "--brief", self.brief()],
            stdout=f, stderr=subprocess.STDOUT, env=self.env(**fake_env))
        self.bg_procs.append(proc)
        return proc, out

    def wait_for(self, fn, timeout=30, what="condition"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = fn()
            if value:
                return value
            time.sleep(0.1)
        self.fail(f"timed out after {timeout}s waiting for {what}")

    def task_path(self, name):
        matches = [p for p in self.home.glob(f"*/{name}") if (p / "task.json").is_file()]
        return matches[0] if matches else None

    @staticmethod
    def field(output, label):
        for line in output.splitlines():
            if line.startswith(label + ":"):
                return line.split(":", 1)[1].strip()
        raise AssertionError(f"no {label!r} line in:\n{output}")


class QwenTaskE2ETest(Base):

    def test_run_reports_finished_patch_has_edit_and_repo_untouched(self):
        self.init_repo({"hello.txt": "hello\n"})
        log = self.tmp / "fake.log"
        p = self.task("run", "--name", "t1", "--brief", self.brief(),
                      FAKE_LOG=log, FAKE_EDIT="hello.txt",
                      FAKE_CONTENT="edited by worker\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("FINISHED", p.stdout)

        td = self.task_path("t1")
        self.assertIsNotNone(td, "task folder was not created under QWEN_SUBAGENT_HOME")
        task = json.loads((td / "task.json").read_text())
        self.assertEqual(task["state"], "finished")
        self.assertEqual(task["exit_code"], 0)

        patch_path = Path(self.field(p.stdout, "patch"))
        patch = patch_path.read_text()
        self.assertIn("hello.txt", patch)
        self.assertIn("+edited by worker", patch)

        # The user's repository is untouched: same content, nothing uncommitted.
        self.assertEqual((self.repo / "hello.txt").read_text(), "hello\n")
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")

    def test_uncommitted_and_untracked_files_are_seen_by_worker_not_in_patch(self):
        self.init_repo({"a.txt": "kept\n", "b.txt": "original\n"})
        (self.repo / "b.txt").write_text("uncommitted change\n")  # not committed
        (self.repo / "c.txt").write_text("new file\n")            # not tracked, not ignored

        seen = self.tmp / "seen.txt"
        p = self.task("run", "--name", "t2", "--brief", self.brief(),
                      FAKE_READ="b.txt,c.txt", FAKE_SEEN=seen,
                      FAKE_EDIT="d.txt", FAKE_CONTENT="worker's new file\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("FINISHED", p.stdout)

        seen_map = {rec["name"]: rec["content"] for rec in
                    map(json.loads, seen.read_text().splitlines())}
        self.assertEqual(seen_map["b.txt"], "uncommitted change\n")
        self.assertEqual(seen_map["c.txt"], "new file\n")

        patch = Path(self.field(p.stdout, "patch")).read_text()
        self.assertIn("d.txt", patch)
        self.assertNotIn("b.txt", patch)
        self.assertNotIn("c.txt", patch)

    def test_saved_check_runs_before_and_after_and_report_shows_real_result(self):
        self.init_repo({"README.md": "# repo\n"})
        p = self.task("setup", "--check", "gate=test ! -e sabotage")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("check gate:", p.stdout)

        # The worker breaks the check but still claims success.
        log = self.tmp / "fake.log"
        p = self.task("run", "--name", "t3", "--brief", self.brief(),
                      FAKE_LOG=log, FAKE_TOUCH="sabotage")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("checks FAIL: gate", p.stdout)
        # The check did pass before the worker started...
        self.assertRegex(p.stdout, r"gate:\s+passed in \d+s -> FAILED \(exit 1\)")

        td = self.task_path("t3")
        task = json.loads((td / "task.json").read_text())
        self.assertEqual(task["before"]["gate"]["code"], 0)
        self.assertNotEqual(task["after"]["gate"]["code"], 0)


    def test_failing_check_stops_run_before_worker_and_expect_fail_overrides(self):
        self.init_repo({"README.md": "# repo\n"})

        # The check fails already, so the run must stop before the worker starts.
        log = self.tmp / "never.log"
        p = self.task("run", "--name", "t4", "--brief", self.brief(),
                      "--check", "gate=false", FAKE_LOG=log)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("the worker was not started", p.stderr)
        self.assertFalse(Path(log).exists() and "start" in Path(log).read_text(),
                         "the fake qwen ran even though the check failed already")
        self.assertIsNone(self.task_path("t4"), "the task folder survived a stopped run")
        worktrees = [line for line in self.git(self.repo, "worktree", "list").splitlines()
                     if line.strip()]
        self.assertEqual(len(worktrees), 1, f"worktree was not removed: {worktrees}")

        # With --expect-fail the same run starts the worker.
        log2 = self.tmp / "started.log"
        p = self.task("run", "--name", "t5", "--brief", self.brief(),
                      "--check", "gate=false", "--expect-fail", "gate", FAKE_LOG=log2)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("start", Path(log2).read_text())
        td = self.task_path("t5")
        self.assertIsNotNone(td)
        task = json.loads((td / "task.json").read_text())
        self.assertNotEqual(task["before"]["gate"]["code"], 0)

    def test_reply_longer_than_max_reply_stops_the_worker(self):
        self.init_repo({"README.md": "# repo\n"})
        pidfile = self.tmp / "t6.pid"
        self.pidfiles.append(str(pidfile))
        p = self.task("run", "--name", "t6", "--brief", self.brief(),
                      "--max-reply", "100", FAKE_PID=pidfile,
                      FAKE_BEHAVIOR="longreply", FAKE_CHUNK="z" * 300)
        self.assertEqual(p.returncode, 1)  # an INCOMPLETE report exits non-zero
        self.assertIn("INCOMPLETE", p.stdout)
        self.assertIn("one reply went on too long without acting", p.stdout)
        self.assertIn("characters into one reply", p.stdout)

        task = json.loads((self.task_path("t6") / "task.json").read_text())
        self.assertEqual(task["exit_code"], "runaway")
        self.assertGreaterEqual(task["cut_off"]["length"], 300)
        pid = int(pidfile.read_text())
        self.wait_for(lambda: not self.alive(pid), what="the stopped fake qwen to die")

    def test_one_reply_may_last_as_long_as_the_task_unless_the_user_set_a_cap(self):
        self.init_repo({"README.md": "# repo\n"})
        seen = self.tmp / "env.json"
        for name, given, expected in (("e1", {}, str(7 * 60_000)),
                                      ("e2", {"QWEN_STREAM_MAX_LIFETIME_MS": "5"}, "5")):
            p = self.task("run", "--name", name, "--brief", self.brief(), "--minutes", "7",
                          FAKE_ENV_FILE=seen, **given)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(seen.read_text())["QWEN_STREAM_MAX_LIFETIME_MS"],
                             expected)

    def test_long_replies_that_keep_getting_lost_stop_the_worker(self):
        self.init_repo({"README.md": "# repo\n"})
        p = self.task("run", "--name", "l1", "--brief", self.brief(), FAKE_BEHAVIOR="lost")
        self.assertEqual(p.returncode, 1)
        self.assertIn("long replies kept ending", self.field(p.stdout, "status"))

    def test_ending_without_a_change_or_a_message_is_not_a_success(self):
        self.init_repo({"README.md": "# repo\n"})
        p = self.task("run", "--name", "s1", "--brief", self.brief(), "--check", "ok=true",
                      FAKE_BEHAVIOR="silent")
        self.assertEqual(p.returncode, 1)
        self.assertIn("without changing a file or saying why", self.field(p.stdout, "status"))

    def test_a_reply_cut_off_by_qwen_is_named_in_the_status(self):
        self.init_repo({"README.md": "# repo\n"})
        p = self.task("run", "--name", "c1", "--brief", self.brief(), FAKE_BEHAVIOR="cutoff")
        self.assertEqual(p.returncode, 1)
        self.assertIn("Qwen Code cut off one long reply", self.field(p.stdout, "status"))

    def test_stop_ends_a_running_task_and_leaves_no_worker(self):
        self.init_repo({"hello.txt": "hello\n"})
        log = self.tmp / "t7.log"
        pidfile = self.tmp / "t7.pid"
        self.pidfiles.append(str(pidfile))
        proc, out = self.start_task(
            "t7", FAKE_LOG=log, FAKE_PID=pidfile, FAKE_BEHAVIOR="hold",
            FAKE_RELEASE=self.tmp / "never-released")

        # Wait until the fake qwen is really running.
        self.wait_for(lambda: Path(log).exists() and "start" in Path(log).read_text(),
                      what="the worker to start")
        pid = int(pidfile.read_text())

        # This test doesn't collect the stopped run while `stop` waits for it, so `stop`
        # must see that an exited process is gone even when nobody has collected it.
        began = time.time()
        p = self.task("stop", "t7")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("stopped", p.stdout)
        self.assertLess(time.time() - began, 20)

        # The background run notices and prints its report; the fake qwen is gone.
        self.wait_for(lambda: proc.poll() is not None, what="the stopped run to exit")
        output = Path(out).read_text(errors="replace")
        self.assertIn("STOPPED on request", output)
        task = json.loads((self.task_path("t7") / "task.json").read_text())
        self.assertEqual(task["state"], "finished")
        self.assertEqual(task["exit_code"], "stopped")
        self.wait_for(lambda: not self.alive(pid), what="the fake qwen to die")

    def test_second_task_waits_for_slot_on_localhost_server_and_queue_shows_both(self):
        self.init_repo({"hello.txt": "hello\n"})
        # A localhost server: workers take turns, one at a time.
        self.write_settings({
            "model": {"name": "loc-model"},
            "modelProviders": {"loc": [{"id": "loc-model",
                                        "baseUrl": "http://localhost:8123/v1"}]}})
        p = self.task("queue", "--limit", "1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("at most 1 worker(s) at once", p.stdout)

        log = self.tmp / "slots.log"
        release_a = self.tmp / "release-a"   # created only below, to let task A finish
        proc_a, out_a = self.start_task(
            "qa", FAKE_TAG="A", FAKE_LOG=log, FAKE_BEHAVIOR="hold",
            FAKE_RELEASE=release_a)
        self.wait_for(lambda: Path(log).exists() and "A-start" in Path(log).read_text(),
                      what="the first worker to start")

        proc_b, out_b = self.start_task("qb", FAKE_TAG="B", FAKE_LOG=log)

        def qb_waiting():
            td = self.task_path("qb")
            return bool(td) and json.loads(
                (td / "task.json").read_text()).get("waiting") is True

        self.wait_for(qb_waiting, timeout=30, what="the second task to start waiting")

        p = self.task("queue")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = [line for line in p.stdout.splitlines() if "in" in line]
        self.assertTrue(any("active" in line and "qa" in line for line in lines),
                        f"no active qa in queue output:\n{p.stdout}")
        self.assertTrue(any("waiting" in line and "qb" in line for line in lines),
                        f"no waiting qb in queue output:\n{p.stdout}")

        # Let A finish; B may only start once its slot is free.
        release_a.touch()
        self.wait_for(lambda: proc_a.poll() is not None and proc_b.poll() is not None,
                      timeout=60, what="both tasks to finish")
        self.assertEqual(proc_a.returncode, 0)
        self.assertEqual(proc_b.returncode, 0)
        self.assertIn("FINISHED", Path(out_a).read_text(errors="replace"))
        self.assertIn("FINISHED", Path(out_b).read_text(errors="replace"))
        self.assertEqual(Path(log).read_text().splitlines(),
                         ["A-start", "A-end", "B-start", "B-end"])

    def test_resume_passes_the_first_rounds_session_id_to_qwen(self):
        self.init_repo({"hello.txt": "hello\n"})
        argv_file = self.tmp / "argv.txt"
        p = self.task("run", "--name", "r1", "--brief", self.brief(),
                      FAKE_SESSION_ID="sess-abc", FAKE_ARGV_FILE=argv_file)
        self.assertEqual(p.returncode, 0, p.stderr)

        rounds = [json.loads(line) for line in argv_file.read_text().splitlines()]
        self.assertEqual(len(rounds), 1, repr(argv_file.read_text()[:3000]))
        self.assertNotIn("--resume", rounds[0])

        p = self.task("resume", "r1", "--brief", self.brief("Follow up on the work."),
                      FAKE_ARGV_FILE=argv_file)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("round 2", p.stdout)

        rounds = [json.loads(line) for line in argv_file.read_text().splitlines()]
        self.assertEqual(len(rounds), 2)
        parts = rounds[1]
        self.assertIn("--resume", parts)
        self.assertEqual(parts[parts.index("--resume") + 1], "sess-abc")
        td = self.task_path("r1")
        self.assertTrue((td / "round-2.jsonl").is_file())

    def test_allow_refuses_broad_commands(self):
        self.init_repo({"README.md": "# repo\n"})
        for i, command in enumerate(("bash", "python3", "npm test && rm x")):
            with self.subTest(allow=command):
                name = f"bad{i}"
                p = self.task("run", "--name", name, "--brief", self.brief(),
                              "--allow", command)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("--allow", p.stderr)
                self.assertIn("too broad", p.stderr)
                # Nothing was created: the refusal comes before any task folder.
                self.assertIsNone(self.task_path(name))

    def test_clean_removes_the_worktree_and_the_task_folder(self):
        self.init_repo({"hello.txt": "hello\n"})
        p = self.task("run", "--name", "t8", "--brief", self.brief(),
                      FAKE_EDIT="hello.txt")
        self.assertEqual(p.returncode, 0, p.stderr)
        td = self.task_path("t8")
        self.assertIsNotNone(td)
        self.assertTrue((td / "worktree").is_dir())

        p = self.task("clean", "t8")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("removed", p.stdout)
        self.assertFalse(td.exists(), "the task folder survived clean")
        worktrees = [line for line in self.git(self.repo, "worktree", "list").splitlines()
                     if line.strip()]
        self.assertEqual(len(worktrees), 1, f"the worktree survived clean: {worktrees}")

    def test_run_records_the_project_of_every_worktree_of_a_repository(self):
        self.init_repo({"hello.txt": "hello\n"})
        # An entry from before this run must survive it.
        (self.home / "projects.json").write_text(json.dumps({"old-group": "elsewhere"}))

        wt = self.tmp / "second-checkout"
        self.git(self.repo, "worktree", "add", "--detach", str(wt), "HEAD")
        p = self.task("run", "--name", "pw1", "--brief", self.brief())
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.task("run", "--name", "pw2", "--brief", self.brief(), repo=wt)
        self.assertEqual(p.returncode, 0, p.stderr)

        known = json.loads((self.home / "projects.json").read_text())
        self.assertEqual(known["old-group"], "elsewhere")
        groups = [self.task_path("pw1").parent.name, self.task_path("pw2").parent.name]
        self.assertNotEqual(groups[0], groups[1], "the two checkouts share one group folder")
        for g in groups:
            self.assertEqual(known[g], "repo", f"group {g} was not mapped to the project")

    def test_clean_result_applied_records_the_patch_in_work_jsonl(self):
        self.init_repo({"hello.txt": "hello\n"})
        p = self.task("run", "--name", "w1", "--brief", self.brief(),
                      FAKE_EDIT="hello.txt", FAKE_CONTENT="edited by worker\n",
                      FAKE_EDIT2="brand-new.txt", FAKE_CONTENT2="one\ntwo\nthree\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        td = self.task_path("w1")
        group = td.parent.name

        p = self.task("clean", "w1", "--result", "applied")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(td.exists(), "the task folder survived clean")

        lines = (self.home / "work.jsonl").read_text().splitlines()  # there for good now
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertIsInstance(entry["ts"], int)
        self.assertLessEqual(abs(entry["ts"] - time.time()), 60)
        self.assertEqual(entry["group"], group)
        self.assertEqual(entry["task"], "w1")
        self.assertEqual(entry["project"], "repo")
        self.assertEqual(entry["result"], "applied")
        self.assertEqual(entry["rounds"], 1)
        # hello.txt changed by one line, brand-new.txt added three more.
        self.assertEqual((entry["files"], entry["added"], entry["removed"]), (2, 4, 1))

    def test_clean_without_result_records_null_and_keeps_the_line(self):
        self.init_repo({"hello.txt": "hello\n"})
        p = self.task("run", "--name", "w2", "--brief", self.brief())
        self.assertEqual(p.returncode, 0, p.stderr)

        p = self.task("clean", "w2")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIsNone(self.task_path("w2"), "the task folder survived clean")

        entry = json.loads((self.home / "work.jsonl").read_text().splitlines()[0])
        self.assertIsNone(entry["result"], "clean without --result must record null")
        self.assertEqual((entry["files"], entry["added"], entry["removed"]), (0, 0, 0))

    def test_too_many_tool_calls_without_an_edit_stop_the_worker(self):
        self.init_repo({"README.md": "# repo\n"})
        pidfile = self.tmp / "t9.pid"
        self.pidfiles.append(str(pidfile))
        p = self.task("run", "--name", "t9", "--brief", self.brief(),
                      "--max-reading", "2", FAKE_PID=pidfile,
                      FAKE_BEHAVIOR="reading", FAKE_TOOL="read_file",
                      FAKE_CALLS="3", FAKE_SLEEP="8")
        self.assertEqual(p.returncode, 1)
        self.assertIn("INCOMPLETE", p.stdout)
        self.assertIn("many tool calls without changing a file", p.stdout)
        task = json.loads((self.task_path("t9") / "task.json").read_text())
        self.assertEqual(task["exit_code"], "reading")
        pid = int(pidfile.read_text())
        self.wait_for(lambda: not self.alive(pid), what="the stopped fake qwen to die")

    def test_editing_a_file_before_the_limit_does_not_stop_the_worker(self):
        self.init_repo({"README.md": "# repo\n"})
        # Three tool calls, but the first one is an edit, so --max-reading 2 must not fire.
        # The worker stays up long enough for the limit to be checked.
        p = self.task("run", "--name", "t10", "--brief", self.brief(),
                      "--max-reading", "2", FAKE_BEHAVIOR="reading",
                      FAKE_TOOL="edit", FAKE_CALLS="3", FAKE_SLEEP="3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("FINISHED", p.stdout)
        task = json.loads((self.task_path("t10") / "task.json").read_text())
        self.assertEqual(task["exit_code"], 0)

    def test_effort_sets_reasoning_effort_in_the_worktree_only(self):
        original = {"model": {"name": "repo-model", "temperature": 0.5}, "keepMe": True}
        self.init_repo({"hello.txt": "hello\n",
                        ".qwen/settings.json": json.dumps(original, indent=2) + "\n"})
        p = self.task("run", "--name", "t12", "--brief", self.brief(), "--effort", "low",
                      FAKE_EDIT="hello.txt", FAKE_CONTENT="edited\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("FINISHED", p.stdout)
        self.assertIn("effort low", p.stdout)

        worktree = Path(self.field(p.stdout, "worktree"))
        written = json.loads((worktree / ".qwen/settings.json").read_text())
        self.assertEqual(written["model"]["reasoningEffort"], "low")
        # What the repository already had is kept.
        self.assertEqual(written["model"]["name"], "repo-model")
        self.assertEqual(written["model"]["temperature"], 0.5)
        self.assertTrue(written["keepMe"])

        patch = Path(self.field(p.stdout, "patch")).read_text()
        self.assertIn("hello.txt", patch)
        self.assertNotIn(".qwen/settings.json", patch)
        # The repository's own settings are untouched.
        self.assertEqual(json.loads((self.repo / ".qwen/settings.json").read_text()),
                         original)

    @staticmethod
    def alive(pid):
        if os.name == "nt":  # there signal 0 is Ctrl-C, not a probe; use the script's own
            import importlib.util
            spec = importlib.util.spec_from_file_location("qwen_task", SCRIPT)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.windows_alive(pid)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def test_link_is_readable_in_the_worktree_and_clean_leaves_its_target(self):
        # On Windows the link is a junction, and removing the worktree must not delete
        # through it into the user's checkout.
        self.init_repo({".gitignore": "deps/\n", "a.txt": "a\n"})
        (self.repo / "deps").mkdir()
        (self.repo / "deps" / "lib.txt").write_text("library\n")
        seen = self.tmp / "seen.txt"
        p = self.task("run", "--name", "lk", "--brief", self.brief(), "--link", "deps",
                      FAKE_READ="deps/lib.txt", FAKE_SEEN=seen)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(json.loads(seen.read_text().splitlines()[0])["content"], "library\n")
        self.assertNotIn("deps", Path(self.field(p.stdout, "patch")).read_text())

        p = self.task("clean", "--result", "rejected", "lk")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual((self.repo / "deps" / "lib.txt").read_text(), "library\n")
        self.assertIsNone(self.task_path("lk"))

    def test_check_scripts_have_unix_line_endings(self):
        self.init_repo({"a.txt": "a\n"})
        p = self.task("run", "--name", "le", "--brief", self.brief(), "--check", "ok=true")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        script = self.task_path("le") / "worktree" / ".qwen-task" / "ok"
        self.assertNotIn(b"\r", script.read_bytes())

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_on_windows_the_worker_gets_git_bash_as_its_shell(self):
        self.init_repo({"a.txt": "a\n"})
        seen = self.tmp / "env.json"
        p = self.task("run", "--name", "gb", "--brief", self.brief(), FAKE_ENV_FILE=seen)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        env = {k.upper(): v for k, v in json.loads(seen.read_text()).items()}
        self.assertTrue(env["MSYSTEM"].startswith(("MINGW", "MSYS")), env["MSYSTEM"])
        first = env["PATH"].split(os.pathsep)[0]
        self.assertTrue((Path(first) / "bash.exe").is_file(), first)
        self.assertNotIn("system32", first.lower())

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_on_windows_stop_on_a_task_waiting_for_a_slot_ends_it(self):
        self.write_settings({"model": {"name": "here"}, "modelProviders": {"openai": [
            {"id": "here", "baseUrl": "http://localhost:1/v1"}]}})
        self.init_repo({"a.txt": "a\n"})
        release = self.tmp / "release"
        pid1 = self.tmp / "pid1"
        self.pidfiles.append(pid1)
        first, _ = self.start_task("w1", FAKE_BEHAVIOR="hold", FAKE_RELEASE=release,
                                   FAKE_PID=pid1)
        self.wait_for(pid1.exists, what="the first worker to start")
        second, out = self.start_task("w2")
        self.wait_for(lambda: self.task_path("w2") and json.loads(
            (self.task_path("w2") / "task.json").read_text()).get("waiting"),
            what="the second task to wait for the slot")
        p = self.task("stop", "w2")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(second.wait(30), 130)
        task = json.loads((self.task_path("w2") / "task.json").read_text())
        self.assertEqual(task["exit_code"], "stopped")
        release.write_text("")
        self.assertEqual(first.wait(60), 0)


@unittest.skipUnless(os.name == "nt", "Windows only")
class WindowsLauncherTest(unittest.TestCase):
    """How qwen_task.py finds the program behind a qwen.cmd launcher."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("qwen_task", SCRIPT)
        self.q = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.q)
        self.tmp = Path(tempfile.mkdtemp(prefix="qwt-launcher-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_npm_shim_with_node_beside_it(self):
        cli = self.tmp / "node_modules" / "@qwen-code" / "qwen-code" / "cli.js"
        cli.parent.mkdir(parents=True)
        cli.write_text("")
        (self.tmp / "node.exe").write_text("")
        shim = self.tmp / "qwen.cmd"
        shim.write_text(
            '@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\n'
            'SETLOCAL\r\nCALL :find_dp0\r\n\r\nIF EXIST "%dp0%\\node.exe" (\r\n'
            '  SET "_prog=%dp0%\\node.exe"\r\n) ELSE (\r\n  SET "_prog=node"\r\n'
            '  SET PATHEXT=%PATHEXT:;.JS;=;%\r\n)\r\n\r\n'
            'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
            '"%dp0%\\node_modules\\@qwen-code\\qwen-code\\cli.js" %*\r\n')
        argv, env = self.q.windows_launcher(shim)
        self.assertEqual(Path(argv[0]).resolve(), (self.tmp / "node.exe").resolve())
        self.assertEqual(Path(argv[1]).resolve(), cli.resolve())

    def test_standalone_launcher_that_calls_a_second_cmd(self):
        inner = self.tmp / "qwen-code" / "bin" / "qwen.cmd"
        inner.parent.mkdir(parents=True)
        inner.write_text('@echo off\r\nsetlocal\r\nset "ROOT=%~dp0.."\r\n'
                         'set "QWEN_CODE_LAUNCHER_PATH=%ROOT%\\bin\\qwen.cmd"\r\n'
                         '"%ROOT%\\node\\node.exe" "%ROOT%\\lib\\cli-entry.js" %*\r\n'
                         'exit /b %ERRORLEVEL%\r\n')
        node = self.tmp / "qwen-code" / "node" / "node.exe"
        node.parent.mkdir()
        node.write_text("")
        outer = self.tmp / "qwen.cmd"
        outer.write_text(f'@echo off\r\ncall "{inner}" %*\r\n')
        argv, env = self.q.windows_launcher(outer)
        self.assertEqual(Path(argv[0]).resolve(), node.resolve())
        self.assertEqual(Path(argv[1]).resolve(),
                         (self.tmp / "qwen-code" / "lib" / "cli-entry.js").resolve())
        self.assertEqual(Path(env["QWEN_CODE_LAUNCHER_PATH"]).resolve(), inner.resolve())

    def test_a_launcher_it_cannot_read_is_an_error(self):
        odd = self.tmp / "qwen.cmd"
        odd.write_text("@echo off\r\nsomething-else %*\r\n")
        with self.assertRaises(SystemExit):
            self.q.windows_launcher(odd)


class QwenTaskModelsTest(Base):
    def test_models_says_that_the_aws_tunnel_is_not_local(self):
        # Port 1 refuses connections, so the result doesn't depend on this computer.
        self.init_repo({"a.txt": "a\n"})
        self.write_settings({"model": {"name": "here"}, "modelProviders": {"openai": [
            {"id": "here", "baseUrl": "http://localhost:1/v1"},
            {"id": "aws", "baseUrl": "http://127.0.0.1:2/v1"},
            {"id": "aws-bare", "baseUrl": "http://localhost:2"},
            {"id": "far", "baseUrl": "https://models.invalid/v1"}]}})
        p = self.task("models", QWEN_CLOUD_PORT="2")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = {x[2:].split()[0]: x for x in p.stdout.splitlines() if "http" in x}
        self.assertIn("[local, SERVER NOT RESPONDING", lines["here"])
        for name in ("aws", "aws-bare"):
            self.assertIn("[your AWS machine, SERVER NOT RESPONDING", lines[name])
            self.assertIn("code is sent there", lines[name])
            self.assertNotIn("local,", lines[name])
        self.assertIn("remote: code is sent to this host", lines["far"])


if __name__ == "__main__":
    unittest.main()
