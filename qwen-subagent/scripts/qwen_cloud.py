#!/usr/bin/env python3
"""Start, watch and remove one GPU machine in your own AWS account that serves Qwen.

  qwen_cloud.py up      [--spot] [--type TYPE] [--idle MIN] [--max-hours H] [--flow-logs ARN] [--yes]
  qwen_cloud.py status
  qwen_cloud.py connect
  qwen_cloud.py logs
  qwen_cloud.py down

The machine costs about $1.21 per hour, so this program never claims the machine is gone
unless AWS confirmed it, and creates nothing without --yes. `up` shows the price first
and stops; `down` removes the stack and the machine and says "Removed" only when AWS
returned an empty list of machines.

Region: --region, else the state file, else `aws configure get region`, else a refusal to
guess. Profile: --profile, else $AWS_PROFILE, else the state file, else none (the CLI's
default). Credentials are never read, printed or stored; sign in with e.g. `aws sso login`.

A place is an account plus a region; the profile only gets you there. The state file
remembers the account and whether a machine may still be live (`maybe_live`), so every
command can warn about a saved place it was not asked about, and no command ever claims
a machine is gone in a place AWS has not confirmed empty.

Every AWS call goes through one helper that runs the `aws` CLI as an argument list, adds
--region and --output json (and --profile only when there is one), sets AWS_PAGER="",
parses JSON and raises AwsError carrying stderr on failure. Uncaught, that prints the
last non-empty line of stderr and exits 1, with no traceback. Standard library only.
"""
import argparse
import contextlib
import http.client
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

WINDOWS = os.name == "nt"

STACK = "qwen-gpu"
LOCAL_PORT = int(os.environ.get("QWEN_CLOUD_PORT", 18434))
REMOTE_PORT = 8080
MODEL = "qwen4-35b-a3b-aws"
CONTEXT = 250000
POLL = float(os.environ.get("QWEN_CLOUD_POLL", 10))
DOWN_WAIT = float(os.environ.get("QWEN_CLOUD_DOWN_WAIT", 5 * 60))  # tests shorten this
GONE_WAIT = float(os.environ.get("QWEN_CLOUD_GONE_WAIT", 20 * 60))  # tests shorten this
READY_MINUTES = float(os.environ.get("QWEN_CLOUD_READY_MINUTES", 45))  # tests shorten this
HOME = Path(os.environ.get("QWEN_SUBAGENT_HOME", Path.home() / ".cache" / "qwen-subagent"))
STATE_FILE = HOME / "cloud.json"
TUNNEL_LOG = HOME / "cloud-tunnel.log"
TEMPLATE = Path(__file__).resolve().parents[1] / "cloud" / "aws.yaml"

TYPES = ["g5.2xlarge", "g6.2xlarge", "g7.2xlarge"]
# The largest --max-hours `up` accepts, 30 days: a longer "limit" is no limit on the bill.
MAX_HOURS = 720
# The account's vCPU quota for these machines, on demand and spot. New accounts start at 0.
QUOTAS = {False: ("L-DB2E81BA", "Running On-Demand G and VT instances"),
          True: ("L-3819A6DF", "All G and VT Spot Instance Requests")}
PLUGIN_URL = ("https://docs.aws.amazon.com/systems-manager/latest/userguide/"
              "session-manager-working-with-install-plugin.html")

# Stack states from which nothing more will ever happen.
FINAL_FAILURES = ("DELETE_COMPLETE", "DELETE_FAILED", "ROLLBACK_COMPLETE",
                  "ROLLBACK_FAILED", "CREATE_FAILED")


def die(msg):
    sys.exit(f"error: {msg}")


class AwsError(Exception):
    """One failed `aws` CLI call; the text is what it printed on stderr."""


class StartError(Exception):
    """A failure between the first create-stack call and a ready machine.

    `warn` says whether AWS may still be running something that costs money: false only
    when the last stack reached DELETE_COMPLETE, where AWS removed everything itself."""

    def __init__(self, msg, warn=True):
        super().__init__(msg)
        self.warn = warn


def aws(service, *args, profile=None, region):
    """Run one AWS API call as an argument list, never through a shell.

    Adds --region and --output json always, --profile only when there is one, sets
    AWS_PAGER="", parses the JSON answer (empty output means {}). Raises AwsError with
    stderr on any failure; callers that can go on without the answer catch it.
    """
    cmd = ["aws", service, *map(str, args), "--region", region, "--output", "json"]
    if profile:
        cmd += ["--profile", profile]
    # PYTHONUTF8 keeps the CLI's piped output UTF-8; on Windows it would otherwise
    # default to the ANSI code page and crash on non-ASCII output (PYTHONIOENCODING
    # is ignored by the frozen CLI, PYTHONUTF8 is not).
    p = subprocess.run(cmd, capture_output=True,
                       env={**os.environ, "AWS_PAGER": "", "PYTHONUTF8": "1"})
    if p.returncode != 0:
        raise AwsError(p.stderr.decode(errors="replace").strip())
    out = p.stdout.decode(errors="replace").strip()
    try:
        return json.loads(out) if out else {}
    except ValueError as e:
        raise AwsError(f"aws {service} returned no valid JSON: {e}") from e


def last_line(text):
    lines = [x for x in text.splitlines() if x.strip()]
    return lines[-1] if lines else "(no output)"


def load_state():
    """cloud.json, or {} when there is none. A refusal is not "none": the next save would
    write the empty state back and lose which region the machine is in."""
    for attempt in range(100):
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except PermissionError as e:  # Windows, while another process replaces it
            if attempt == 99:
                die(f"cannot read {STATE_FILE}: {e}")
            time.sleep(0.02)
        except (OSError, ValueError):
            return {}


