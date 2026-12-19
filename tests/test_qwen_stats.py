"""End-to-end tests for qwen-subagent/scripts/qwen_stats.py.

Each test writes fixture files into temporary folders, points QWEN_SUBAGENT_HOME,
QWEN_HOME and HOME at them (the real ones are never read), sets TZ=UTC and runs
the script as a subprocess. Dates in the fixtures are written relative to now, on
whole local days, so the expected numbers do not depend on when the test runs.
"""

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "qwen-subagent" / "scripts" / "qwen_stats.py"


def noon(days_ago=0, hour=12):
    """A timestamp at `hour`:00 UTC on the day `days_ago` before today."""
    today = dt.datetime.now(dt.timezone.utc).date()
    return int(dt.datetime.combine(today - dt.timedelta(days=days_ago), dt.time(hour),
                                   tzinfo=dt.timezone.utc).timestamp())


def day_of(ts):
    """The UTC date a timestamp falls on, the way the script sees it under TZ=UTC."""
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).date().isoformat()


class QwenStatsE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qst-test-"))
        self.home = self.tmp / "cache"          # QWEN_SUBAGENT_HOME
        self.qhome = self.tmp / "qhome"         # QWEN_HOME
        for d in (self.home, self.qhome):
            d.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def stats(self, *args):
        p = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                           capture_output=True, text=True, encoding="utf-8", timeout=30,
                           env={**os.environ, "QWEN_SUBAGENT_HOME": str(self.home),
                                "QWEN_HOME": str(self.qhome),
                                "HOME": str(self.tmp / "no-such-home"), "TZ": "UTC"})
        return p

    def usage_record(self, entries):
        """Write Qwen Code's run log; a string entry is written as-is (a broken line)."""
        lines = [e if isinstance(e, str) else json.dumps(e) for e in entries]
        (self.qhome / "usage_record.jsonl").write_text("\n".join(lines) + "\n")

    def work(self, entries):
        lines = [e if isinstance(e, str) else json.dumps(e) for e in entries]
        (self.home / "work.jsonl").write_text("\n".join(lines) + "\n")

    def claude(self, entries):
        lines = [e if isinstance(e, str) else json.dumps(e) for e in entries]
        (self.home / "claude-usage.jsonl").write_text("\n".join(lines) + "\n")

    def projects(self, mapping):
        (self.home / "projects.json").write_text(json.dumps(mapping))

    @staticmethod
    def run_row(line, cells=9):
        """Split a table row into its name and its last `cells` columns."""
        parts = line.split()
        return " ".join(parts[:-cells]), parts[-cells:]

    @staticmethod
    def table2(output):
        """The day table's data rows as (day, weekly, growth, hours, lines used)."""
        lines = [l for l in output.splitlines() if l.strip()]
        start = next(i for i, l in enumerate(lines) if "Claude weekly used" in l)
        rows = []
        for line in lines[start + 1:]:
            parts = line.split()
            rows.append((parts[0], parts[1], parts[2], parts[3], " ".join(parts[4:])))
        return rows

    @staticmethod
    def table1(output):
        """The non-empty lines of the project table, up to the blank line before any note."""
        return [l for l in output.split("\n\n")[0].splitlines() if l.strip()]


