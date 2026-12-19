#!/usr/bin/env python3
"""Report how much work Qwen got done for each project, next to Claude's usage.

  qwen_stats.py [--days N] [--project NAME]

Reads only: the run log Qwen Code keeps in QWEN_HOME/usage_record.jsonl (default
~/.qwen), and what qwen_task.py and usage_nudge.py leave in QWEN_SUBAGENT_HOME:
projects.json, work.jsonl and claude-usage.jsonl. A missing or broken file never
makes it fail; bad lines are skipped. Times in files are Unix seconds (run logs
in milliseconds). "Day" means the local calendar day. Standard library only.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

HOME = Path(os.environ.get("QWEN_SUBAGENT_HOME", Path.home() / ".cache" / "qwen-subagent"))
QWEN_HOME = Path(os.environ.get("QWEN_HOME", Path.home() / ".qwen"))
# The tag qwen_task.py puts at the end of a task group's folder name.
GROUP_TAG = re.compile(r"-[0-9a-f]{8}$")


def num(value):
    """A usable int or float, or None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def json_lines(path):
    """The dict entries of a JSON-lines file; a missing or broken one gives nothing."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # a broken or half-written line
        if isinstance(entry, dict):
            out.append(entry)
    return out


def load_json(path):
    """One JSON object from a file, or {} when it is missing or broken."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def run_task(entry):
    """The (group, task) a run belongs to, when it ran in a skill worktree."""
    parts = [p for p in re.split(r"[\\/]", str(entry.get("project") or "")) if p]
    if len(parts) >= 3 and parts[-1] == "worktree" and GROUP_TAG.search(parts[-3]):
        return (parts[-3], parts[-2])
    return None


def read_runs(path):
    """When each run ended in seconds, how long it took, its tokens and its task."""
    runs = []
    for e in json_lines(path):
        stamp = num(e.get("timestamp"))
        if stamp is None:
            continue  # no end time, so nowhere to put it on the day axis
        models = e.get("models") if isinstance(e.get("models"), dict) else {}
        tokens = sum(num(m.get("outputTokens")) or 0 for m in models.values()
                     if isinstance(m, dict))
        runs.append({"task": run_task(e), "end": stamp / 1000.0,
                     "seconds": (num(e.get("durationMs")) or 0) / 1000.0, "tokens": tokens})
    return runs


def read_work(path):
    """The usable work.jsonl lines: those with a timestamp and a group and task."""
    return [e for e in json_lines(path) if num(e.get("ts")) is not None
            and isinstance(e.get("group"), str) and isinstance(e.get("task"), str)]


def read_claude(path):
    """The usable claude-usage.jsonl lines: those with a timestamp."""
    return [e for e in json_lines(path) if num(e.get("ts")) is not None]


def project_of_group(group, known):
    """The recorded project of a group, else its name without the -xxxxxxxx tag."""
    return known.get(group) or GROUP_TAG.sub("", group)


def day_of(ts):
    """The local calendar day a timestamp falls on."""
    return datetime.fromtimestamp(ts).date()


def week_pct(entry):
    """The weekly percentage and reset time of an entry, when it has usable ones."""
    w = entry.get("seven_day") if isinstance(entry.get("seven_day"), dict) else {}
    pct, resets = num(w.get("used_percentage")), num(w.get("resets_at"))
    return (pct, resets) if pct is not None else None


def claude_daily(entries, cutoff):
    """Per local day of the period: the last weekly percentage and that day's growth.

    An increase belongs to the day of the later entry; when resets_at moves more
    than an hour forward a new week began, so the whole percentage counts. Entries
    from before the period are only the starting point for its first day, and the
    very first entry adds nothing. Decreases are ignored.
    """
    weekly, growth = {}, {}
    prev = None  # (percentage, resets_at) of the previous entry with a usable reading
    for e in sorted(entries, key=lambda e: e["ts"]):
        reading = week_pct(e)
        if reading is None:
            continue
        pct, resets = reading
        fresh = (prev is not None and e["ts"] >= cutoff and prev[1] is not None
                 and resets is not None and resets - prev[1] > 3600)
        if fresh:
            day = day_of(e["ts"])
            growth[day] = growth.get(day, 0) + pct  # a new week began: all of it counts
        elif prev is not None and e["ts"] >= cutoff and pct > prev[0]:
            day = day_of(e["ts"])
            growth[day] = growth.get(day, 0) + (pct - prev[0])
        if e["ts"] >= cutoff:
            weekly[day_of(e["ts"])] = pct  # the last reading of the day wins
        prev = reading
    return weekly, growth


def table2_rows(weekly, growth, per):
    """One row per day in the period that has any data, oldest first."""
    hours, lines = {}, {}
    for p in per.values():
        for day, sec in p["day_hours"].items():
            hours[day] = hours.get(day, 0.0) + sec / 3600.0
        for day, pair in p["day_lines"].items():
            total = lines.setdefault(day, [0, 0])
            total[0] += pair[0]
            total[1] += pair[1]
    days = set(weekly) | set(growth) | set(hours) | set(lines)
    return [[day.isoformat(),
             f"{weekly[day]:.0f}%" if day in weekly else "-",
             f"+{growth.get(day, 0):.0f}%" if day in weekly else "-",
             f"{hours[day]:.1f}" if day in hours else "-",
             f"+{lines[day][0]} -{lines[day][1]}" if day in lines else "-"]
            for day in sorted(days)]