def save_state(state):
    """Write cloud.json atomically with mode 0600 (on Windows, the profile folder's own
    permissions already keep other users out)."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_name(f"cloud.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        if not WINDOWS:
            os.fchmod(f.fileno(), 0o600)
    for attempt in range(100):
        try:
            tmp.replace(STATE_FILE)
            return
        except PermissionError:  # Windows, while another process is reading it
            if attempt == 99:
                raise
            time.sleep(0.02)


def resolve_profile(a):
    return a.profile or os.environ.get("AWS_PROFILE") or load_state().get("profile")


def configured_region(profile):
    """`aws configure get region`: plain text output, with no --region/--output flags."""
    cmd = ["aws", "configure", "get", "region"]
    if profile:
        cmd += ["--profile", profile]
    try:
        p = subprocess.run(cmd, capture_output=True)
    except OSError:
        return None
    region = p.stdout.decode(errors="replace").strip()
    return region or None


def resolve_region(a, profile):
    if a.region:
        return a.region
    region = load_state().get("region")
    if region:
        return region
    region = configured_region(profile)
    if not region:
        die("no region set; pass --region R (or save one with `up`, or run "
            "`aws configure`)")
    return region


def live_machines(profile, region):
    """Instances of this stack in any state that still exists; anything returned is live."""
    out = aws("ec2", "describe-instances", "--filters",
              f"Name=tag:aws:cloudformation:stack-name,Values={STACK}",
              "Name=instance-state-name,Values=pending,running,stopping,stopped",
              profile=profile, region=region)
    return [i for r in (out.get("Reservations") or []) for i in (r.get("Instances") or [])]


def find_stack(profile, region):
    """The stack dict from describe-stacks, or None when there is no such stack.

    Raises AwsError when AWS cannot be asked and the answer is not "it does not exist".
    """
    try:
        out = aws("cloudformation", "describe-stacks", "--stack-name", STACK,
                  profile=profile, region=region)
    except AwsError as e:
        if "does not exist" in str(e):
            return None
        raise
    stacks = out.get("Stacks") or []
    return stacks[0] if stacks else None


def stack_key(name_or_id):
    """The plain name of a stack, from either its name or its ARN."""
    if name_or_id.startswith("arn:"):
        parts = name_or_id.split("/")  # arn:...:stack/qwen-gpu/uuid -> qwen-gpu
        return parts[-2] if len(parts) >= 3 else name_or_id
    return name_or_id


def wait_stack_gone(profile, region, stack):
    """Poll by StackId until the stack is DELETE_COMPLETE or AWS no longer knows it.

    Raises AwsError when AWS cannot be asked and the answer is not "it does not exist",
    when the deletion fails outright (DELETE_FAILED), or after GONE_WAIT seconds — a
    stuck deletion must not make `down` wait forever.
    """
    stack_id = stack["StackId"] if isinstance(stack, dict) else str(stack)
    start = time.time()
    while True:
        try:
            out = aws("cloudformation", "describe-stacks", "--stack-name", stack_id,
                      profile=profile, region=region)
        except AwsError as e:
            if "does not exist" in str(e):
                return  # AWS has forgotten it entirely
            raise
        stacks = out.get("Stacks") or []
        entry = stacks[0] if stacks else {}
        status = entry.get("StackStatus", "")
        if not stacks or status == "DELETE_COMPLETE":
            return
        if status == "DELETE_FAILED":
            reason = entry.get("StackStatusReason") or "(AWS gave no reason)"
            raise AwsError(f"the deletion failed: {reason}")
        if time.time() - start > GONE_WAIT:
            raise AwsError(f"the stack was still deleting ({status}) after "
                           f"{GONE_WAIT / 60:g} minutes; check the CloudFormation console")
        time.sleep(POLL)


def tunnel_is_ours(pid):
    """Whether a saved pid is still our `aws ssm start-session` port forward.

    The localPortNumber token tells ours apart from the user's own Session Manager
    sessions, which must never be signalled.
    """
    try:
        args = command_line(pid).split()
    except OSError:
        return False
    port_arg = f"localPortNumber={LOCAL_PORT}"
    return ("ssm" in args and "start-session" in args
            and any(port_arg in a for a in args))


def command_line(pid):
    """The command line of a running process, or "" when there is none."""
    if WINDOWS:
        query = (f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}')"
                 ".CommandLine")
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", query],
                           capture_output=True)
    else:  # `ps` rather than /proc, which macOS does not have
        p = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                           capture_output=True)
    return p.stdout.decode(errors="replace")


def close_tunnel():
    """Signal the saved tunnel's process group, but only when it is still ours.

    A pid can be reused by another program after our tunnel exits; checking its command
    line first means that program is never signalled.
    """
    state = load_state()
    pid = state.get("tunnel_pid")
    if not pid:
        return
    if tunnel_is_ours(pid):
        if WINDOWS:  # no process groups; end aws.exe and the plugin it started
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        else:
            with contextlib.suppress(OSError):  # its group, as it was started detached
                os.killpg(pid, signal.SIGTERM)
    state["tunnel_pid"] = None
    save_state(state)


DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe(path):
    """(status, body) for a path on LOCAL_PORT; (None, b"") when nothing answers.

    A response that is not HTTP at all counts as no answer. Whether the port accepts a
    connection at all — whatever it then says over HTTP — is tunnel_state()'s business."""
    try:
        # Never through the system proxy: Windows doesn't skip it for 127.0.0.1 unless
        # told to, and the machine would then never look ready while it is billed.
        with DIRECT.open(f"http://127.0.0.1:{LOCAL_PORT}{path}", timeout=3) as r:
            return r.status, r.read()
    except (OSError, http.client.HTTPException):  # refused, reset, stuck or garbage
        return None, b""


def windows_listening(port):
    """Whether any TCP socket listens on this port, IPv4 or IPv6, on Windows.

    Connecting can't tell there: Windows retries a refused connection to localhost for
    about 2 seconds, so a closed port looks like a stuck listener. The system's own table
    of listening sockets answers at once, and also sees 0.0.0.0 and ::1."""
    import ctypes
    iphlpapi = ctypes.WinDLL("iphlpapi")
    # (address family, table class, bytes per row, where the port is in a row): IPv4's
    # basic listener table (MIB_TCPROW) and IPv6's with owners (MIB_TCP6ROW_OWNER_PID).
    for family, table, row, at in ((socket.AF_INET, 0, 20, 8), (socket.AF_INET6, 3, 56, 20)):
        size = ctypes.c_ulong(0)
        for _ in range(5):  # the table can grow between asking its size and reading it
            buf = ctypes.create_string_buffer(max(size.value, 4))
            err = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, family,
                                               table, 0)
            if err != 122:  # ERROR_INSUFFICIENT_BUFFER
                break
        if err:
            continue
        data = buf.raw
        for i in range(int.from_bytes(data[:4], "little")):
            start = 4 + i * row + at
            if int.from_bytes(data[start:start + 2], "big") == port:  # network order
                return True
    return False


def tunnel_state():
    """What is on LOCAL_PORT now: "open", "not ready", "other" or "closed".

    `open` needs proof it is our machine: the saved pid still runs our `aws ssm
    start-session`, /health answers 200 and /v1/models lists our model. Our own tunnel
    without that proof is merely "not ready" while the machine boots; a listener we did
    not start — even a healthy server listing another program's model — is "other"."""
    if WINDOWS:
        if not windows_listening(LOCAL_PORT):
            return "closed"
    else:
        try:
            socket.create_connection(("127.0.0.1", LOCAL_PORT), timeout=3).close()
        except ConnectionRefusedError:
            return "closed"  # nothing listens; any other error means something holds the port
        except OSError:
            pass
    pid = load_state().get("tunnel_pid")
    ours = bool(pid) and tunnel_is_ours(pid)
    health, _ = probe("/health")
    ids = []
    _, body = probe("/v1/models")
    try:  # garbage or no model list simply does not list our model
        data = json.loads(body)
        models = data["data"] if isinstance(data, dict) else None
        ids = [m.get("id", "") for m in models if isinstance(m, dict)] \
            if isinstance(models, list) else []
    except (ValueError, KeyError, TypeError):
        pass
    if not ours:
        return "other"  # the port answers, but we did not start that listener
    if health == 200 and MODEL in ids:
        return "open"
    if ids and MODEL not in ids:
        return "other"  # a healthy server listing another program's models is not ours
    return "not ready"  # booting, or healthy with no model list yet