class Table1Test(QwenStatsE2ETest):

    def test_one_project_with_bad_lines_skipped_reports_exact_numbers(self):
        group, task = "repo-x-1a2b3c4d", "pool-jc"
        self.projects({group: "alpha"})
        end = noon(days_ago=1, hour=9)
        self.usage_record([
            {"timestamp": end * 1000, "durationMs": 5_400_000, "models": {
                "m1": {"outputTokens": 900}, "m2": {"outputTokens": 50}},
             "project": str(self.home / group / task / "worktree"),
             "files": {"linesAdded": 7, "linesRemoved": 2}},
            "{ this is not JSON",                      # broken: skipped
            "[1, 2]",                                 # not an object: skipped
            {"durationMs": 60_000},                   # no end time: nowhere to put
        ])
        self.work([
            {"ts": noon(days_ago=1, hour=10), "group": group, "task": task,
             "project": "alpha", "result": "applied", "rounds": 2,
             "files": 2, "added": 7, "removed": 2},
            "not json at all",                        # broken: skipped
        ])

        p = self.stats()
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = [line for line in p.stdout.splitlines() if line.strip()]
        self.assertIn("tokens written", rows[0], "the tokens column heading is wrong")
        name, cells = self.run_row(rows[1])
        self.assertEqual(name, "alpha")
        # tasks applied partly rejected unknown lines used hours tokens written
        self.assertEqual(cells, ["1", "1", "0", "0", "0", "+7", "-2", "1.5", "950"])

    def test_two_groups_of_one_project_add_up_and_the_total_row_sums_them(self):
        self.projects({"g1-1a2b3c4d": "alpha", "g2-5e6f7a8b": "alpha"})
        # repo-y-cafebabe is not in projects.json: its project is repo-y.
        self.usage_record([
            {"timestamp": noon(2) * 1000, "durationMs": 3_600_000,
             "models": {"m": {"outputTokens": 600}, "n": {"outputTokens": 400}},
             "project": str(self.home / "g1-1a2b3c4d" / "t1" / "worktree")},
            {"timestamp": noon(1) * 1000, "durationMs": 7_200_000,
             "models": {"m": {"outputTokens": 2345}},
             "project": str(self.home / "g2-5e6f7a8b" / "t2" / "worktree")},
            {"timestamp": noon(1) * 1000, "durationMs": 1_800_000,
             "models": {"m": {"outputTokens": 250}},
             "project": str(self.home / "repo-y-cafebabe" / "t3" / "worktree")},
        ])
        self.work([
            {"ts": noon(1, 9), "group": "g1-1a2b3c4d", "task": "t1", "project": "alpha",
             "result": "applied", "rounds": 1, "files": 1, "added": 3, "removed": 1},
            {"ts": noon(1, 10), "group": "g2-5e6f7a8b", "task": "t2", "project": "alpha",
             "result": "applied", "rounds": 1, "files": 2, "added": 3, "removed": 1},
        ])

        p = self.stats()
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = self.table1(p.stdout)
        # Most hours first: alpha (3.0h), then repo-y (0.5h); the total comes last.
        self.assertEqual([self.run_row(r)[0] for r in rows[1:]], ["alpha", "repo-y", "total"])
        self.assertEqual(self.run_row(rows[1])[1],
                         ["2", "2", "0", "0", "0", "+6", "-2", "3.0", "3k"])
        self.assertEqual(self.run_row(rows[2])[1],
                         ["1", "0", "0", "0", "1", "+0", "-0", "0.5", "250"])
        # 1000 + 2345 + 250 = 3595 tokens; round(3.595) is 4, so the total reads 4k.
        self.assertEqual(self.run_row(rows[3])[1],
                         ["3", "2", "0", "0", "1", "+6", "-2", "3.5", "4k"])

    def test_two_runs_of_a_task_count_once_and_the_later_work_line_wins(self):
        self.projects({"gz-1234abcd": "gamma"})
        group = "gz-1234abcd"
        self.usage_record([
            {"timestamp": noon(2) * 1000, "durationMs": 3_600_000,
             "models": {"m": {"outputTokens": 100}},
             "project": str(self.home / group / "t1" / "worktree")},
            # The same task run again (a resume): still one task, both hours count.
            {"timestamp": noon(1) * 1000, "durationMs": 1_800_000,
             "models": {"m": {"outputTokens": 50}},
             "project": str(self.home / group / "t1" / "worktree")},
        ])
        self.work([
            # t1 was cleaned once already; its latest line is the one that counts.
            {"ts": noon(2, 14), "group": group, "task": "t1", "project": "gamma",
             "result": "rejected", "rounds": 1, "files": 5, "added": 50, "removed": 50},
            {"ts": noon(1, 15), "group": group, "task": "t1", "project": "gamma",
             "result": "applied", "rounds": 2, "files": 3, "added": 4, "removed": 1},
            # A rejected task's lines are not counted as used.
            {"ts": noon(1, 16), "group": group, "task": "t2", "project": "gamma",
             "result": "rejected", "rounds": 1, "files": 1, "added": 7, "removed": 7},
        ])

        p = self.stats()
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = [line for line in p.stdout.splitlines() if line.strip()]
        name, cells = self.run_row(rows[1])
        self.assertEqual(name, "gamma")
        # tasks applied partly rejected unknown lines used hours tokens written
        self.assertEqual(cells, ["2", "1", "0", "1", "0", "+4", "-1", "1.5", "150"])

    def test_direct_runs_are_left_out_and_counted_under_the_table(self):
        self.projects({"gd-aaaaaaaa": "delta"})
        now_ms = int(noon(1) * 1000)
        self.usage_record([
            {"timestamp": now_ms, "durationMs": 600_000, "models": {"m": {"outputTokens": 10}},
             "project": str(self.home / "gd-aaaaaaaa" / "t9" / "worktree")},
            # Started outside any skill worktree: left out of the tables, but counted.
            {"timestamp": now_ms, "durationMs": 900_000, "models": {"m": {"outputTokens": 5}},
             "project": "/home/u/elsewhere"},
            {"timestamp": now_ms, "durationMs": 300_000},  # no project at all
        ])

        p = self.stats()
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = [line for line in p.stdout.splitlines() if line.strip()]
        name, cells = self.run_row(rows[1])
        self.assertEqual(name, "delta")
        # The direct runs' hours (0.25h + 0.08h) are nowhere in this row.
        self.assertEqual(cells, ["1", "0", "0", "0", "1", "+0", "-0", "0.2", "10"])
        note = [line for line in rows[2:] if "directly" in line]
        self.assertEqual(len(note), 1, f"no direct-run line under the table:\n{p.stdout}")
        self.assertIn("2 run(s)", note[0])

    def test_days_and_project_limit_the_report(self):
        self.projects({"ga-11112222": "alpha", "gb-33334444": "beta"})
        self.usage_record([
            {"timestamp": noon(2) * 1000, "durationMs": 3_600_000,
             "models": {"m": {"outputTokens": 700}},
             "project": str(self.home / "ga-11112222" / "tA" / "worktree")},
            # Four days back: inside the default week, outside --days 3.
            {"timestamp": noon(4) * 1000, "durationMs": 1_800_000,
             "models": {"m": {"outputTokens": 800}},
             "project": str(self.home / "gb-33334444" / "tB" / "worktree")},
        ])
        self.work([
            {"ts": noon(2, 13), "group": "ga-11112222", "task": "tA", "project": "alpha",
             "result": "applied", "rounds": 1, "files": 1, "added": 5, "removed": 3},
            {"ts": noon(4, 13), "group": "gb-33334444", "task": "tB", "project": "beta",
             "result": "rejected", "rounds": 1, "files": 1, "added": 9, "removed": 9},
        ])

        p = self.stats()
        self.assertEqual(p.returncode, 0, p.stderr)
        names = [self.run_row(r)[0] for r in self.table1(p.stdout)[1:]]
        self.assertEqual(names, ["alpha", "beta", "total"], "the default week lost a project")

        # --days 3 counts back only three days: beta's run and work line fall out.
        p = self.stats("--days", "3")
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = [line for line in p.stdout.splitlines() if line.strip()]
        self.assertNotIn("beta", p.stdout, "--days 3 kept a project from before the period")
        self.assertEqual(self.run_row(rows[1])[1], ["1", "1", "0", "0", "0", "+5", "-3",
                                                    "1.0", "700"])

        # --project limits the table to one project and says Claude's columns stay whole.
        p = self.stats("--project", "alpha")
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = [line for line in p.stdout.splitlines() if line.strip()]
        self.assertNotIn("beta", p.stdout, "--project alpha kept another project's row")
        self.assertEqual(self.run_row(rows[1])[1], ["1", "1", "0", "0", "0", "+5", "-3",
                                                    "1.0", "700"])
        self.assertIn("all projects", p.stdout, "no line about Claude covering all projects")