def fmt_tokens(n):
    """950 stays 950; thousands become 12k; millions one decimal: 1.3M."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{round(n / 1000)}k"
    return str(int(n))


def aggregate(runs, work, known, cutoff):
    """Per project of the period: its tasks, each task's latest work line, and runs."""
    per = {}

    def bucket(group):
        name = project_of_group(group, known)
        return per.setdefault(name, {"tasks": set(), "latest": {}, "hours": 0.0,
                                     "tokens": 0, "added": 0, "removed": 0,
                                     "day_hours": {}, "day_lines": {}})

    for run in runs:
        if not run["task"] or run["end"] < cutoff:
            continue
        p = bucket(run["task"][0])
        p["tasks"].add(run["task"])
        p["hours"] += run["seconds"]
        p["tokens"] += run["tokens"]
        day = day_of(run["end"])
        p["day_hours"][day] = p["day_hours"].get(day, 0.0) + run["seconds"]
    for e in sorted(work, key=lambda e: e["ts"]):
        if e["ts"] < cutoff:
            continue
        task = (e["group"], e["task"])
        bucket(e["group"])["tasks"].add(task)
        # Later lines overwrite earlier ones: a resumed task is told by its latest.
        bucket(e["group"])["latest"][task] = e
    for p in per.values():
        for line in p["latest"].values():
            if line.get("result") in ("applied", "partly"):
                added, removed = num(line.get("added")) or 0, num(line.get("removed")) or 0
                p["added"] += added
                p["removed"] += removed
                pair = p["day_lines"].setdefault(day_of(line["ts"]), [0, 0])
                pair[0] += added
                pair[1] += removed
    return per


def result_counts(p):
    """How many of a project's tasks its latest work lines call applied, partly or rejected."""
    counts = {"applied": 0, "partly": 0, "rejected": 0}
    for line in p["latest"].values():
        if line.get("result") in counts:
            counts[line["result"]] += 1
    return counts


def table1_rows(per):
    """One row per project, most hours first, then a total."""
    rows = []
    sums = {"tasks": 0, "applied": 0, "partly": 0, "rejected": 0, "unknown": 0,
            "added": 0, "removed": 0, "hours": 0.0, "tokens": 0}
    for name, p in sorted(per.items(), key=lambda kv: (-kv[1]["hours"], kv[0])):
        counts = result_counts(p)
        tasks = len(p["tasks"])
        unknown = tasks - sum(counts.values())
        rows.append([name, tasks, counts["applied"], counts["partly"], counts["rejected"],
                     unknown, f"+{p['added']} -{p['removed']}", f"{p['hours'] / 3600:.1f}",
                     fmt_tokens(p["tokens"])])
        sums["tasks"] += tasks
        for k in ("applied", "partly", "rejected"):
            sums[k] += counts[k]
        sums["unknown"] += unknown
        sums["added"] += p["added"]
        sums["removed"] += p["removed"]
        sums["hours"] += p["hours"] / 3600.0
        sums["tokens"] += p["tokens"]
    if rows:
        rows.append(["total", sums["tasks"], sums["applied"], sums["partly"], sums["rejected"],
                     sums["unknown"], f"+{sums['added']} -{sums['removed']}",
                     f"{sums['hours']:.1f}", fmt_tokens(sums["tokens"])])
    return rows


def print_table(header, rows):
    """Print an aligned table: the first column left, the rest right."""
    cells = [[str(c) for c in header]] + [[str(c) for c in row] for row in rows]
    widths = [max(len(r[i]) for r in cells) for i in range(len(header))]

    def line(cells):
        return "  ".join(c.ljust(widths[0]) if i == 0 else c.rjust(widths[i])
                         for i, c in enumerate(cells))

    print(line(cells[0]))
    for row in cells[1:]:
        print(line(row))


def main():
    if os.name == "nt":  # piped output is in the ANSI code page there
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7, help="how far back to count (default: 7)")
    ap.add_argument("--project", help="limit the Qwen side of the report to this project")
    a = ap.parse_args()

    cutoff = time.time() - a.days * 86400
    runs = read_runs(QWEN_HOME / "usage_record.jsonl")
    work = read_work(HOME / "work.jsonl")
    known = load_json(HOME / "projects.json")
    per = aggregate(runs, work, known, cutoff)
    if not per:  # nothing Qwen happened in the period: say so instead of empty tables
        span = f"{a.days} day" if a.days == 1 else f"{a.days} days"
        print(f"No Qwen tasks or runs recorded in the last {span}.")
        return

    shown = {n: p for n, p in per.items() if not a.project or n == a.project}
    rows = table1_rows(shown)
    if rows:
        print_table(["project", "tasks", "applied", "partly", "rejected", "unknown",
                     "lines used", "hours", "tokens written"], rows)
    if direct := sum(1 for r in runs if not r["task"] and r["end"] >= cutoff):
        print(f"\n{direct} run(s) started directly, outside any skill worktree, are "
              "left out of the tables.")
    if a.project:
        print("(Claude's usage covers all projects.)")

    weekly, growth = claude_daily(read_claude(HOME / "claude-usage.jsonl"), cutoff)
    rows2 = table2_rows(weekly, growth, shown)
    if rows2:
        print()
        print_table(["day", "Claude weekly used", "Claude used that day",
                     "Qwen hours", "Qwen lines used"], rows2)


if __name__ == "__main__":
    main()