def server_busy():
    """Whether the machine is answering requests right now; None when /metrics says nothing."""
    _, body = probe("/metrics")
    for line in body.decode(errors="replace").splitlines():
        if line.startswith("llamacpp:requests_processing"):
            try:
                return float(line.split()[1]) > 0
            except (IndexError, ValueError):
                pass
    return None


def on_demand_price(profile, region, itype):
    """The on-demand price per hour for one instance type; None when it is unknown.

    The pricing endpoint lives in us-east-1 whatever the machine's own region is.
    """
    filters = [("instanceType", itype), ("regionCode", region), ("operatingSystem", "Linux"),
               ("tenancy", "Shared"), ("preInstalledSw", "NA"), ("capacitystatus", "Used")]
    # One --filters with every value: the CLI keeps only the last of a repeated option, and
    # would then price some other machine.
    args = ["--service-code", "AmazonEC2", "--filters",
            *(f"Type=TERM_MATCH,Field={field},Value={value}" for field, value in filters)]
    try:  # the pricing endpoint lives in us-east-1, but the profile is still ours
        out = aws("pricing", "get-products", *args, profile=profile, region="us-east-1")
    except (AwsError, ValueError):
        return None
    prices = []  # every OnDemand price above zero; the lowest one is what we would pay
    for item in out.get("PriceList") or []:
        try:
            product = json.loads(item)
            for term in ((product.get("terms") or {}).get("OnDemand") or {}).values():
                for dim in (term.get("priceDimensions") or {}).values():
                    usd = float(dim["pricePerUnit"]["USD"])
                    if usd > 0:
                        prices.append(usd)
        except (ValueError, KeyError, TypeError):
            continue
    return min(prices) if prices else None


def spot_prices(profile, region, itype):
    """The newest spot price per zone, cheapest first; None when the lookup fails."""
    try:
        # Without --start-time AWS would send months of history for nothing.
        start = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        out = aws("ec2", "describe-spot-price-history", "--instance-types", itype,
                  "--product-descriptions", "Linux/UNIX", "--start-time", start,
                  profile=profile, region=region)
    except (AwsError, ValueError):
        return None
    newest = {}
    for e in out.get("SpotPriceHistory") or []:
        zone = e.get("AvailabilityZone", "")
        if zone and (zone not in newest
                     or e.get("Timestamp", "") > newest[zone].get("Timestamp", "")):
            newest[zone] = e
    try:
        return sorted((float(e["SpotPrice"]), zone) for zone, e in newest.items()) or None
    except (ValueError, KeyError, TypeError):
        return None


def running_seconds(machine):
    try:
        launch = datetime.fromisoformat(machine.get("LaunchTime", "").replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (datetime.now(timezone.utc) - launch).total_seconds()


def human_seconds(seconds):
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds} seconds"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} minutes"
    return f"{minutes // 60} hours {minutes % 60} minutes"


def elsewhere(profile, region, account):
    """The place `up` last saved when it is not this one and may still hold a machine.

    A place is an account plus a region; the profile is only how you get there. Returns
    a dict with the saved region, profile and account, or None when this is that place,
    nothing was ever saved, or `down` confirmed it empty (maybe_live false). An old state
    file without an account is compared by region and profile instead."""
    state = load_state()
    s_region, s_profile, s_account = (state.get("region"), state.get("profile"),
                                      state.get("account"))
    if not s_region or state.get("maybe_live") is False:
        return None
    if s_account:  # the same account and region are the same place, whatever the profile
        same = (s_account == account and s_region == region)
    else:
        same = ((s_region, s_profile) == (region, profile))
    return None if same else {"region": s_region, "profile": s_profile,
                              "account": s_account}


def down_command(region, profile):
    """How to run `down` in a saved place, as words that fit inside a sentence.

    With $AWS_PROFILE set and no saved profile, the bare command would sign in through
    that other environment variable and look at the wrong account's machines."""
    cmd = "`" + f"down --region {region}" + (f" --profile {profile}" if profile else "") + "`"
    if not profile and os.environ.get("AWS_PROFILE"):
        return f"{cmd} with AWS_PROFILE unset"
    return cmd


def warn_elsewhere(place, profile, account):
    """The WARNING line for a place `up` may have left a machine in that nobody checked."""
    where = (f"{place['region']} (account {place['account']})" if place["account"]
             else f"{place['region']} (profile {place['profile'] or 'default'})")
    line = (f"WARNING: `up` last started a machine in {where}; it was not checked here "
            f"and may still cost money. Run "
            f"{down_command(place['region'], place['profile'])} there.")
    if (place["account"] and place["profile"] == profile
            and place["account"] != account):
        # Same profile name signing in to another account now: the command alone would
        # look in the wrong place; a differing region is not this, though.
        line += (f" That profile signs in to a different account; sign in to account "
                 f"{place['account']} first, then run it.")
    print(line)


def cmd_status(a):
    check_aws()
    profile = resolve_profile(a)
    region = resolve_region(a, profile)
    account, _partition = caller_account(profile, region)
    machines = live_machines(profile, region)

    if not machines:
        print(f"No machine is running in {region} (account {account}, "
              f"profile {profile or 'default'}).")
        stack = find_stack(profile, region)
        if isinstance(stack, dict):
            status = stack.get("StackStatus", "?")
            if status == "CREATE_IN_PROGRESS":  # a machine may appear from it any minute
                print(f"The stack {STACK} is being created right now; a machine may be "
                      f"about to start and cost money. `down` stops it.")
            else:
                print(f"The leftover stack {STACK} ({status}) costs nothing; the next "
                      f"`up` or `down` removes it.")
        place = elsewhere(profile, region, account)
        if place:
            warn_elsewhere(place, profile, account)  # exit code stays 0; only a warning
        return

    if len(machines) > 1:  # every live machine must be visible, not just the first
        print("machines: " + ", ".join(mm["InstanceId"] for mm in machines))
    m = machines[0]
    spot = m.get("InstanceLifecycle") == "spot"
    print(f"machine:  {m['InstanceId']} {m.get('InstanceType', '?')} "
          f"{'spot' if spot else 'on demand'} [{m.get('State', {}).get('Name', '?')}] in "
          f"{(m.get('Placement') or {}).get('AvailabilityZone', '?')}")
    print(f"uptime:   {human_seconds(running_seconds(m))} since LaunchTime")

    itype = m.get("InstanceType", "")
    zone = (m.get("Placement") or {}).get("AvailabilityZone", "")
    if spot:
        prices = spot_prices(profile, region, itype) or []
        # The machine's own zone decides its price, not the cheapest one somewhere else.
        price = next((p for p, z in prices if z == zone), None)
    else:
        price = on_demand_price(profile, region, itype)
    if price is None:
        print("price:    unknown (the price lookup failed)")
    else:
        hours = running_seconds(m) / 3600
        print(f"price:    ${price:.2f} per hour; about ${price * hours:.2f} so far")

    state = tunnel_state()
    if state == "open":  # only a machine of ours may be called busy or idle
        busy = server_busy()
        state_word = "busy" if busy else "idle" if busy is False else "unknown"
        print(f"tunnel:   open — {state_word}")
    elif state == "not ready":
        print("tunnel:   not ready yet — our tunnel runs, the machine has not answered")
    elif state == "other":
        print(f"tunnel:   another program uses port {LOCAL_PORT}; it is not our tunnel")
    else:
        print("tunnel:   closed")

    try:
        sched = aws("scheduler", "get-schedule", "--name", f"{STACK}-off",
                    profile=profile, region=region)
        print(f"off switch: {sched.get('ScheduleExpression', '?')}")
    except AwsError as e:
        print(f"off switch: unknown ({last_line(str(e))})")