class Table2Test(QwenStatsE2ETest):

    W1 = 1_797_000_000          # the weekly limit's resets_at inside one week
    W2 = W1 + 7 * 86400         # ... and after it reset once

    def fixture(self):
        self.projects({"gt-abcdef12": "epsilon"})
        group, task_a, task_b = "gt-abcdef12", "tA", "tB"
        # Floats, as Claude Code reports them.
        week = lambda pct, resets: {"seven_day": {"used_percentage": float(pct),
                                                  "resets_at": resets}}
        self.claude([
            "{ broken",                                   # skipped
            {"ts": noon(9), **week(90, self.W1)},         # before the period: a starting point
            {"ts": noon(5), "five_hour": {"used_percentage": 30,
                                          "resets_at": self.W2}},
            {"ts": noon(4, 8), **week(95, self.W1)},      # D-4: +5 over the pre-period reading
            {"ts": noon(4, 20), **week(95, self.W1)},     # D-4's last reading wins: 95%
            {"ts": noon(3, 20), **week(3, self.W2)},      # a new week began: all of it counts
            {"ts": noon(2, 10), **week(2, self.W2)},      # a decrease is ignored
            {"ts": noon(1, 6), **week(7, self.W2)},       # D-1: +5 ...
            {"ts": noon(1, 18), **week(9, self.W2)},      # ... and +2 more
        ])
        self.usage_record([
            {"timestamp": noon(3, 14) * 1000, "durationMs": 7_200_000,
             "models": {"m": {"outputTokens": 100}},
             "project": str(self.home / group / task_a / "worktree")},
            {"timestamp": noon(1, 9) * 1000, "durationMs": 5_400_000,
             "models": {"m": {"outputTokens": 200}},
             "project": str(self.home / group / task_b / "worktree")},
        ])
        self.work([
            {"ts": noon(3, 15), "group": group, "task": task_a, "project": "epsilon",
             "result": "applied", "rounds": 1, "files": 1, "added": 1, "removed": 0},
            {"ts": noon(2, 10), "group": group, "task": "tC", "project": "epsilon",
             "result": "rejected", "rounds": 1, "files": 1, "added": 99, "removed": 99},
            {"ts": noon(1, 10), "group": group, "task": task_b, "project": "epsilon",
             "result": "applied", "rounds": 1, "files": 2, "added": 6, "removed": 2},
        ])

    def test_the_day_table_spans_a_reset_and_ignores_decreases(self):
        self.fixture()
        p = self.stats()
        self.assertEqual(p.returncode, 0, p.stderr)
        # One row per day with any data, oldest first; the five-hour-only and the
        # pre-period days have no row.
        self.assertEqual(
            self.table2(p.stdout),
            [(day_of(noon(4)), "95%", "+5%", "-", "-"),
             (day_of(noon(3)), "3%", "+3%", "2.0", "+1 -0"),
             (day_of(noon(2)), "2%", "+0%", "-", "-"),
             (day_of(noon(1)), "9%", "+7%", "1.5", "+6 -2")])

    def test_project_filter_leaves_the_claude_columns_whole(self):
        self.fixture()
        p = self.stats("--project", "zeta")   # a project with no data of its own
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = self.table2(p.stdout)
        self.assertEqual(len(rows), 4, f"the day table lost rows:\n{p.stdout}")
        for day, weekly, growth, hours, lines in rows:
            self.assertEqual((hours, lines), ("-", "-"),
                             "a filtered project's Qwen columns still show data")
        # The Claude side is untouched by the filter.
        self.assertEqual([r[1] for r in rows], ["95%", "3%", "2%", "9%"])
        self.assertIn("all projects", p.stdout)


