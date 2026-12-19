#!/usr/bin/env python3
"""Nudge Claude Code towards Qwen when a Claude usage limit is going too fast.

  usage_nudge.py statusline   status line command: shows usage, and saves it
  usage_nudge.py hook         UserPromptSubmit hook: adds a note when over budget

Claude Code gives usage numbers only to the status line, so that half saves them
to a file all sessions share and the hook half reads it. Neither may ever get in
the way of a session: on any problem they print nothing and succeed.
Standard library only.
"""
import json
import os
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("QWEN_SUBAGENT_HOME", Path.home() / ".cache" / "qwen-subagent"))
STATE = HOME / "usage.json"
USAGE_LOG = HOME / "claude-usage.jsonl"
DAY = 86400

# The 5-hour limit: nudge above this percentage used, if more than this long is left.
FIVE_HOUR_PERCENT, FIVE_HOUR_LEFT = 80, 3600
# The weekly limit: (at least this many days until the reset, nudge above this percentage)
SCHEDULE = [(4, 50), (3, 65), (2, 75), (0, 85)]


def threshold(days_left):
    return next(percent for days, percent in SCHEDULE if days_left >= days)


def over_budget(usage, now):
    """The limits that are going too fast, each described in words."""
    found = []
    if week := usage.get("seven_day"):
        days = (week["resets_at"] - now) / DAY
        if days > 0 and week["used_percentage"] > threshold(days):
            found.append(f"weekly limit is {week['used_percentage']:.0f}% used with "
                         f"{days:.1f} days until it resets")
    if five := usage.get("five_hour"):
        left = five["resets_at"] - now
        if left > FIVE_HOUR_LEFT and five["used_percentage"] > FIVE_HOUR_PERCENT:
            found.append(f"5-hour limit is {five['used_percentage']:.0f}% used with "
                         f"{left / 3600:.1f} hours until it resets")
    return found


def windows(limits):
    """The usable entries among the two limits; either can be missing."""
    out = {}
    for name in ("seven_day", "five_hour"):
        try:
            out[name] = {k: float(limits[name][k]) for k in ("used_percentage", "resets_at")}
        except (KeyError, TypeError, ValueError):
            pass
    return out


def load():
    try:
        return windows(json.loads(STATE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def newest(limit, saved, now):
    """Usage only grows until a reset, so an idle session can't put an old number back."""
    if not saved or saved["resets_at"] <= now or limit["resets_at"] > saved["resets_at"] + 3600:
        return limit
    if limit["resets_at"] < saved["resets_at"] - 3600:
        return saved
    return max(limit, saved, key=lambda w: w["used_percentage"])


def log_usage(usage, saved, now):
    """Append what changed since the last reading to claude-usage.jsonl.

    An idle status line adds nothing: a limit is logged only when its percentage
    moved, its reset moved by more than an hour, or it is new. A failure here
    must never stop the status line from being printed.
    """
    def moved(name):
        x, was = usage.get(name), saved.get(name)
        return bool(x) and (not was or x["used_percentage"] != was["used_percentage"]
                            or abs(x["resets_at"] - was["resets_at"]) > 3600)

    if not any(moved(n) for n in ("seven_day", "five_hour")):
        return
    entry = {"ts": int(now)}
    for name in ("seven_day", "five_hour"):
        if usage.get(name):
            entry[name] = usage[name]
    HOME.mkdir(parents=True, exist_ok=True)
    with USAGE_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def statusline(data):
    now, saved = time.time(), load()
    seen = windows(data.get("rate_limits") or {})
    usage = {**saved, **{n: newest(x, saved.get(n), now) for n, x in seen.items()}}
    try:
        if usage != saved:
            HOME.mkdir(parents=True, exist_ok=True)
            tmp = STATE.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(usage), encoding="utf-8")
            tmp.replace(STATE)
        log_usage(usage, saved, now)
    except Exception:
        pass  # saving the numbers must never stop the line from being printed
    parts = [(data.get("model") or {}).get("display_name") or "Claude"]
    for name, label, unit, size in (("seven_day", "week", "d", DAY), ("five_hour", "5h", "h", 3600)):
        x = usage.get(name)
        if x and x["resets_at"] > now:
            parts.append(f"{label} {x['used_percentage']:.0f}% used, "
                         f"{(x['resets_at'] - now) / size:.1f}{unit} left")
    if over_budget(usage, now):
        parts.append("Qwen preferred")
    print(" | ".join(parts))


def hook(_data):
    over = over_budget(load(), time.time())
    if not over:
        return
    note = (
        f"Automatic usage note: the user's Claude {', and their '.join(over)}. That is over the "
        "budget they set. To make it last, they want coding work delegated to Qwen by default: "
        "use the qwen-subagent skill, which says how to size a task to the model behind it. Hand "
        "over as much as that model can handle. Do it yourself when the edit is smaller than the "
        "brief would be, or when the work is beyond the model or security-sensitive. Prefer Qwen "
        "to Claude subagents, and keep your own reading and output lean. If Qwen isn't "
        "available, say so and carry on. What the user asks for in this session comes first.")
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": note}}))


if __name__ == "__main__":
    try:
        if os.name == "nt":  # Claude Code talks UTF-8; Windows pipes default to the ANSI page
            for stream in (sys.stdin, sys.stdout):
                stream.reconfigure(encoding="utf-8", errors="replace")
        {"statusline": statusline, "hook": hook}[sys.argv[1]](json.load(sys.stdin))
    except Exception:
        pass