def cmd_down(a):
    check_aws(". Nothing can be confirmed without it; a machine may still be running "
              "there and costing money")
    profile = resolve_profile(a)
    region = resolve_region(a, profile)

    problems = []      # everything that went wrong, for the warning below
    stack_lines = []   # what to say when only the stack failed and no machine runs
    seen_ids = []
    account = None     # who AWS says we are; nothing can be confirmed until it says

    # Before anything else: know whose machines we are looking at.
    try:
        account, _partition = whoami(profile, region)
    except AwsError as e:
        problems.append(f"AWS did not say who is signed in ({last_line(str(e))}); "
                        f"nothing here can be confirmed")

    place = None       # the saved place when it is not this one and may still be live
    machines = []
    machine_doubt = False  # set when AWS could not confirm the machines, or they remain
    stack_doubt = False    # a stack being created here may start a machine at any moment
    if account is not None:
        close_tunnel()
        place = elsewhere(profile, region, account)

        # A failed stack deletion must not skip the check and termination below.
        try:
            stack = find_stack(profile, region)
            if isinstance(stack, dict):
                seen_status = stack.get("StackStatus", "?")  # it can change while deleting
                try:
                    aws("cloudformation", "delete-stack",
                        "--stack-name", stack_key(stack["StackId"]),
                        profile=profile, region=region)
                    wait_stack_gone(profile, region, stack)
                except AwsError as e:
                    reason = last_line(str(e))
                    problems.append(f"could not delete the stack {STACK}: {reason}")
                    if seen_status == "CREATE_IN_PROGRESS":
                        # Not confirmed gone; go by the status seen at lookup, since the
                        # failure may have come after it finished creating.
                        stack_doubt = True
                    else:
                        stack_lines.append(f"The stack could not be deleted: {reason}. It "
                                           f"costs nothing; run `down` again.")
        except AwsError as e:  # AWS could not be asked about the stack at all
            reason = last_line(str(e))
            problems.append(f"could not check the stack {STACK} in {region}: {reason}")
            stack_doubt = True  # one being created here cannot be ruled out

        try:
            machines = live_machines(profile, region)
            deadline = time.time() + DOWN_WAIT
            while machines:
                seen_ids += [m["InstanceId"] for m in machines
                             if m["InstanceId"] not in seen_ids]
                # One --instance-ids with every id: of a repeated option only the last counts.
                aws("ec2", "terminate-instances", "--instance-ids",
                    *(m["InstanceId"] for m in machines), profile=profile, region=region)
                time.sleep(POLL)
                machines = live_machines(profile, region)
                if machines and time.time() > deadline:
                    problems.append("machines are still running after the wait ran out")
                    machine_doubt = True
                    break
        except AwsError as e:
            problems.append(f"could not confirm the machine is gone in {region}: "
                            f"{last_line(str(e))}")
            machine_doubt = True

    if account is None or machine_doubt or machines or stack_doubt:
        ids = ", ".join(seen_ids) if seen_ids else "(none known)"
        print("WARNING: could not confirm that the machine is gone. It may still cost money.")
        for problem in problems:
            print(f"  {problem}")
        print(f"region: {region}   instances: {ids}")
        print("Check the EC2 console; then run `down` again once you have looked.")
        if place is not None:
            # The saved place was never checked either; name it before returning.
            warn_elsewhere(place, profile, account)
        return 1

    here = f"in {region} (account {account}, profile {profile or 'default'})"
    if place is not None:
        # Cleaned up where we were told to, but the saved place was never checked.
        print(f"No machine is running {here}.")
        warn_elsewhere(place, profile, account)
        return 1

    # AWS confirmed no machine is left here; only now may maybe_live go false, and only
    # for a state file that named this very region (an old one gets the flag too).
    state = load_state()
    if state.get("region"):
        state["maybe_live"] = False
        save_state(state)

    if problems:
        # AWS confirmed no machine is running; only removing the stack failed, and a
        # leftover stack costs nothing.
        print(f"No machine is running {here}.")
        for line in stack_lines:
            print(line)
        return 1
    # Only here has AWS returned an empty list of machines.
    print(f"Removed. No machine is running {here}.")
    return 0


def cmd_up(a):
    if not 5 <= a.idle <= 240:
        die("--idle must be between 5 and 240 minutes")
    # nan and inf parse as floats but would disable or overflow the limit.
    if a.max_hours is not None and (not math.isfinite(a.max_hours)
                                    or not 0 < a.max_hours <= MAX_HOURS):
        die(f"--max-hours must be above 0 and at most {MAX_HOURS:g} hours")
    if a.flow_logs and not re.fullmatch(r"arn:aws[a-z-]*:s3:::[a-z0-9.-]{3,63}(/.*)?", a.flow_logs):
        die("--flow-logs needs a bucket ARN, such as arn:aws:s3:::my-logs")
    check_tools()
    profile = resolve_profile(a)
    region = resolve_region(a, profile)
    account, partition = caller_account(profile, region)
    no_machine_yet(profile, region, account)
    # Our own old tunnel can outlive a machine that deleted itself and hold the port.
    close_tunnel()
    port_free()  # gives a just-closed tunnel up to 3 seconds to release the port
    check_quota(profile, region, a.spot)

    zones = offerings_zones(profile, region, a.type)
    price, high, order, dropped, by_zone, scored = prices_and_order(
        profile, region, a.type, a.spot, zones)

    print(f"machine:  {a.type} in {region}, {'spot' if a.spot else 'on demand'}")
    if price is None:
        print("price:    unknown — the price lookup failed; it could cost more or less")
    elif high is not None and high != price:  # the zones that will be tried differ in price
        tail = ("the zone most likely to have a machine is tried first" if scored
                else "the cheapest is tried first")
        print(f"price:    ${price:.2f} to ${high:.2f} per hour, depending on the zone; "
              f"{tail}")
    else:
        print(f"price:    ${price:.2f} per hour; about ${price * 24:.2f} per 24 hours")
    if dropped:
        print("left out (more than 1.5 times the cheapest): "
              + ", ".join(f"{zone} at ${p:.2f} per hour" for p, zone in dropped))
    print(f"idle:     deletes itself after {a.idle} minutes without requests")
    if a.max_hours is None:
        print("limit:    none: a busy machine keeps running")
    else:
        print(f"limit:    stops after at most {a.max_hours:g} hours even when busy")
    if a.flow_logs:
        print(f"flow logs: connections are recorded in {a.flow_logs}")
    print("note:     your code and prompts are sent to this machine through the tunnel")

    if not a.yes:
        print("Nothing was created. Run again with --yes to start it.")
        return 0
    return up_confirmed(a, profile, region, account, partition, order, dropped, by_zone)