class EdgeCasesTest(QwenStatsE2ETest):

    def test_no_files_at_all_say_so_in_one_line(self):
        # Nothing was written anywhere: no run log, no work lines, nothing to read.
        p = self.stats()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No Qwen tasks or runs recorded in the last 7 days.", p.stdout)
        self.assertNotIn("tokens written", p.stdout, "an empty table was printed anyway")

    def test_claude_usage_without_any_qwen_data_still_says_so(self):
        # One reading of Claude's usage is not Qwen data: no tables, just the line.
        week = {"used_percentage": 12.0, "resets_at": noon(1) + 86400}
        self.claude([{"ts": noon(1), "seven_day": dict(week)},
                     {"ts": noon(days_ago=1, hour=13), "seven_day": dict(week)}])
        p = self.stats()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No Qwen tasks or runs", p.stdout)
        self.assertNotIn("Claude weekly used", p.stdout, "a Claude-only table was printed")

    def test_broken_projects_json_falls_back_to_the_group_name(self):
        (self.home / "projects.json").write_text("{ not json at all")
        group = "hz-deadbeef"  # a valid tag, but nothing is recorded for it
        self.usage_record([
            {"timestamp": noon(1) * 1000, "durationMs": 600_000,
             "models": {"m": {"outputTokens": 3}},
             "project": str(self.home / group / "t1" / "worktree")},
        ])
        self.work([
            "half a line {",                          # broken: skipped
            [1, 2],                                   # not an object: skipped
            {"ts": noon(1, 5), "group": group, "task": "t1", "result": "applied",
             "rounds": 1, "files": 1, "added": 2, "removed": 0},
        ])
        p = self.stats()
        self.assertEqual(p.returncode, 0, p.stderr)
        name, cells = self.run_row(self.table1(p.stdout)[1])
        # The group's own name without the -xxxxxxxx tag is the project.
        self.assertEqual(name, "hz")
        self.assertEqual(cells, ["1", "1", "0", "0", "0", "+2", "-0", "0.2", "3"])


if __name__ == "__main__":
    unittest.main()