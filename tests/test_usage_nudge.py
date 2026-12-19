"""End-to-end tests for qwen-subagent/scripts/usage_nudge.py statusline logging.

Each test runs the script as a subprocess with QWEN_SUBAGENT_HOME pointed at a
temporary folder, so the real one is never read or written, and feeds it a status
line on stdin the way Claude Code does. The log under test is claude-usage.jsonl:
one line per reading that changed since the previous one.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "qwen-subagent" / "scripts" / "usage_nudge.py"


class UsageNudgeE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qun-test-"))
        self.home = self.tmp / "cache"          # QWEN_SUBAGENT_HOME
        self.home.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def statusline(self, rate_limits, home=None):
        data = {"model": {"display_name": "Claude"}, "rate_limits": rate_limits}
        p = subprocess.run([sys.executable, str(SCRIPT), "statusline"],
                           input=json.dumps(data), capture_output=True, text=True, encoding="utf-8", timeout=30,
                           env={**os.environ,
                                "QWEN_SUBAGENT_HOME": str(home or self.home),
                                "TZ": "UTC"})
        return p

    def log_lines(self):
        f = self.home / "claude-usage.jsonl"
        if not f.is_file():
            return []
        return [json.loads(line) for line in f.read_text().splitlines()]


class StatuslineLogTest(UsageNudgeE2ETest):

    def test_first_reading_is_logged_and_the_same_reading_adds_nothing(self):
        week = {"used_percentage": 88.0, "resets_at": time.time() + 3 * 86400}
        five = {"used_percentage": 40.5, "resets_at": time.time() + 1800}

        p = self.statusline({"seven_day": week, "five_hour": five})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Claude", p.stdout)  # the status line is printed as before

        entries = self.log_lines()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertIsInstance(entry["ts"], int)
        self.assertLessEqual(abs(entry["ts"] - time.time()), 60)
        # Both limits are written as they came in.
        self.assertEqual(entry["seven_day"], week)
        self.assertEqual(entry["five_hour"], five)

        # The same reading again: an idle status line adds nothing.
        p = self.statusline({"seven_day": dict(week), "five_hour": dict(five)})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.log_lines()), 1, "a repeated reading added a log line")

    def test_only_real_changes_add_a_line(self):
        week_reset = time.time() + 3 * 86400
        five_reset = time.time() + 1800
        first = {"seven_day": {"used_percentage": 88.0, "resets_at": week_reset},
                 "five_hour": {"used_percentage": 40.0, "resets_at": five_reset}}
        self.statusline(first)

        # The same reading again adds nothing...
        self.statusline({"seven_day": dict(first["seven_day"]),
                         "five_hour": dict(first["five_hour"])})
        # ...and neither does a reset only 60 seconds later with the same percentage.
        self.statusline({"seven_day": {"used_percentage": 88.0, "resets_at": week_reset + 60},
                         "five_hour": dict(first["five_hour"])})
        self.assertEqual(len(self.log_lines()), 1, "an idle or barely moved reading was logged")

        # One percent more used is a change: it adds one line holding both limits
        # as they are in usage, the unchanged five-hour limit and all.
        p = self.statusline({"seven_day": {"used_percentage": 89.0, "resets_at": week_reset},
                             "five_hour": dict(first["five_hour"])})
        self.assertEqual(p.returncode, 0, p.stderr)
        entries = self.log_lines()
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1]["seven_day"], {"used_percentage": 89.0,
                                                   "resets_at": week_reset})
        self.assertEqual(entries[1]["five_hour"], first["five_hour"])

    def test_a_limit_missing_from_usage_is_left_out_of_the_line(self):
        week = {"used_percentage": 12.0, "resets_at": time.time() + 86400}
        p = self.statusline({"seven_day": dict(week)})
        self.assertEqual(p.returncode, 0, p.stderr)

        entries = self.log_lines()
        self.assertEqual(len(entries), 1)
        self.assertNotIn("five_hour", entries[0], "a missing limit was written to the log")
        self.assertEqual(entries[0]["seven_day"], week)


class UnwritableHomeTest(UsageNudgeE2ETest):

    def test_output_is_printed_even_when_home_cannot_be_written_to(self):
        # A file where a directory would have to be: every write under it fails.
        blocker = self.tmp / "blocker"
        blocker.write_text("not a directory")
        p = self.statusline({"seven_day": {"used_percentage": 91.0,
                                           "resets_at": time.time() + 86400}},
                            home=blocker / "cache")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Claude", p.stdout)
        self.assertIn("week", p.stdout)


if __name__ == "__main__":
    unittest.main()