def check_aws(hint=""):
    """Whether the `aws` CLI itself is there to ask anything; every command needs it."""
    # On Windows, starting "aws" finds only aws.exe, never an aws.cmd or aws.bat.
    if not shutil.which("aws.exe" if WINDOWS else "aws"):
        die("the aws command is not on PATH; install the AWS CLI v2 first" + hint)


def check_tools():
    check_aws()  # `up` needs more than the other commands, checked below.
    if not shutil.which("session-manager-plugin"):
        die(f"the session-manager-plugin is not on PATH and `up` needs it for the tunnel. "
            f"Install it from {PLUGIN_URL}")


def whoami(profile, region):
    """(account, partition) this profile signs in to; raises AwsError when AWS says no.

    The partition is the second field of the caller's ARN (`aws`, `aws-us-gov`, ...)."""
    out = aws("sts", "get-caller-identity", profile=profile, region=region)
    parts = (out.get("Arn") or "").split(":")
    return out.get("Account", ""), (parts[1] if len(parts) > 1 else "aws")


def caller_account(profile, region):
    """Step 2: who are we? On failure, say how to sign in."""
    try:
        return whoami(profile, region)
    except AwsError as e:
        die(f"AWS did not accept you ({last_line(str(e))}). Sign in and run again, for "
            f"example with `aws sso login`.")


def no_machine_yet(profile, region, account):
    """Step 3: nothing live here, and nothing that could be live where the state file points.

    The saved place is checked with the profile it was made with; first that profile must
    still sign in to the saved account, or a machine there cannot be ruled out."""
    machines = live_machines(profile, region)
    if machines:
        ids = ", ".join(m["InstanceId"] for m in machines)
        die(f"a GPU machine is already live in {region}"
            f" (profile {profile or 'default'}): {ids}. Use `status` and `down` first.")

    stack = find_stack(profile, region)  # one being created may start a machine any minute
    if isinstance(stack, dict) and stack.get("StackStatus") == "CREATE_IN_PROGRESS":
        die(f"the stack {STACK} (CREATE_IN_PROGRESS) is being created right now in "
            f"{region}; another `up` may be running, or a machine may be about to start. "
            f"Wait for it to finish, or run {down_command(region, profile)} first.")

    place = elsewhere(profile, region, account)
    if not place:
        return
    s_region, s_profile, s_account = place["region"], place["profile"], place["account"]
    cmd = down_command(s_region, s_profile)  # backticked, and says to unset $AWS_PROFILE
    if s_account:  # an old state file has no account to sign in to by name
        ways_out = (f"Sign in to account {s_account} and run {cmd}, or, once you have "
                    f"checked that account's EC2 console, delete the state file "
                    f"{STATE_FILE}.")
    else:
        ways_out = (f"Run {cmd} there, or, once you have checked that region's EC2 "
                    f"console, delete the state file {STATE_FILE}.")
    try:  # any failure here must still leave the ways out below in the message
        s_now, _sp = whoami(s_profile, s_region)
        others = live_machines(s_profile, s_region)
        saved_stack = find_stack(s_profile, s_region)
    except AwsError as e:
        die(f"the state file points at {s_region}"
            + (f" (account {s_account})" if s_account else "")
            + f", which cannot be checked ({last_line(str(e))}); a machine there "
              f"cannot be ruled out, so nothing is created here either. {ways_out}")
    if s_account and s_now != s_account:
        die(f"the state file points at {s_region} (account {s_account}), but the saved "
            f"profile now signs in to account {s_now}; a machine there cannot be ruled "
            f"out, so nothing is created here either. {ways_out}")
    where = (f"{s_region}, account {s_account}" if s_account
             else f"{s_region}, profile {s_profile or 'default'}")
    if others:
        ids = ", ".join(m["InstanceId"] for m in others)
        die(f"a GPU machine is already live where the state file points ({where}): {ids}")
    if isinstance(saved_stack, dict) and saved_stack.get("StackStatus") \
            == "CREATE_IN_PROGRESS":
        die(f"the stack {STACK} (CREATE_IN_PROGRESS) is being created right now where "
            f"the state file points ({where}); a machine may be about to start there. "
            f"Wait for it to finish, or run {cmd} first.")


def port_free():
    """Step 4: nothing on this laptop may already listen on the tunnel's port.

    A tunnel we just closed needs a moment to die, so keep checking for up to 3 seconds."""
    deadline = time.time() + 3
    while True:
        if WINDOWS:
            if not windows_listening(LOCAL_PORT):
                return
        else:
            try:
                socket.create_connection(("127.0.0.1", LOCAL_PORT), timeout=2).close()
            except ConnectionRefusedError:
                return  # nobody is listening
            except OSError:
                pass  # such as a timeout: a listener that is stuck still holds the port
        if time.time() >= deadline:
            die(f"something is already listening on 127.0.0.1:{LOCAL_PORT}; stop it, "
                f"or the tunnel cannot open")
        time.sleep(0.2)


def money_warning(region, profile):
    """Said when `up` stopped but a machine may still be running and paying."""
    cmd = f"down --region {region}" + (f" --profile {profile}" if profile else "")
    print(f"WARNING: a machine may be running and costing money in {region} "
          f"(profile {profile or 'default'}). `{cmd}` removes it.", file=sys.stderr)


def check_quota(profile, region, spot):
    """Step 5: at least 8 vCPUs of G/VT quota; a failed lookup only warns."""
    code, name = QUOTAS[spot]
    try:
        out = aws("service-quotas", "get-service-quota", "--service-code", "ec2",
                  "--quota-code", code, profile=profile, region=region)
        value = float(out["Quota"]["Value"])
    except (AwsError, ValueError, KeyError, TypeError) as e:
        print(f"warning: could not check the GPU quota ({last_line(str(e))}); going on")
        return
    if value < 8:
        die(f'this account\'s "{name}" quota is {value:g}; this machine needs 8 or more. '
            f"Ask AWS to raise it (Service Quotas console) to at least 8.")


def offerings_zones(profile, region, itype):
    """Step 6: the zones that offer this type, sorted by name; none means another region."""
    out = aws("ec2", "describe-instance-type-offerings", "--location-type",
              "availability-zone", "--filters", f"Name=instance-type,Values={itype}",
              profile=profile, region=region)
    zones = sorted(o.get("Location", "") for o in out.get("InstanceTypeOfferings") or [])
    zones = [z for z in zones if z]
    if not zones:
        die(f"region {region} does not offer {itype}; try another --region")
    return zones


def by_score(profile, region, itype, zones):
    """The same zones ordered by AWS's spot placement score (1 to 10), highest first.

    Returns (ordered_zones, used). The sort is stable: equal scores keep the order they
    came in and a zone without a score goes last; no zone is dropped or added. This is
    only a hint — when either read-only call fails or its answer isn't as expected, the
    old order comes back with `used` False, so `up` never fails because of this."""
    try:
        scores_out = aws("ec2", "get-spot-placement-scores", "--target-capacity", "1",
                         "--instance-types", itype, "--single-availability-zone",
                         "--region-names", region, profile=profile, region=region)
        azones_out = aws("ec2", "describe-availability-zones",
                         profile=profile, region=region)
        names = {e["ZoneId"]: e["ZoneName"] for e in azones_out["AvailabilityZones"]}
        scores = {}  # zone name -> score; the scores answer uses zone ids, not names
        for e in scores_out["SpotPlacementScores"]:
            scores[names[e["AvailabilityZoneId"]]] = float(e["Score"])
    except (AwsError, ValueError, KeyError, TypeError):
        return zones, False

    def rank(zone):  # stable: equal scores keep the order they came in
        score = scores.get(zone)
        return (score is None, -(score if score is not None else 0))

    ordered = sorted(zones, key=rank)
    used = any(scores.get(zone) is not None for zone in zones)
    return ordered, used


def prices_and_order(profile, region, itype, spot, zones):
    """Step 7: the hourly price of each zone that will be tried, in the order to try them.

    Returns (price, high, order, dropped, by_zone, scored). Spot zones costing more than
    1.5 times the cheapest are left out before anything is created; exactly 1.5 times
    stays in, and the kept zones are then ordered by spot placement score (`scored` says
    whether that hint could be fetched); equal scores keep cheapest first. `price` and
    `high` are the lowest and highest prices among the zones that will be tried, whatever
    their order; `dropped` lists (price, zone) pairs left out, and `by_zone` maps a kept
    zone to its price when known. On demand everything is as before: one price (or None),
    every zone in score order (unchanged when the hint could not be fetched), nothing
    dropped."""
    if not spot:
        order, scored = by_score(profile, region, itype, zones)
        return on_demand_price(profile, region, itype), None, order, [], {}, scored
    prices = spot_prices(profile, region, itype)
    if not prices:
        # Cheapest first is all we lose; price stays unknown.
        return None, None, zones, [], {}, False
    limit = prices[0][0] * 1.5 + 1e-9  # a hair of slack for binary floating point
    kept = [(p, z) for p, z in prices if p <= limit]
    dropped = [pair for pair in prices if pair not in kept]  # zones are unique here
    order, scored = by_score(profile, region, itype, [z for _, z in kept])
    return (kept[0][0], kept[-1][0], order, dropped, {z: p for p, z in kept}, scored)


def up_confirmed(a, profile, region, account, partition, order, dropped, by_zone):
    """Steps 9 to 14, reached only with --yes. Ctrl-C or a timeout says what may be running."""
    # 9: A leftover stack from an earlier run would block the name; remove it first.
    stack = find_stack(profile, region)
    if isinstance(stack, dict):
        status = stack.get("StackStatus", "?")
        if status == "CREATE_IN_PROGRESS":
            die(f"the stack {STACK} is being created right now (CREATE_IN_PROGRESS); another "
                f"`up` may be running. Wait for it to finish, or run `down` once it settles.")
        print(f"The leftover stack {STACK} ({status}) is being "
              f"deleted so the new machine can use its name.")
        aws("cloudformation", "delete-stack", "--stack-name", stack_key(stack["StackId"]),
            profile=profile, region=region)
        wait_stack_gone(profile, region, stack)

    # 10: Remember where we are before creating anything, so a machine is never left
    # without a record of where to look for it. maybe_live stays true until `down`
    # confirms in this very place that nothing is left.
    state = load_state()
    state.update({"profile": profile, "region": region, "account": account,
                  "maybe_live": True, "tunnel_pid": None})
    save_state(state)

    # 11: The boundary policy from aws-permissions.yaml, when the account has one.
    boundary = f"arn:{partition}:iam::{account}:policy/{STACK}-boundary"
    try:
        aws("iam", "get-policy", "--policy-arn", boundary, profile=profile, region=region)
    except AwsError as e:
        if "NoSuchEntity" not in str(e):
            print(f"warning: could not check for the {STACK}-boundary policy "
                  f"({last_line(str(e))}); starting without it")
        boundary = None

    # Closing the terminal or being killed while a machine may be starting should still
    # leave the warning, so SIGHUP and SIGTERM are treated like Ctrl-C here, and on
    # Windows, which has no SIGHUP, Ctrl-Break. A signal already ignored — `nohup` does
    # that to SIGHUP — is left alone.
    def on_signal(signum, frame):
        raise KeyboardInterrupt()
    saved_hands = {}
    for s in [getattr(signal, n) for n in ("SIGHUP", "SIGBREAK", "SIGTERM")
              if hasattr(signal, n)]:
        if signal.getsignal(s) is not signal.SIG_IGN:
            saved_hands[s] = signal.signal(s, on_signal)
    try:
        create_machine(a, profile, region, order, boundary, dropped, by_zone)
        seconds = wait_until_ready(profile, region)
    except KeyboardInterrupt:
        print("Interrupted while the machine was being created or started.", file=sys.stderr)
        money_warning(region, profile)
        return 1
    except TimeoutError as e:
        print(f"Timed out: {e}", file=sys.stderr)
        money_warning(region, profile)
        return 1
    except StartError as e:
        # The whole message may be several lines (console output), so it is not trimmed.
        print(f"error: {e}", file=sys.stderr)
        if e.warn:
            money_warning(region, profile)
        return 1
    except AwsError as e:
        # From the first create-stack call until ready: AWS may have made a machine.
        print(f"error: {last_line(str(e))}", file=sys.stderr)
        money_warning(region, profile)
        return 1
    finally:
        for s, hand in saved_hands.items():
            signal.signal(s, hand)

    # 14: Ready. Say how to point Qwen at it, without ever editing the settings yourself.
    print(f"The machine is ready in {human_seconds(seconds)}.")
    print(f"use it with  --model {MODEL}")
    if settings_need_entry():
        print_settings_entry()
    return 0


def create_machine(a, profile, region, order, boundary, dropped, by_zone):
    """Step 12: one stack per zone until CREATE_COMPLETE; capacity errors try the next zone.

    `dropped` and `by_zone` come from prices_and_order: they only matter for spot, where
    dearer zones were left out and each kept zone has a known price."""
    last = ""
    for i, zone in enumerate(order):
        # Every value is a string, computed freshly for this attempt.
        now = datetime.now(timezone.utc)
        hard_stop = int((now + timedelta(hours=a.max_hours)).timestamp()) \
            if a.max_hours else 0
        off_at = (min(now + timedelta(hours=1),
                      now + timedelta(hours=a.max_hours)) if a.max_hours
                  else now + timedelta(hours=1))
        params = {"InstanceType": a.type, "AvailabilityZone": zone,
                  "Spot": "true" if a.spot else "false",
                  "ContextTokens": str(CONTEXT), "IdleMinutes": str(a.idle),
                  "HardStop": str(hard_stop),
                  "OffAt": off_at.strftime("%Y-%m-%dT%H:%M:%S")}
        if boundary:
            params["Boundary"] = boundary
        if a.flow_logs:
            params["FlowLogBucket"] = a.flow_logs
        # The real CLI wants a JSON list of ParameterKey/ParameterValue objects.
        param_list = [{"ParameterKey": k, "ParameterValue": v} for k, v in params.items()]
        line = f"Creating the stack {STACK} in {zone}"
        zone_price = (by_zone or {}).get(zone)  # spot only; on demand has one price anyway
        if zone_price is not None:
            line += f" at ${zone_price:.2f} per hour"
        print(line + " ...")
        out = aws("cloudformation", "create-stack", "--stack-name", STACK,
                  "--template-body", f"file://{TEMPLATE.as_posix()}",
                  "--capabilities", "CAPABILITY_IAM", "--on-failure", "DELETE",
                  "--parameters", json.dumps(param_list), profile=profile, region=region)
        stack_id = out.get("StackId")
        if not stack_id:
            # Nothing says what AWS made, so a machine cannot be ruled out.
            raise StartError(f"AWS returned no StackId for the new stack: {out}")

        status = wait_stack(profile, region, stack_id)
        if status == "CREATE_COMPLETE":
            return
        last = failure_reason(profile, region, stack_id)
        low = last.lower()
        capacity = any(w in low for w in ("insufficientinstancecapacity", "unsupported",
                                          "do not have sufficient", "no spot capacity"))
        if capacity and status == "DELETE_COMPLETE":
            # AWS's own message runs to hundreds of characters; `last` keeps its reason
            # for the final error below, so only the short line is printed here.
            tail = "; trying another zone" if i + 1 < len(order) else ""
            print(f"{zone} has no free {a.type}{tail}")
            continue
        quota = any(w in low for w in ("max spot instance count exceeded", "vcpu limit",
                                       "vcpulimitexceeded"))
        if quota and status == "DELETE_COMPLETE":
            # The vCPU quota covers the whole region, so no other zone is tried.
            _, name = QUOTAS[a.spot]
            raise StartError(
                f'your "{name}" quota has no room for another machine. AWS goes on '
                f"counting a removed machine for 10 minutes or more, so if you just "
                f"removed one, wait and try again. Otherwise something else in the "
                f'account is using the quota. AWS said: {last}', warn=False)
        message = f"the stack {STACK} failed with {status}: {last}"
        if status != "DELETE_COMPLETE":
            message += ". The stack was left behind; run `down` to remove it."
        # A DELETE_COMPLETE stack took any machine with it; other final states may not have.
        raise StartError(message, warn=(status != "DELETE_COMPLETE"))
    # Every zone ended in DELETE_COMPLETE, so AWS removed everything it made.
    message = f"no zone could start {a.type} in {region}; the last failure was: {last}"
    if dropped:  # spot prices change through the day; dearer zones were left out on purpose
        message += " Try again later, or without --spot."
    raise StartError(message, warn=False)


def wait_stack(profile, region, stack_id):
    """Poll describe-stacks by StackId until CREATE_COMPLETE or a final failure."""
    while True:
        out = aws("cloudformation", "describe-stacks", "--stack-name", stack_id,
                  profile=profile, region=region)
        stacks = out.get("Stacks") or []
        status = (stacks[0] if stacks else {}).get("StackStatus", "?")
        if status == "CREATE_COMPLETE" or status in FINAL_FAILURES:
            return status
        time.sleep(POLL)


def failure_reason(profile, region, stack_id):
    """The earliest CREATE_FAILED reason from the stack's events, by StackId."""
    try:
        out = aws("cloudformation", "describe-stack-events", "--stack-name", stack_id,
                  profile=profile, region=region)
    except AwsError as e:
        return f"(the stack events could not be read: {last_line(str(e))})"
    failed = [e for e in out.get("StackEvents") or []
              if e.get("ResourceStatus") == "CREATE_FAILED" and e.get("ResourceStatusReason")]
    if not failed:
        return "(no CREATE_FAILED event was found)"
    earliest = min(failed, key=lambda e: e.get("Timestamp", ""))
    return earliest["ResourceStatusReason"]


def open_tunnel(profile, region, instance_id):
    """A detached `aws ssm start-session` port forward; its pid is saved for later."""
    cmd = ["aws", "ssm", "start-session", "--target", instance_id,
           "--document-name", "AWS-StartPortForwardingSession",
           "--parameters", f"portNumber={REMOTE_PORT},localPortNumber={LOCAL_PORT}",
           "--region", region]
    if profile:
        cmd += ["--profile", profile]
    TUNNEL_LOG.parent.mkdir(parents=True, exist_ok=True)
    log = open(TUNNEL_LOG, "ab")  # kept across sessions, so a restart is still visible
    proc = start_detached(cmd, stdout=log, stderr=subprocess.STDOUT,
                          env={**os.environ, "AWS_PAGER": "", "PYTHONUTF8": "1"})
    state = load_state()
    state["tunnel_pid"] = proc.pid
    save_state(state)
    return proc


def start_detached(cmd, **kw):
    """Start the tunnel so that it outlives this program and the terminal it ran in."""
    if not WINDOWS:
        return subprocess.Popen(cmd, start_new_session=True, **kw)
    # A hidden console of its own, out of our console's Ctrl-C, and out of the job that
    # a calling tool may kill when this program ends, where the job allows that.
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    try:
        return subprocess.Popen(cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB,
                                **kw)
    except OSError:
        return subprocess.Popen(cmd, creationflags=flags, **kw)


def wait_until_ready(profile, region, minutes=READY_MINUTES):
    """Step 13: open the tunnel and poll until up to `minutes`; restart a dead tunnel.

    Ready means tunnel_state() is "open". Raises TimeoutError when the machine never
    answers, StartError at once when another program holds the port (checked before any
    reopening, so nothing is opened onto it), and StartError with the last console lines
    when three empty lists of machines in a row say it is gone (one empty answer proves
    nothing; EC2 can lag).
    """
    start = time.time()
    deadline = start + minutes * 60
    proc, last_id = None, None
    empty_streak = 0
    while True:
        machines = live_machines(profile, region)
        if not machines:
            empty_streak += 1
            # POLL apart by construction; one empty answer could still be EC2 lag.
            if empty_streak >= 3:
                tail = ""
                if last_id:
                    with contextlib.suppress(AwsError):
                        tail = console_output(profile, region, last_id)
                lines = [x for x in tail.splitlines() if x.strip()]
                raise StartError("the machine disappeared while starting. Its last 30 "
                                 "console lines:\n" + ("\n".join(lines[-30:]) or
                                                        "(no console output could be read)"))
        else:
            empty_streak = 0
            instance_id = last_id = machines[0]["InstanceId"]

            state = tunnel_state()
            if state == "open":
                return time.time() - start
            if proc is None or proc.poll() is not None:
                # Check for "other" before reopening, so nothing is opened onto a port
                # someone else holds. This run's first session gets the benefit of the
                # doubt: step 4 found the port free, and if it was taken in between a
                # real session cannot bind and dies — which lands here next round.
                if proc is not None and state == "other":
                    raise StartError(f"something that is not our tunnel answers on port "
                                     f"{LOCAL_PORT}; stop it and run `up` again")
                # It fails until the machine is online; that is expected, so just try again.
                proc = open_tunnel(profile, region, instance_id)
            elif state == "other":
                # Our session lives, but the server on the port lists another model.
                raise StartError(f"something that is not our tunnel answers on port "
                                 f"{LOCAL_PORT}; stop it and run `up` again")

        if time.time() > deadline:
            raise TimeoutError(f"the machine did not answer /health within {minutes} "
                               f"minutes")
        time.sleep(POLL)


def console_output(profile, region, instance_id):
    """What the machine printed while booting; empty when there is none yet."""
    out = aws("ec2", "get-console-output", "--instance-id", instance_id, "--latest",
              profile=profile, region=region)
    return out.get("Output") or ""


def settings_need_entry():
    """Whether no model in the user's Qwen settings already points at our tunnel port."""
    f = Path(os.environ.get("QWEN_HOME", Path.home() / ".qwen")) / "settings.json"
    try:
        s = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    for group in (s.get("modelProviders") or {}).values():
        for m in group if isinstance(group, list) else []:
            try:
                if urlparse((m or {}).get("baseUrl", "")).port == LOCAL_PORT:
                    return False
            except ValueError:
                continue
    return True


def print_settings_entry():
    """Show the entry to add by hand; this program never edits the settings file."""
    entry = {"id": MODEL, "name": f"{MODEL} (AWS)", "envKey": "QWEN_CLOUD_API_KEY",
             "baseUrl": f"http://127.0.0.1:{LOCAL_PORT}/v1",
             "generationConfig": {"contextWindowSize": CONTEXT, "timeout": 600000,
                                  "streamIdleTimeoutMs": 600000,
                                  "extra_body": {"max_tokens": 100000}}}
    f = Path(os.environ.get("QWEN_HOME", Path.home() / ".qwen")) / "settings.json"
    print(f"To use it from Qwen Code, merge this into {f} "
          f"(this program never edits that file):")
    # Without the auth type, Qwen Code refuses to start in a fresh setup.
    print(json.dumps({"modelProviders": {"openai": [entry]},
                      "env": {"QWEN_CLOUD_API_KEY": "unused"},
                      "security": {"auth": {"selectedType": "openai"}}}, indent=2))


def cmd_connect(a):
    check_aws()
    profile = resolve_profile(a)
    region = resolve_region(a, profile)
    account, _partition = caller_account(profile, region)
    machines = live_machines(profile, region)
    if not machines:
        place = elsewhere(profile, region, account)
        if place:
            # die() ends the command at once, so anything unsaid here would never show.
            warn_elsewhere(place, profile, account)
        die("no machine is running; start one with `up --yes`")
    state = tunnel_state()
    if state == "open":
        print(f"The tunnel is already open — the machine answers at "
              f"http://127.0.0.1:{LOCAL_PORT}")
        return 0
    if state == "other":  # never open a second listener onto someone else's port
        die(f"something that is not our tunnel listens on port {LOCAL_PORT}; stop it, "
            f"then run `connect` again")
    instance_id = machines[0]["InstanceId"]
    close_tunnel()
    proc = open_tunnel(profile, region, instance_id)
    deadline = time.time() + 2 * 60
    while time.time() < deadline:
        if tunnel_state() == "open":
            print(f"The tunnel is open — the machine answers at "
                  f"http://127.0.0.1:{LOCAL_PORT}")
            return 0
        if proc.poll() is not None:
            proc = open_tunnel(profile, region, instance_id)
        time.sleep(POLL)
    die("the machine did not answer within 2 minutes; it may still be starting — try "
        "`connect` again or check `status`")


def cmd_logs(a):
    check_aws()
    profile = resolve_profile(a)
    region = resolve_region(a, profile)
    account, _partition = caller_account(profile, region)
    machines = live_machines(profile, region)
    if not machines:
        place = elsewhere(profile, region, account)
        if place:
            # Printed first: the error below ends the command before anything else could.
            warn_elsewhere(place, profile, account)
        die("no machine is running; there is no console log to show")
    text = console_output(profile, region, machines[0]["InstanceId"])
    if not text.strip():
        print("No console output yet; the machine may still be starting.")
        return 0
    print(text)
    return 0


def main():
    if WINDOWS:  # piped output is in the ANSI code page there
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    both = argparse.ArgumentParser(add_help=False)
    both.add_argument("--profile", help="AWS profile (default: $AWS_PROFILE, else the state "
                                        "file, else none)")
    both.add_argument("--region", help="AWS region (default: the state file, else "
                                       "`aws configure get region`)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", parents=[both]).set_defaults(func=cmd_status)
    sub.add_parser("down", parents=[both], help="remove the machine and confirm it is gone"
                    ).set_defaults(func=cmd_down)
    u = sub.add_parser("up", parents=[both],
                       help="show what a machine would cost, then start one with --yes")
    u.add_argument("--spot", action="store_true", help="rent a spot machine (cheaper, but "
                                                        "AWS can take it back)")
    u.add_argument("--type", choices=TYPES, default="g5.2xlarge", help="machine size")
    u.add_argument("--idle", type=int, default=20, metavar="MIN",
                   help="delete itself after this many idle minutes (5-240; default: 20)")
    u.add_argument("--max-hours", type=float, default=None, metavar="H",
                   help="stop even when busy after this many hours (at most 720; default: no limit)")
    u.add_argument("--flow-logs", metavar="ARN", default=os.environ.get("QWEN_CLOUD_FLOW_LOGS"),
                   help="record network connections in this S3 bucket of yours, given as an ARN "
                        "(default: $QWEN_CLOUD_FLOW_LOGS, else none)")
    u.add_argument("--yes", action="store_true", help="actually create the machine")
    u.set_defaults(func=cmd_up)
    sub.add_parser("connect", parents=[both],
                   help="(re)open the tunnel to a running machine").set_defaults(
        func=cmd_connect)
    sub.add_parser("logs", parents=[both],
                   help="the live machine's startup console output").set_defaults(
        func=cmd_logs)

    a = ap.parse_args()
    try:
        return a.func(a)
    except AwsError as e:
        print(f"error: {last_line(str(e))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
