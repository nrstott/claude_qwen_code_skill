"""End-to-end tests for qwen-subagent/scripts/qwen_cloud.py.

Each test puts a fake `aws` executable (and later a fake session-manager-plugin) first on
PATH, points QWEN_SUBAGENT_HOME and HOME at temporary directories and sets
QWEN_CLOUD_PORT to a free port, so the real AWS is never called and port 18434 is never
touched. The script itself is always run as a subprocess, the way a user runs it. The
fake keeps a small state (stacks, instances) in a JSON file that tests seed directly,
records every call it receives, and reads FAKE_* environment variables to decide when to
fail. A small HTTP server stands in for the tunnel's /health and /metrics endpoints.
"""

import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "qwen-subagent" / "scripts" / "qwen_cloud.py"

# The fake aws CLI. It records every call as one JSON line, keeps its state in a file the
# tests can seed, and fails calls whose text matches FAKE_AWS_FAIL (or "all"). Regions
# listed in FAKE_AWS_REGION_FAIL are unreachable. Everything it answers with is real
# CloudFormation/EC2-shaped JSON; anything it does not know about exits 1, so a wrong
# service name in qwen_cloud.py shows up as a failure instead of silence.
FAKE_AWS = r'''#!@PYTHON@
import json
import os
import sys
import time
from pathlib import Path

STATE = Path(os.environ["FAKE_STATE"])
LOG = Path(os.environ.get("FAKE_AWS_LOG", "/dev/null"))
DEFAULT_ACCOUNT = "123456789012"


def account_for(profile):
    """The AWS account a profile signs in to. Instances and stacks belong to accounts,
    not profiles: FAKE_ACCOUNTS maps profile names ("" is the default) to ids, else
    FAKE_ACCOUNT applies to every profile, else one fixed account."""
    try:
        accounts = json.loads(os.environ.get("FAKE_ACCOUNTS", "") or "{}")
    except ValueError:
        sys.stderr.write("fake aws: FAKE_ACCOUNTS is not valid JSON\n")
        sys.exit(1)
    acct = accounts.get("" if profile is None else str(profile))
    return str(acct) if acct else (os.environ.get("FAKE_ACCOUNT") or DEFAULT_ACCOUNT)


def load():
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {"instances": [], "stacks": {}}


def save(state):
    STATE.write_text(json.dumps(state))


argv = sys.argv[1:]
with LOG.open("a") as f:
    f.write(json.dumps(argv) + "\n")  # every call, including the ones that fail below

joined = " ".join(argv)
for pattern in [p for p in os.environ.get("FAKE_AWS_FAIL", "").split(",") if p.strip()]:
    if pattern == "all" or pattern in joined:
        sys.stderr.write(f"fake aws: call failed\n{pattern} is not allowed to work today\n")
        sys.exit(1)


# The real CLI silently keeps only the last of a repeated option, which is never wanted.
repeated = sorted({a for a in argv if a.startswith("--") and argv.count(a) > 1})
if repeated:
    sys.stderr.write(f"fake aws: repeated option {', '.join(repeated)}\n")
    sys.exit(1)


def opts(name):
    """Every value after an option, up to the next option."""
    if name not in argv:
        return []
    rest = argv[argv.index(name) + 1:]
    end = next((i for i, a in enumerate(rest) if a.startswith("--")), len(rest))
    return rest[:end]


region = (opts("--region") or [""])[0]
profile = (opts("--profile") or [None])[0]  # None means the CLI's default profile
if region and region == os.environ.get("FAKE_AWS_REGION_FAIL", ""):
    sys.stderr.write("fake aws: unable to reach the endpoint for that region\n")
    sys.exit(1)

state = load()
svc = argv[0] if argv else ""


def fail(msg):
    save(state)
    sys.stderr.write(f"fake aws: {msg}\n")
    sys.exit(1)


def az_id(zone):
    """A stable made-up ZoneId for a zone name; FAKE_AWS_ZONE_IDS (name -> id) can
    override any one of them, so the two calls that need ids always agree."""
    try:
        ids = json.loads(os.environ.get("FAKE_AWS_ZONE_IDS", "") or "{}")
    except ValueError:
        fail("FAKE_AWS_ZONE_IDS is not valid JSON")
    if zone in ids:
        return str(ids[zone])
    return f"use1-az{ord(zone[-1]) - 96}"  # us-east-1a -> use1-az1, and so on


def stack_name(arg):
    # A stack is named by its plain name or by its ARN; both mean the same stack.
    if arg.startswith("arn:"):
        parts = arg.split("/")
        return parts[-2] if len(parts) >= 3 else arg
    return arg


def get_stack(state, name):
    """A stack by name or ARN, but only when this account and region own it. Stacks
    seeded without an Account or Region belong to the default pair."""
    st = state["stacks"].get(stack_name(name))
    if st is not None and (st.get("Account", DEFAULT_ACCOUNT) != account_for(profile)
                           or st.get("Region", "us-east-1") != region):
        return None  # another account's or region's stack does not exist here
    return st


def apply_filters(instances):
    """EC2-style filtering: an instance must match every filter, or it is left out.

    Only the two filters qwen_cloud.py may use are supported; any other name exits 1,
    so a wrong filter in the program shows up as a failure instead of silence."""
    for filt in opts("--filters"):
        key, sep, values = filt.partition(",Values=")
        if not sep or not key.startswith("Name="):
            fail(f"bad --filters entry: {filt}")
        name = key[len("Name="):]
        wanted = [v for v in values.split(",") if v]

        def matches(i, name=name, wanted=wanted):
            if name == "instance-state-name":
                return (i.get("State") or {}).get("Name") in wanted
            if name.startswith("tag:"):  # an unknown tag simply matches nothing
                tkey = name[len("tag:"):]
                return any(t.get("Key") == tkey and t.get("Value") in wanted
                           for t in i.get("Tags", []))
            fail(f"unknown filter {name}")

        instances = [i for i in instances if matches(i)]
    return instances


if svc == "configure":
    configured = os.environ.get("FAKE_AWS_CONFIG_REGION", "")
    if not configured:
        fail("no region is configured")
    print(configured)
elif svc == "ec2":
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "describe-instances":
        deny = os.environ.get("FAKE_AWS_DENY_INSTANCES_IN", "")
        if deny and region == deny:  # sts answers, but the machine list does not
            fail(f"ec2 describe-instances is not allowed in {deny} today")
        state["describes"] = state.get("describes", 0) + 1
        save(state)
        vanish_after = int(os.environ.get("FAKE_AWS_VANISH_AFTER", "0") or 0)
        empty_first = int(os.environ.get("FAKE_AWS_EMPTY_ANSWERS", "0") or 0)
        if vanish_after and state["describes"] >= vanish_after:
            print(json.dumps({"Reservations": []}))  # the machine is gone from here on
        elif empty_first and state["describes"] <= empty_first:
            # EC2 lag: empty answers that are not a vanished machine.
            print(json.dumps({"Reservations": []}))
        else:
            acct = account_for(profile)
            found = [i for i in state["instances"]
                     if i.get("Account") == acct and i.get("Region") == region]
            shown = [{k: v for k, v in i.items() if k not in ("Region", "Account")}
                     for i in apply_filters(found)]
            print(json.dumps({"Reservations": [{"Instances": shown}]}))
    elif sub == "terminate-instances":
        ids = opts("--instance-ids")
        if any("," in i for i in ids):  # the real CLI sees one wrong id
            fail("--instance-ids needs each id as its own argument")
        acct = account_for(profile)
        for iid in ids:  # AWS only terminates machines this account and region owns
            own = next((x for x in state["instances"] if x["InstanceId"] == iid), None)
            if own is None or own.get("Account") != acct or own.get("Region") != region:
                fail(f"InvalidInstanceID.NotFound: The instance ID '{iid}' does not exist")
        if not os.environ.get("FAKE_AWS_NO_TERMINATE", ""):
            state["instances"] = [i for i in state["instances"] if i["InstanceId"] not in ids]
            save(state)
        print(json.dumps({"TerminatingInstances": [{"InstanceId": i, "CurrentState": {"Name": "shutting-down"}} for i in ids]}))
    elif sub == "describe-spot-price-history":
        print(json.dumps({"SpotPriceHistory": json.loads(
            os.environ.get("FAKE_AWS_SPOT_HISTORY", "[]"))}))
    elif sub == "describe-instance-type-offerings":
        zones = [z for z in os.environ.get("FAKE_AWS_ZONES", "us-east-1b,us-east-1a").split(",") if z]
        print(json.dumps({"InstanceTypeOfferings": [{"Location": z} for z in zones]}))
    elif sub == "get-spot-placement-scores":
        # Real field names; the fake answers from FAKE_AWS_SCORES, a JSON object of
        # zone name -> score. With nothing set AWS scores no zone and `up` keeps its
        # order. FAKE_AWS_SCORES_SHAPE prints an answer of the wrong shape instead.
        if ((opts("--target-capacity") or [""])[0] != "1"
                or "--single-availability-zone" not in argv
                or len(opts("--instance-types")) != 1):
            fail("get-spot-placement-scores needs --target-capacity 1, one instance "
                 "type and --single-availability-zone")
        if (opts("--region-names") or [None])[0] != region:
            fail(f"get-spot-placement-scores was asked about {opts('--region-names')}, "
                 f"not {region}")
        shape = os.environ.get("FAKE_AWS_SCORES_SHAPE", "")
        if shape:
            print(shape)
        else:
            try:
                wanted = json.loads(os.environ.get("FAKE_AWS_SCORES", "") or "{}")
            except ValueError:
                fail("FAKE_AWS_SCORES is not valid JSON")
            print(json.dumps({"SpotPlacementScores": [
                {"Region": region, "AvailabilityZoneId": az_id(z), "Score": s}
                for z, s in wanted.items()]}))
    elif sub == "describe-availability-zones":
        # The scores use zone ids, not names; FAKE_AWS_AZONES_SHAPE prints an answer of
        # the wrong shape instead.
        shape = os.environ.get("FAKE_AWS_AZONES_SHAPE", "")
        if shape:
            print(shape)
        else:
            print(json.dumps({"AvailabilityZones": [
                {"ZoneName": f"{region}{letter}", "ZoneId": az_id(f"{region}{letter}"),
                 "RegionName": region, "ZoneType": "availability-zone"}
                for letter in ("a", "b", "c", "d", "e")]}))
    elif sub == "get-console-output":
        print(json.dumps({"InstanceId": (opts("--instance-id") or [""])[0],
                          "Timestamp": "2026-12-15T03:05:00Z",
                          "Output": os.environ.get("FAKE_AWS_CONSOLE", "")}))
    else:
        fail(f"unsupported ec2 call {sub}")
elif svc == "cloudformation":
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "describe-stacks":
        name = stack_name((opts("--stack-name") or [""])[0])
        st = get_stack(state, name)
        if st is None:
            fail(f"Stack with id {name} does not exist")
        if st.get("status") == "DELETE_IN_PROGRESS":
            st["polls"] = st.get("polls", 0) + 1
            save(state)
            if os.environ.get("FAKE_AWS_DELETE_FAILED", "") and st["polls"] >= 1:
                st.update(status="DELETE_FAILED", reason=os.environ.get(
                    "FAKE_AWS_DELETE_REASON",
                    "Delete failed: a resource is still in use (fake)"))
                save(state)
            elif st["polls"] >= int(os.environ.get("FAKE_AWS_DELETE_POLLS", "1")):
                del state["stacks"][name]  # AWS forgets a deleted stack entirely
                save(state)
                fail(f"Stack with id {name} does not exist")
        entry = {"StackId": st["id"], "StackName": name, "StackStatus": st["status"]}
        if st.get("reason"):
            entry["StackStatusReason"] = st["reason"]
        print(json.dumps({"Stacks": [entry]}))
    elif sub == "delete-stack":
        name = stack_name((opts("--stack-name") or [""])[0])
        st = get_stack(state, name)
        if st is None:
            fail(f"Stack with id {name} does not exist")
        st.update(status="DELETE_IN_PROGRESS", polls=0)
        save(state)
        print("{}")
    elif sub == "create-stack":
        name = (opts("--stack-name") or [""])[0]
        # The real CLI only accepts a list of ParameterKey/ParameterValue pairs with
        # string values; anything else is rejected, just like the review asked for.
        raw_params = json.loads((opts("--parameters") or ["[]"])[0])
        if not isinstance(raw_params, list) or any(
                not isinstance(p, dict)
                or set(p) != {"ParameterKey", "ParameterValue"}
                or not all(isinstance(v, str) for v in p.values())
                for p in raw_params):
            fail("--parameters must be a JSON list of ParameterKey/ParameterValue pairs")
        params = {p["ParameterKey"]: p["ParameterValue"] for p in raw_params}
        zone = params.get("AvailabilityZone", "")
        state["creations"] = state.get("creations", 0) + 1
        sid = (f"arn:aws:cloudformation:{region}:{account_for(profile)}:"
               f"stack/{name}/c{state['creations']}")
        forced = os.environ.get("FAKE_AWS_STACK_STATUS", "")
        if zone and zone == os.environ.get("FAKE_AWS_ZONE_FAIL", ""):
            status = "DELETE_COMPLETE"
            reason = os.environ.get(
                "FAKE_AWS_ZONE_REASON", "InsufficientInstanceCapacity: no capacity (fake)")
        elif forced:
            status = forced
            reason = os.environ.get("FAKE_AWS_STACK_STATUS_REASON", f"{forced} (fake)")
        else:
            status, reason = "CREATE_COMPLETE", ""
        state["stacks"][name] = {"id": sid, "status": status, "params": params,
                                 "Account": account_for(profile), "Region": region}
        if reason:  # Two CREATE_FAILED events; the earliest one is the real reason.
            state.setdefault("events", {})[sid] = [
                {"Timestamp": "2026-12-15T00:00:01Z", "StackId": sid,
                 "ResourceStatus": "CREATE_FAILED", "ResourceStatusReason": reason},
                {"Timestamp": "2026-12-15T00:00:09Z", "StackId": sid,
                 "ResourceStatus": "CREATE_FAILED",
                 "ResourceStatusReason": "a later duplicate failure (fake)"}]
        if status == "CREATE_COMPLETE":  # the machine arrives with its stack
            state["launches"] = state.get("launches", 0) + 1
            instance = {"InstanceId": f"i-fake{state['launches']}",
                        "InstanceType": params.get("InstanceType", "?"),
                        "Region": region, "Account": account_for(profile),
                        "Tags": [{"Key": "aws:cloudformation:stack-name", "Value": name}],
                        "State": {"Name": "running"},
                        "LaunchTime": "2026-12-15T03:00:00+00:00",
                        "Placement": {"AvailabilityZone": zone}}
            if params.get("Spot") == "true":
                instance["InstanceLifecycle"] = "spot"
            state["instances"].append(instance)
        save(state)
        if os.environ.get("FAKE_AWS_NO_STACK_ID", ""):
            print("{}")  # AWS accepted the call but named nothing; a machine cannot be ruled out
        else:
            print(json.dumps({"StackId": sid}))
    elif sub == "describe-stack-events":
        # qwen_cloud passes the full StackId here, so no name lookup.
        sid = (opts("--stack-name") or [""])[0]
        print(json.dumps({"StackEvents": state.get("events", {}).get(sid, [])}))
    else:
        fail(f"unsupported cloudformation call {sub}")
elif svc == "scheduler":
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "get-schedule":
        print(json.dumps({"Name": (opts("--name") or [""])[0],
                          "ScheduleExpression": os.environ.get(
                              "FAKE_AWS_OFF_SWITCH", "at(2026-12-15T13:00:00Z)")}))
    else:
        fail(f"unsupported scheduler call {sub}")
elif svc == "pricing":
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "get-products":
        fields = {f.split("Field=")[1].split(",")[0] for f in opts("--filters")}
        if not {"instanceType", "regionCode", "operatingSystem", "tenancy",
                "preInstalledSw", "capacitystatus"} <= fields:
            fail(f"these filters also match other machines: {sorted(fields)}")
        products_env = os.environ.get("FAKE_AWS_PRODUCTS", "")
        if products_env:  # ready-made products as JSON text, for the odd shapes
            products = json.loads(products_env)
        else:
            products = [{"terms": {"OnDemand": {"offer-1": {"priceDimensions": {
                "dim-1": {"pricePerUnit": {"USD": os.environ.get(
                    "FAKE_AWS_PRICE", "1.2100000")}}}}}}}]
        print(json.dumps({"PriceList": [json.dumps(p) for p in products]}))
    else:
        fail(f"unsupported pricing call {sub}")
elif svc == "sts":
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "get-caller-identity":
        account = account_for(profile)
        partition = os.environ.get("FAKE_PARTITION", "aws")
        print(json.dumps({"Account": account,
                          "Arn": f"arn:{partition}:sts::{account}:user/test",
                          "UserId": "AIDAFAKE"}))
    else:
        fail(f"unsupported sts call {sub}")
elif svc == "service-quotas":
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "get-service-quota":
        print(json.dumps({"Quota": {"Value": float(os.environ.get("FAKE_AWS_QUOTA", "16"))}}))
    else:
        fail(f"unsupported service-quotas call {sub}")
elif svc == "iam":
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "get-policy":
        mode = os.environ.get("FAKE_AWS_BOUNDARY", "missing")
        if mode == "exists":
            print(json.dumps({"Policy": {
                "Arn": (opts("--policy-arn") or [""])[0],
                "PolicyName": "qwen-gpu-boundary"}}))
        elif mode == "denied":
            fail("AccessDenied: not authorized to perform iam:GetPolicy on this account")
        else:
            fail("NoSuchEntity: Policy qwen-gpu-boundary cannot be found in this account")
    else:
        fail(f"unsupported iam call {sub}")
elif svc == "ssm":
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "start-session":
        pidfile = os.environ.get("FAKE_AWS_TUNNEL_PIDS", "")
        if pidfile:  # so the tests can kill the session when they are done with it
            with open(pidfile, "a") as f:
                # On Windows this runs under an .exe launcher, whose pid is the one the
                # script started and saved.
                f.write(f"{os.getppid() if os.name == 'nt' else os.getpid()}\n")
        if os.environ.get("FAKE_AWS_TUNNEL_DIES", ""):
            sys.stderr.write("fake aws: the session ended right away\n")
            sys.exit(1)
        time.sleep(3600)  # a real session stays open until it is closed or the machine dies
    else:
        fail(f"unsupported ssm call {sub}")
else:
    fail(f"unsupported service {svc}")
'''


WINDOWS = os.name == "nt"
DETACHED = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS
            else {"start_new_session": True})


def _load_qwen_task():
    import importlib.util
    path = SCRIPT.parent / "qwen_task.py"
    spec = importlib.util.spec_from_file_location("qwen_task_for_tests", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


QWEN_TASK = _load_qwen_task()


def kill_group(pid):
    """Kill a process started detached, and what it started."""
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGKILL)


def write_windows_exe(path, script):
    """An .exe that runs `script` with this Python: pip's launcher, a #! line and a zip
    holding __main__.py, the way pip makes console commands."""
    import io
    import zipfile
    from pip._vendor import distlib
    launcher = Path(distlib.__file__).parent / "t64.exe"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("__main__.py", script)
    path.write_bytes(launcher.read_bytes() + f'#!"{sys.executable}"\n'.encode()
                     + archive.getvalue())


class HealthHandler(BaseHTTPRequestHandler):
    """Stands in for the tunnel: answers /health, /v1/models and /metrics on a free port.

    cfg["fail_first"] makes the first that many /health requests answer 503, so a test
    can watch a program wait for the machine to come up. cfg["models_raw"] replaces the
    model list with arbitrary text (garbage, or another program's models).
    """

    def log_message(self, *args):
        pass

    def do_GET(self):
        cfg = self.server.cfg
        if self.path == "/health":
            cfg["hits"] = cfg.get("hits", 0) + 1
            code = (cfg.get("health", 200) if cfg["hits"] > cfg.get("fail_first", 0)
                    else 503)
            body = b"ok" if code == 200 else b""
        elif self.path == "/metrics":
            code, body = 200, cfg.get("metrics", "").encode()
        elif self.path == "/v1/models":
            # What the real server answers: started with --alias qwen4-35b-a3b-aws.
            if "models_raw" in cfg:
                code, body = 200, cfg["models_raw"].encode()
            else:
                code, body = 200, json.dumps(
                    {"object": "list",
                     "data": [{"id": cfg.get("model_id", "qwen4-35b-a3b-aws"),
                               "object": "model"}]}).encode()
        else:
            code, body = 404, b""
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="qwc-test-"))
        self.home = self.tmp / "cache"      # QWEN_SUBAGENT_HOME
        self.bin = self.tmp / "bin"         # the fake aws goes here, first on PATH
        # Never the real 18434: a user's open tunnel there would fail these tests.
        self.port = free_port()
        for d in (self.home, self.bin):
            d.mkdir(parents=True)
        if WINDOWS:
            # The real AWS CLI is aws.exe, which qwen_cloud.py starts directly, so the
            # fake is an .exe too: pip's script launcher with the fake appended.
            write_windows_exe(self.bin / "aws.exe", FAKE_AWS.replace("@PYTHON@", ""))
            (self.bin / "session-manager-plugin.cmd").write_text("@exit /b 0\r\n")
        else:
            (self.bin / "aws").write_text(FAKE_AWS.replace("@PYTHON@", sys.executable))
            (self.bin / "aws").chmod(0o755)
            plugin = self.bin / "session-manager-plugin"
            plugin.write_text("#!/bin/sh\nexit 0\n")
            plugin.chmod(0o755)
        self.state_path = self.tmp / "fake-state.json"
        self.log_path = self.tmp / "aws-calls.log"
        self.server = None                  # the fake tunnel, started on demand
        self.strays = []                    # processes started by tests, killed below

    def tearDown(self):
        for proc in self.strays:
            kill_group(proc.pid)
        pidfile = self.tmp / "tunnel-pids"  # fake ssm sessions that are still sleeping
        if pidfile.exists():
            for line in pidfile.read_text().splitlines():
                kill_group(int(line))
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **over):
        # Not the caller's AWS sign-in or Qwen settings: these tests never touch them.
        e = {**{k: v for k, v in os.environ.items()
                if not (k.startswith("QWEN_") or k.startswith("AWS_"))},
             "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
             "HOME": str(self.tmp / "no-such-real-home"),
             "QWEN_SUBAGENT_HOME": str(self.home),
             "FAKE_STATE": str(self.state_path),
             "FAKE_AWS_LOG": str(self.log_path),
             "FAKE_AWS_TUNNEL_PIDS": str(self.tmp / "tunnel-pids"),
             "QWEN_CLOUD_POLL": "0.05",
             "QWEN_CLOUD_PORT": str(self.port),
             "PYTHONDONTWRITEBYTECODE": "1"}
        e.update({k: str(v) for k, v in over.items()})
        return e

    def run_cloud(self, *args, timeout=60, **over):
        p = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                           env=self.env(**over), capture_output=True, text=True, encoding="utf-8",
                           timeout=timeout)
        self.assertNotIn("Traceback", p.stderr, f"a traceback leaked:\n{p.stderr}")
        return p

    # The fake's state and its record of calls.

    def fake_state(self):
        if not self.state_path.exists():
            return {"instances": [], "stacks": {}}
        return json.loads(self.state_path.read_text())

    def save_fake_state(self, state):
        self.state_path.write_text(json.dumps(state))

    def calls(self):
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def call_texts(self):
        return [" ".join(c) for c in self.calls()]

    def seed_instance(self, iid="i-0abc123", itype="g5.2xlarge", region="us-east-1",
                      spot=False, minutes_ago=60, account="123456789012", stack="qwen-gpu",
                      state="running"):
        current = self.fake_state()
        instance = {"InstanceId": iid, "InstanceType": itype, "Region": region,
                    "Account": account,
                    "Tags": [{"Key": "aws:cloudformation:stack-name", "Value": stack}],
                    "State": {"Name": state},
                    "LaunchTime": (datetime.now(timezone.utc)
                                   - timedelta(minutes=minutes_ago)).isoformat(),
                    "Placement": {"AvailabilityZone": "us-east-1a"}}
        if spot:
            instance["InstanceLifecycle"] = "spot"
        current["instances"].append(instance)
        self.save_fake_state(current)

    def seed_stack(self, name="qwen-gpu", status="CREATE_COMPLETE", region="us-east-1",
                   account="123456789012"):
        state = self.fake_state()
        state["stacks"][name] = {
            "id": f"arn:aws:cloudformation:{region}:{account}:stack/{name}/9fca0",
            "status": status, "Region": region, "Account": account}
        self.save_fake_state(state)

    def start_server(self, **cfg):
        server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
        server.cfg = cfg
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.server = server
        return server

    def save_own_tunnel(self, port):
        """A running fake `aws ssm start-session`, saved as the tunnel's pid.

        This is how a test gets a saved pid that tunnel_is_ours() accepts without
        running a whole `up`: the session only has to look like ours on its command
        line. tearDown kills it."""
        proc = subprocess.Popen(
            [str(self.bin / "aws"), "ssm", "start-session", "--target", "i-saved-tunnel",
             "--document-name", "AWS-StartPortForwardingSession",
             "--parameters", f"portNumber=8080,localPortNumber={port}"],
            env=self.env(), **DETACHED)
        self.strays.append(proc)
        (self.home / "cloud.json").write_text(json.dumps({"tunnel_pid": proc.pid}))
        return proc

    def wait_for(self, fn, timeout=30, what="condition"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = fn()
            if value:
                return value
            time.sleep(0.05)
        self.fail(f"timed out after {timeout}s waiting for {what}")

    @staticmethod
    def alive(pid):
        if WINDOWS:  # there signal 0 is Ctrl-C, not a probe
            return QWEN_TASK.windows_alive(pid)
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError) as e:
            return isinstance(e, PermissionError)
        return True


class StatusAndDownTest(Base):

    def test_status_without_a_machine_says_so(self):
        p = self.run_cloud("status", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No machine is running in us-east-1 (account 123456789012, "
                      "profile default).", p.stdout)

    def test_status_mentions_a_leftover_stack_that_costs_nothing(self):
        self.seed_stack(status="ROLLBACK_COMPLETE")
        p = self.run_cloud("status", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No machine is running in us-east-1 (account 123456789012, "
                      "profile default).", p.stdout)
        self.assertIn("leftover stack qwen-gpu (ROLLBACK_COMPLETE)", p.stdout)
        self.assertIn("costs nothing", p.stdout)
        self.assertIn("next `up` or `down` removes it", p.stdout)

    def test_status_shows_the_live_machine_price_and_uptime(self):
        self.seed_instance(minutes_ago=90)
        p = self.run_cloud("status", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("i-0abc123 g5.2xlarge on demand [running]", p.stdout)
        self.assertIn("1 hour", p.stdout)  # uptime from LaunchTime, rounded to minutes
        self.assertIn("$1.21 per hour", p.stdout)
        so_far = float(p.stdout.split("about $")[1].split()[0])
        self.assertGreater(so_far, 1.0)    # 90 minutes at $1.21 is about $1.82
        self.assertIn("tunnel:   closed", p.stdout)
        self.assertIn("off switch: at(2026-12-15T13:00:00Z)", p.stdout)

    def test_status_of_a_spot_machine_shows_its_current_price(self):
        self.seed_instance(spot=True, itype="g6.2xlarge")  # seeded in us-east-1a
        history = json.dumps([  # newest per zone matters; the machine's own zone decides
            {"AvailabilityZone": "us-east-1a", "SpotPrice": "0.50",
             "Timestamp": "2026-12-15T01:00:00Z"},
            {"AvailabilityZone": "us-east-1a", "SpotPrice": "0.46",
             "Timestamp": "2026-12-15T02:00:00Z"},
            {"AvailabilityZone": "us-east-1b", "SpotPrice": "0.44",
             "Timestamp": "2026-12-15T01:30:00Z"}])
        p = self.run_cloud("status", "--region", "us-east-1", FAKE_AWS_SPOT_HISTORY=history)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("g6.2xlarge spot [running]", p.stdout)
        self.assertIn("$0.46 per hour", p.stdout)   # newest price in us-east-1a ...
        self.assertNotIn("$0.44", p.stdout)         # ... not the cheapest zone's price

    def test_status_says_unknown_when_the_price_lookup_fails(self):
        self.seed_instance()
        p = self.run_cloud("status", "--region", "us-east-1",
                           FAKE_AWS_FAIL="pricing get-products")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("price:    unknown", p.stdout)

        # The other price path, for a spot machine.
        self.save_fake_state({"instances": [], "stacks": {}})
        self.seed_instance(iid="i-spot1", spot=True)
        p = self.run_cloud("status", "--region", "us-east-1",
                           FAKE_AWS_FAIL="ec2 describe-spot-price-history")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("price:    unknown", p.stdout)

    def test_status_takes_the_lowest_price_and_skips_products_without_ondemand(self):
        # A Reserved-only product (no OnDemand terms at all) used to crash the lookup;
        # a zero price is not an offer; and the lowest price need not come last.
        self.seed_instance()
        products = json.dumps([
            {"terms": {"Reserved": {"oR": {"priceDimensions": {
                "dR": {"pricePerUnit": {"USD": "5.00"}}}}}}},
            {"terms": {"OnDemand": {"o1": {"priceDimensions": {
                "dA": {"pricePerUnit": {"USD": "0.90"}},   # lowest, and not the last one
                "dB": {"pricePerUnit": {"USD": "1.50"}}}}}}},
            {"terms": {"OnDemand": {"o0": {"priceDimensions": {
                "d0": {"pricePerUnit": {"USD": "0"}}}}}}}])
        p = self.run_cloud("status", "--region", "us-east-1", FAKE_AWS_PRODUCTS=products)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("$0.90 per hour", p.stdout)

        # Only unusable prices: the price stays unknown instead of guessing or crashing.
        p = self.run_cloud("status", "--region", "us-east-1",
                           FAKE_AWS_PRODUCTS=json.dumps([{"terms": {}}]))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("price:    unknown", p.stdout)

    def test_status_mentions_every_live_machine_id(self):
        self.seed_instance(iid="i-first1")
        self.seed_instance(iid="i-second2")
        p = self.run_cloud("status", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("i-first1", p.stdout)
        self.assertIn("i-second2", p.stdout)

    def test_status_points_at_the_place_up_last_used_when_it_differs(self):
        # An old state file without an account is compared by region and profile.
        (self.home / "cloud.json").write_text(
            json.dumps({"region": "us-west-2", "profile": None}))
        p = self.run_cloud("status", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)  # a warning never changes the exit code
        self.assertIn("No machine is running in us-east-1 (account 123456789012, "
                      "profile default).", p.stdout)
        self.assertIn("WARNING: `up` last started a machine in us-west-2 (profile "
                      "default); it was not checked here and may still cost money.",
                      p.stdout)
        self.assertIn("Run `down --region us-west-2` there.", p.stdout)

    def test_down_in_another_region_warns_about_the_saved_one_and_fails(self):
        # The saved place (eu-west-1, profile work) may still hold a machine; cleaning up
        # here is not enough to say "Removed".
        (self.home / "cloud.json").write_text(
            json.dumps({"region": "eu-west-1", "profile": "work"}))
        p = self.run_cloud("down", "--region", "us-east-1")
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("Removed", p.stdout)
        self.assertIn("No machine is running in us-east-1 (account 123456789012, "
                      "profile work).", p.stdout)
        self.assertIn("WARNING: `up` last started a machine in eu-west-1 (profile work)",
                      p.stdout)
        self.assertIn("Run `down --region eu-west-1 --profile work` there.", p.stdout)

    def test_status_reports_busy_and_idle_through_the_tunnel(self):
        server = self.start_server(health=200, metrics="llamacpp:requests_processing 1\n")
        self.seed_instance()
        # "open" needs proof the listener is ours; without a saved tunnel of ours the
        # stand-in server would only be "another program".
        self.save_own_tunnel(server.server_address[1])
        over = {"QWEN_CLOUD_PORT": server.server_address[1]}
        p = self.run_cloud("status", "--region", "us-east-1", **over)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("tunnel:   open — busy", p.stdout)

        server.cfg["metrics"] = "llamacpp:requests_processing 0\n"
        p = self.run_cloud("status", "--region", "us-east-1", **over)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("tunnel:   open — idle", p.stdout)

    def test_down_removes_stack_and_machine_and_says_removed(self):
        self.seed_stack()
        self.seed_instance()
        p = self.run_cloud("down", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed. No machine is running in us-east-1 (account 123456789012,"
                      " profile default).", p.stdout)
        texts = self.call_texts()
        self.assertTrue(any(t.startswith("cloudformation delete-stack") for t in texts))
        self.assertTrue(any(t.startswith("ec2 terminate-instances --instance-ids i-0abc123")
                            for t in texts))
        state = self.fake_state()
        self.assertEqual(state["instances"], [])
        self.assertEqual(state["stacks"], {})

    def test_down_with_nothing_there_still_confirms_and_removes(self):
        p = self.run_cloud("down", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed. No machine is running in us-east-1 (account 123456789012,"
                      " profile default).", p.stdout)
        texts = self.call_texts()
        self.assertFalse(any("create" in t or "delete-stack" in t or "terminate" in t
                             for t in texts), f"down did something to nothing: {texts}")

    def test_down_says_the_machine_is_gone_when_only_the_stack_could_not_be_deleted(self):
        self.seed_stack()
        self.seed_instance()
        p = self.run_cloud("down", "--region", "us-east-1",
                           FAKE_AWS_FAIL="cloudformation delete-stack")
        self.assertEqual(p.returncode, 1)
        # The machine is confirmed gone and a leftover stack costs nothing: no WARNING.
        self.assertIn("No machine is running in us-east-1 (account 123456789012,"
                      " profile default).", p.stdout)
        self.assertIn("The stack could not be deleted:", p.stdout)
        self.assertIn("is not allowed to work today", p.stdout)  # the AWS reason itself
        self.assertIn("It costs nothing; run `down` again.", p.stdout)
        self.assertNotIn("WARNING: could not confirm", p.stdout)
        self.assertNotIn("Removed", p.stdout)
        # The failed deletion did not skip the termination of the live machine.
        texts = self.call_texts()
        self.assertTrue(any(t.startswith("ec2 terminate-instances") for t in texts))
        self.assertEqual(self.fake_state()["instances"], [])

    def test_down_reports_a_failed_stack_deletion_with_the_aws_reason(self):
        self.seed_stack()
        self.seed_instance(iid="i-kept1")
        # Without the DELETE_FAILED fix this call would poll forever; 30s is generous.
        p = self.run_cloud("down", "--region", "us-east-1", FAKE_AWS_DELETE_FAILED="1",
                           timeout=30)
        self.assertEqual(p.returncode, 1)
        self.assertIn("a resource is still in use (fake)", p.stdout)  # StackStatusReason
        self.assertIn("No machine is running in us-east-1", p.stdout)
        self.assertNotIn("Removed", p.stdout)
        texts = self.call_texts()
        self.assertTrue(any(t.startswith("ec2 terminate-instances") for t in texts),
                        f"the live machine was not terminated: {texts}")
        self.assertEqual(self.fake_state()["instances"], [])

    def test_down_gives_up_on_a_stack_that_never_finishes_deleting(self):
        self.seed_stack()
        p = self.run_cloud("down", "--region", "us-east-1",
                           FAKE_AWS_DELETE_POLLS="1000000",  # stuck in DELETE_IN_PROGRESS
                           QWEN_CLOUD_GONE_WAIT="0.5", timeout=30)
        self.assertEqual(p.returncode, 1)
        self.assertIn("still deleting", p.stdout)
        self.assertNotIn("Removed", p.stdout)

    def test_down_terminates_two_machines_in_one_call(self):
        self.seed_instance(iid="i-two-a")
        self.seed_instance(iid="i-two-b")
        p = self.run_cloud("down", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed", p.stdout)
        terms = [c for c in self.calls()
                 if len(c) > 2 and c[:2] == ["ec2", "terminate-instances"]]
        self.assertEqual(len(terms), 1, terms)
        at = terms[0].index("--instance-ids")
        self.assertEqual(sorted(terms[0][at + 1:at + 3]), ["i-two-a", "i-two-b"])
        self.assertEqual(self.fake_state()["instances"], [])

    def test_down_fails_when_a_machine_is_still_live_at_the_end(self):
        self.seed_instance(iid="i-stuck1")
        p = self.run_cloud("down", "--region", "us-east-1", FAKE_AWS_NO_TERMINATE="1",
                           QWEN_CLOUD_DOWN_WAIT="0.2")
        self.assertEqual(p.returncode, 1)
        self.assertIn("WARNING: could not confirm that the machine is gone.", p.stdout)
        self.assertNotIn("Removed", p.stdout)
        self.assertIn("i-stuck1", p.stdout)   # the instance ids it knows about
        self.assertIn("us-east-1", p.stdout)  # and the region
        self.assertIn("EC2 console", p.stdout)

    def test_down_fails_when_aws_is_unreachable(self):
        p = self.run_cloud("down", "--region", "us-east-1", FAKE_AWS_FAIL="all")
        self.assertEqual(p.returncode, 1)
        self.assertIn("WARNING: could not confirm that the machine is gone.", p.stdout)
        self.assertNotIn("Removed", p.stdout)
        self.assertIn("us-east-1", p.stdout)

    def test_down_does_not_signal_a_pid_that_belongs_to_another_program(self):
        stray = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 start_new_session=True)
        self.strays.append(stray)
        (self.home / "cloud.json").write_text(json.dumps({"tunnel_pid": stray.pid}))
        p = self.run_cloud("down", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed", p.stdout)
        self.assertIsNone(stray.poll(), "down signalled a pid that is no longer its tunnel")

    def test_down_does_not_signal_a_session_of_the_users_own(self):
        # Another program's Session Manager port forward: ssm and start-session are in
        # its cmdline, but the localPortNumber is not ours. It must be left alone.
        other = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "ssm", "start-session",
             "--parameters", "portNumber=22,localPortNumber=9999"],
            start_new_session=True)
        self.strays.append(other)
        (self.home / "cloud.json").write_text(json.dumps({"tunnel_pid": other.pid}))
        p = self.run_cloud("down", "--region", "us-east-1")  # LOCAL_PORT stays the default
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed", p.stdout)
        self.assertIsNone(other.poll(),
                          "down signalled a Session Manager session that is not ours")

    def test_down_signals_its_own_saved_tunnel_and_clears_the_state(self):
        # A process whose cmdline looks like our tunnel: ssm, start-session and our port.
        port = free_port()  # never bound; the token only has to name `down`'s LOCAL_PORT
        tunnel = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "ssm", "start-session",
             "--parameters", f"portNumber=8080,localPortNumber={port}"],
            start_new_session=True)
        self.strays.append(tunnel)
        (self.home / "cloud.json").write_text(json.dumps({"tunnel_pid": tunnel.pid}))
        p = self.run_cloud("down", "--region", "us-east-1", QWEN_CLOUD_PORT=port)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.wait_for(lambda: tunnel.poll() is not None, what="the old tunnel to die")
        state = json.loads((self.home / "cloud.json").read_text())
        self.assertIsNone(state["tunnel_pid"])

    @unittest.skipIf(WINDOWS, "Windows has no POSIX file modes; the profile folder's "
                                "permissions keep the file private there")
    def test_the_state_file_is_written_private(self):
        port = free_port()  # the cmdline token must name `down`'s LOCAL_PORT (fix #16)
        tunnel = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "ssm", "start-session",
             "--parameters", f"portNumber=8080,localPortNumber={port}"],
            start_new_session=True)
        self.strays.append(tunnel)
        state_file = self.home / "cloud.json"
        state_file.write_text(json.dumps({"tunnel_pid": tunnel.pid}))
        os.chmod(state_file, 0o644)  # an old file with loose permissions

        p = self.run_cloud("down", "--region", "us-east-1", QWEN_CLOUD_PORT=port)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.wait_for(lambda: tunnel.poll() is not None, what="the old tunnel to die")
        # close_tunnel rewrote it atomically; the new file must be 0600.
        self.assertEqual(os.stat(state_file).st_mode & 0o777, 0o600)

    def test_an_uncaught_aws_error_prints_the_last_stderr_line_only(self):
        p = self.run_cloud("status", "--region", "us-east-1",
                           FAKE_AWS_FAIL="ec2 describe-instances")
        self.assertEqual(p.returncode, 1)
        self.assertIn("error: ec2 describe-instances is not allowed to work today", p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_region_falls_back_to_the_state_file_then_aws_configure(self):
        (self.home / "cloud.json").write_text(json.dumps({"region": "eu-west-1"}))
        p = self.run_cloud("status")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No machine is running in eu-west-1", p.stdout)

        (self.home / "cloud.json").unlink()
        p = self.run_cloud("status", FAKE_AWS_CONFIG_REGION="ap-south-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No machine is running in ap-south-1", p.stdout)

        p = self.run_cloud("status")  # nothing set anywhere: a refusal to guess
        self.assertEqual(p.returncode, 1)
        self.assertIn("--region", p.stderr)

    def test_an_instance_of_another_stack_is_ignored_by_status(self):
        # The machine belongs to some other stack in the same account and region; it is
        # not ours, so `status` must not report it as one of ours.
        self.seed_instance(iid="i-otherstack", stack="somebody-elses-stack")
        p = self.run_cloud("status", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No machine is running in us-east-1 (account 123456789012, "
                      "profile default).", p.stdout)
        self.assertNotIn("i-otherstack", p.stdout)

    def test_down_never_terminates_an_instance_of_another_stack(self):
        self.seed_instance(iid="i-otherstack2", stack="somebody-elses-stack")
        p = self.run_cloud("down", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed", p.stdout)
        texts = self.call_texts()
        self.assertFalse(any(t.startswith("ec2 terminate-instances") for t in texts),
                         f"down terminated another stack's machine: {texts}")
        self.assertEqual([i["InstanceId"] for i in self.fake_state()["instances"]],
                         ["i-otherstack2"], "the other stack's machine disappeared")

    def test_a_terminated_instance_does_not_count(self):
        # AWS keeps terminated instances around briefly; they cost nothing and are gone.
        self.seed_instance(iid="i-dead1", state="terminated")
        p = self.run_cloud("status", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("No machine is running in us-east-1 (account 123456789012, "
                      "profile default).", p.stdout)

    def test_stopping_and_stopped_instances_count_so_down_says_nothing_removed(self):
        # Both states still exist and can come back or keep billing; `down` must not
        # claim the machine is gone while either remains.
        self.seed_instance(iid="i-stopping1", state="stopping")
        self.seed_instance(iid="i-stopped1", state="stopped")
        p = self.run_cloud("status", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("i-stopping1", p.stdout)
        self.assertIn("i-stopped1", p.stdout)

        # Termination does not take effect here, so both remain until the wait runs out.
        p = self.run_cloud("down", "--region", "us-east-1", FAKE_AWS_NO_TERMINATE="1",
                           QWEN_CLOUD_DOWN_WAIT="0.2")
        self.assertEqual(p.returncode, 1)
        self.assertIn("WARNING: could not confirm that the machine is gone.", p.stdout)
        self.assertNotIn("Removed", p.stdout)

    def test_down_when_the_default_profile_now_signs_in_to_another_account(self):
        # `up` ran when the default profile reached account 123456789012; that same
        # profile now reaches another one, so the saved machine is somewhere else.
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-east-1", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        p = self.run_cloud("down", "--region", "us-east-1",
                           FAKE_ACCOUNTS=json.dumps({"": "987654321098"}))
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("Removed", p.stdout)
        self.assertIn("No machine is running in us-east-1 (account 987654321098, "
                      "profile default).", p.stdout)
        self.assertIn("WARNING: `up` last started a machine in us-east-1 (account "
                      "123456789012)", p.stdout)
        # The saved profile is the one in use, so the command alone would look in vain.
        self.assertIn("sign in to account 123456789012 first", p.stdout)

    def test_down_when_aws_profile_points_at_another_account(self):
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-east-1", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        p = self.run_cloud("down", "--region", "us-east-1", AWS_PROFILE="work",
                           FAKE_ACCOUNTS=json.dumps({"work": "987654321098"}))
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("Removed", p.stdout)
        self.assertIn("WARNING: `up` last started a machine in us-east-1 (account "
                      "123456789012)", p.stdout)
        # The saved profile is the default one, so $AWS_PROFILE would send the bare
        # command to another account; the advice says to unset it.
        self.assertIn("Run `down --region us-east-1` with AWS_PROFILE unset there.",
                      p.stdout)

    def test_down_in_another_region_of_the_same_account_has_no_sign_in_advice(self):
        # Same account, different region: nothing is wrong with the sign-in, so the
        # warning must not talk about accounts at all.
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-east-1", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        p = self.run_cloud("down", "--region", "us-west-2")
        self.assertEqual(p.returncode, 1)
        self.assertIn("`down --region us-east-1`", p.stdout)
        self.assertNotIn("different account", p.stdout)
        self.assertNotIn("sign in to account", p.stdout)

    def test_down_warns_about_the_saved_place_even_when_here_cannot_be_confirmed(self):
        # The WARNING block must not hide that the saved place was never checked, and
        # nothing there may be called confirmed-dead while this one could not be.
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-east-1", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        self.seed_instance(iid="i-stuck2", region="us-west-2")
        p = self.run_cloud("down", "--region", "us-west-2", FAKE_AWS_NO_TERMINATE="1",
                           QWEN_CLOUD_DOWN_WAIT="0.2")
        self.assertEqual(p.returncode, 1)
        self.assertIn("WARNING: could not confirm that the machine is gone.", p.stdout)
        self.assertNotIn("Removed", p.stdout)
        self.assertIn("`up` last started a machine in us-east-1 (account 123456789012)",
                      p.stdout)
        state = json.loads((self.home / "cloud.json").read_text())
        self.assertIs(state["maybe_live"], True)

    def test_status_on_a_stack_being_created_says_a_machine_may_start(self):
        # No machine is visible yet, but the stack may start one at any moment; it must
        # not be called costless.
        self.seed_stack(status="CREATE_IN_PROGRESS")
        p = self.run_cloud("status", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("The stack qwen-gpu is being created right now; a machine may be "
                      "about to start and cost money. `down` stops it.", p.stdout)
        self.assertNotIn("costs nothing", p.stdout)

    def test_down_on_a_stack_being_created_that_could_not_be_deleted_uses_the_block(self):
        # Its deletion could not be confirmed, so a machine may still start: the WARNING
        # block, never "costs nothing", and maybe_live stays true.
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-east-1", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        self.seed_stack(status="CREATE_IN_PROGRESS")
        p = self.run_cloud("down", "--region", "us-east-1",
                           FAKE_AWS_FAIL="cloudformation delete-stack")
        self.assertEqual(p.returncode, 1)
        self.assertIn("WARNING: could not confirm that the machine is gone.", p.stdout)
        self.assertNotIn("costs nothing", p.stdout)
        self.assertNotIn("Removed", p.stdout)
        state = json.loads((self.home / "cloud.json").read_text())
        self.assertIs(state["maybe_live"], True)

    def test_down_when_the_stack_cannot_be_looked_up_uses_the_block(self):
        # One being created here cannot be ruled out, so this ends unconfirmed too.
        p = self.run_cloud("down", "--region", "us-east-1",
                           FAKE_AWS_FAIL="cloudformation describe-stacks")
        self.assertEqual(p.returncode, 1)
        self.assertIn("WARNING: could not confirm that the machine is gone.", p.stdout)
        self.assertNotIn("costs nothing", p.stdout)
        self.assertNotIn("Removed", p.stdout)

    def test_down_on_a_finished_stack_that_could_not_be_deleted_keeps_the_old_message(self):
        # ROLLBACK_COMPLETE will never start a machine, so the old costs-nothing words
        # stay.
        self.seed_stack(status="ROLLBACK_COMPLETE")
        p = self.run_cloud("down", "--region", "us-east-1",
                           FAKE_AWS_FAIL="cloudformation delete-stack")
        self.assertEqual(p.returncode, 1)
        self.assertIn("The stack could not be deleted:", p.stdout)
        self.assertIn("It costs nothing; run `down` again.", p.stdout)
        self.assertNotIn("WARNING: could not confirm", p.stdout)

    def test_down_from_another_profile_of_the_same_account_is_the_same_place(self):
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-east-1", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        p = self.run_cloud("down", "--region", "us-east-1", "--profile", "work",
                           FAKE_ACCOUNTS=json.dumps({"work": "123456789012"}))
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed. No machine is running in us-east-1 (account 123456789012,"
                      " profile work).", p.stdout)

    def test_maybe_live_goes_false_after_a_confirmed_down_and_stays(self):
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-east-1", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        p = self.run_cloud("down", "--region", "us-east-1")  # the saved place itself
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed.", p.stdout)
        state = json.loads((self.home / "cloud.json").read_text())
        self.assertIs(state["maybe_live"], False)

        # Now a `down` anywhere else is quiet again: nothing may be live in the old place.
        p = self.run_cloud("down", "--region", "us-west-2")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed.", p.stdout)
        self.assertNotIn("WARNING:", p.stdout)

    def test_an_old_state_file_without_account_is_compared_by_region_and_profile(self):
        (self.home / "cloud.json").write_text(json.dumps({"region": "us-east-1"}))
        p = self.run_cloud("down", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Removed.", p.stdout)
        # Confirmed in the saved region: even an old file gets maybe_live false.
        state = json.loads((self.home / "cloud.json").read_text())
        self.assertIs(state["maybe_live"], False)

    def test_down_with_a_failing_sts_ends_in_the_warning_block(self):
        # Without knowing whose account this is, nothing can be confirmed at all.
        p = self.run_cloud("down", "--region", "us-east-1",
                           FAKE_AWS_FAIL="sts get-caller-identity")
        self.assertEqual(p.returncode, 1)
        self.assertIn("WARNING: could not confirm that the machine is gone.", p.stdout)
        self.assertNotIn("Removed", p.stdout)
        self.assertIn("did not say who is signed in", p.stdout)


class UpDryRunTest(Base):
    """`up` without --yes must show everything it would do and create nothing."""

    def assert_nothing_created(self, state_before="__absent__"):
        texts = self.call_texts()
        for forbidden in ("create-stack", "delete-stack", "terminate-instances",
                          "start-session"):
            self.assertFalse(any(forbidden in t for t in texts),
                             f"{forbidden} ran during a dry run: {texts}")
        if state_before == "__absent__":
            self.assertFalse((self.home / "cloud.json").exists(), "a dry run wrote state")
        else:  # a test planted a state file; up must leave it exactly as it was
            self.assertEqual(json.loads((self.home / "cloud.json").read_text()),
                             state_before, "up changed the state file during a dry run")

    def test_up_without_yes_shows_the_price_and_creates_nothing(self):
        p = self.run_cloud("up", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        for fragment in ("g5.2xlarge in us-east-1, on demand", "$1.21 per hour",
                         "$29.04 per 24 hours", "after 20 minutes without requests",
                         "none: a busy machine keeps running",
                         "code and prompts are sent to this machine"):
            self.assertIn(fragment, p.stdout)
        self.assertTrue(
            p.stdout.strip().endswith("Nothing was created. Run again with --yes to start it."),
            p.stdout)
        self.assert_nothing_created()

    def test_max_hours_takes_a_sane_number_and_rejects_everything_else(self):
        p = self.run_cloud("up", "--region", "us-east-1", "--max-hours", "720")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("stops after at most 720 hours even when busy", p.stdout)
        # nan and inf parse as floats but would disable or overflow the limit.
        for bad in ("nan", "inf", "1e9", "721", "0", "-1"):
            with self.subTest(bad=bad):
                p = self.run_cloud("up", "--region", "us-east-1", "--max-hours", bad)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("--max-hours must be above 0", p.stderr)
        self.assert_nothing_created()

    def test_up_dry_run_with_spot_shows_the_range_when_zones_differ(self):
        history = json.dumps([
            {"AvailabilityZone": "us-east-1a", "SpotPrice": "0.50",
             "Timestamp": "2026-12-15T01:00:00Z"},
            {"AvailabilityZone": "us-east-1a", "SpotPrice": "0.46",
             "Timestamp": "2026-12-15T02:00:00Z"},
            {"AvailabilityZone": "us-east-1b", "SpotPrice": "0.44",
             "Timestamp": "2026-12-15T01:30:00Z"}])
        p = self.run_cloud("up", "--region", "us-east-1", "--spot",
                           FAKE_AWS_SPOT_HISTORY=history)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("g5.2xlarge in us-east-1, spot", p.stdout)
        # Newest per zone; both zones are within 1.5 times the cheapest, so the range
        # covers exactly the zones that will be tried.
        self.assertIn("$0.44 to $0.46 per hour, depending on the zone; "
                      "the cheapest is tried first", p.stdout)
        # The history call must bound itself to now, or AWS sends months of prices.
        spots = [c for c in self.calls() if len(c) > 2
                 and c[:2] == ["ec2", "describe-spot-price-history"]]
        self.assertEqual(len(spots), 1, self.call_texts())
        argv = spots[0]
        self.assertIn("--start-time", argv)
        started = datetime.strptime(argv[argv.index("--start-time") + 1],
                                    "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertAlmostEqual((datetime.now(timezone.utc) - started).total_seconds(),
                               0, delta=120)
        self.assert_nothing_created()

    def test_up_dry_run_with_spot_shows_one_price_when_the_zones_agree(self):
        history = json.dumps([{"AvailabilityZone": "us-east-1a", "SpotPrice": "0.50",
                               "Timestamp": "2026-12-15T02:00:00Z"}])
        p = self.run_cloud("up", "--region", "us-east-1", "--spot",
                           FAKE_AWS_SPOT_HISTORY=history)
        self.assertEqual(p.returncode, 0, p.stderr)
        # One price among the zones that will be tried: exactly the line as before.
        self.assertIn("$0.50 per hour; about $12.00 per 24 hours", p.stdout)
        self.assertNotIn("left out", p.stdout)

    def test_up_dry_run_with_spot_keeps_a_zone_at_exactly_one_and_a_half_times(self):
        history = json.dumps([
            {"AvailabilityZone": "us-east-1b", "SpotPrice": "0.40",
             "Timestamp": "2026-12-15T02:00:00Z"},
            {"AvailabilityZone": "us-east-1a", "SpotPrice": "0.60",  # exactly 1.5x $0.40
             "Timestamp": "2026-12-15T02:00:00Z"}])
        p = self.run_cloud("up", "--region", "us-east-1", "--spot",
                           FAKE_AWS_SPOT_HISTORY=history)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("$0.40 to $0.60 per hour", p.stdout)
        self.assertNotIn("left out", p.stdout)

    def test_up_dry_run_says_unknown_when_the_price_lookup_fails(self):
        p = self.run_cloud("up", "--region", "us-east-1",
                           FAKE_AWS_FAIL="pricing get-products")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("unknown", p.stdout)
        self.assertTrue(
            p.stdout.strip().endswith("Nothing was created. Run again with --yes to start it."),
            p.stdout)
        self.assert_nothing_created()

    def test_up_stops_when_the_quota_is_too_low(self):
        p = self.run_cloud("up", "--region", "us-east-1", FAKE_AWS_QUOTA="4")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Running On-Demand G and VT instances", p.stderr)
        self.assertIn("8 or more", p.stderr)
        self.assert_nothing_created()

        # The spot quota has its own name and code to look up.
        p = self.run_cloud("up", "--region", "us-east-1", "--spot", FAKE_AWS_QUOTA="0")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("All G and VT Spot Instance Requests", p.stderr)

    def test_up_continues_with_a_warning_when_the_quota_lookup_fails(self):
        p = self.run_cloud("up", "--region", "us-east-1",
                           FAKE_AWS_FAIL="service-quotas get-service-quota")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("warning:", p.stdout)
        self.assertTrue(
            p.stdout.strip().endswith("Nothing was created. Run again with --yes to start it."),
            p.stdout)

    def test_up_stops_without_the_session_manager_plugin(self):
        (self.bin / ("session-manager-plugin" + (".cmd" if WINDOWS else ""))).unlink()
        # PATH holds only the fake bin, so a real plugin on this computer can't be found.
        p = self.run_cloud("up", "--region", "us-east-1", PATH=str(self.bin))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("session-manager-plugin", p.stderr)
        self.assertIn("https://docs.aws.amazon.com/systems-manager/latest/userguide/"
                      "session-manager-working-with-install-plugin.html", p.stderr)

    def test_up_stops_without_the_aws_cli(self):
        (self.bin / ("aws" + (".exe" if WINDOWS else ""))).rename(self.tmp / "hidden-aws")
        # PATH holds only the fake bin, so no real aws can answer either.
        p = self.run_cloud("up", "--region", "us-east-1", PATH=str(self.bin))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("aws command is not on PATH", p.stderr)

    def test_up_stops_when_not_signed_in(self):
        p = self.run_cloud("up", "--region", "us-east-1",
                           FAKE_AWS_FAIL="sts get-caller-identity")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("sso login", p.stderr)

    def test_up_stops_when_a_machine_is_already_live_here(self):
        self.seed_instance(iid="i-live1")
        p = self.run_cloud("up", "--region", "us-east-1")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("already live in us-east-1", p.stderr)
        self.assertIn("i-live1", p.stderr)
        self.assert_nothing_created()

    def test_up_stops_when_a_machine_is_live_in_the_state_files_region(self):
        (self.home / "cloud.json").write_text(json.dumps({"region": "us-west-2"}))
        self.seed_instance(iid="i-far", region="us-west-2")
        p = self.run_cloud("up", "--region", "us-east-1")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("already live", p.stderr)
        self.assertIn("us-west-2", p.stderr)
        self.assert_nothing_created(state_before={"region": "us-west-2"})

    def test_up_stops_when_the_state_files_other_region_cannot_be_checked(self):
        (self.home / "cloud.json").write_text(json.dumps({"region": "us-west-2"}))
        p = self.run_cloud("up", "--region", "us-east-1", FAKE_AWS_REGION_FAIL="us-west-2")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("cannot be checked", p.stderr)
        self.assertIn("cannot be ruled out", p.stderr)
        self.assert_nothing_created(state_before={"region": "us-west-2"})

    def test_up_refuses_when_the_saved_place_cannot_be_checked(self):
        # A saved place with maybe_live true that AWS will not answer about rules out
        # nothing, so `up` refuses and says both ways out.
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-west-2", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        p = self.run_cloud("up", "--region", "us-east-1", FAKE_AWS_REGION_FAIL="us-west-2")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("cannot be checked", p.stderr)
        self.assertIn("cannot be ruled out", p.stderr)
        self.assertIn("Sign in to account 123456789012 and run "
                      "`down --region us-west-2`", p.stderr)
        self.assertIn("EC2 console", p.stderr)
        self.assertIn(str(self.home / "cloud.json"), p.stderr)  # the state file to delete
        self.assert_nothing_created(state_before={"region": "us-west-2", "profile": None,
                                                  "account": "123456789012",
                                                  "maybe_live": True})

    def test_up_refuses_while_a_stack_is_being_created_here(self):
        # Even a dry run must not go ahead while a creating stack may start a machine.
        self.seed_stack(status="CREATE_IN_PROGRESS")
        p = self.run_cloud("up", "--region", "us-east-1")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("being created right now", p.stderr)
        self.assert_nothing_created()

    def test_up_refuses_while_a_stack_is_being_created_there(self):
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-west-2", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        self.seed_stack(status="CREATE_IN_PROGRESS", region="us-west-2")
        p = self.run_cloud("up", "--region", "us-east-1")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("being created right now where the state file points", p.stderr)
        self.assertIn("`down --region us-west-2`", p.stderr)
        self.assert_nothing_created(state_before={"region": "us-west-2", "profile": None,
                                                  "account": "123456789012",
                                                  "maybe_live": True})

    def test_up_refuses_when_the_saved_places_machines_cannot_be_listed(self):
        # sts answers for the saved place, but its describe-instances does not; the
        # ways out must survive that failure too.
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-west-2", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        p = self.run_cloud("up", "--region", "us-east-1",
                           FAKE_AWS_DENY_INSTANCES_IN="us-west-2")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("cannot be checked", p.stderr)
        self.assertIn("cannot be ruled out", p.stderr)
        self.assertIn("Sign in to account 123456789012 and run "
                      "`down --region us-west-2`", p.stderr)
        self.assertIn(str(self.home / "cloud.json"), p.stderr)
        self.assert_nothing_created(state_before={"region": "us-west-2", "profile": None,
                                                  "account": "123456789012",
                                                  "maybe_live": True})

    def test_up_refuses_when_the_saved_profile_now_signs_in_to_another_account(self):
        (self.home / "cloud.json").write_text(json.dumps(
            {"region": "us-east-1", "profile": None, "account": "123456789012",
             "maybe_live": True}))
        p = self.run_cloud("up", "--region", "us-west-2",
                           FAKE_ACCOUNTS=json.dumps({"": "987654321098"}))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("now signs in to account 987654321098", p.stderr)
        self.assertIn("cannot be ruled out", p.stderr)
        self.assertIn("Sign in to account 123456789012 and run "
                      "`down --region us-east-1`", p.stderr)
        self.assert_nothing_created(state_before={"region": "us-east-1", "profile": None,
                                                  "account": "123456789012",
                                                  "maybe_live": True})

    def test_up_stops_for_a_machine_under_the_default_profile_when_another_is_asked(self):
        # The state file was written by an `up` without --profile, so its machine runs
        # in the default account; another profile that signs in to another account must
        # still check the pair the state file points at.
        self.seed_instance(iid="i-default")  # a default-account machine here
        (self.home / "cloud.json").write_text(
            json.dumps({"region": "us-east-1", "profile": None}))
        p = self.run_cloud("up", "--region", "us-east-1", "--profile", "work",
                           FAKE_ACCOUNTS=json.dumps({"work": "987654321098"}))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("already live where the state file points", p.stderr)
        self.assertIn("i-default", p.stderr)
        self.assert_nothing_created(state_before={"region": "us-east-1", "profile": None})

    def test_up_closes_its_own_old_tunnel_and_waits_for_the_port(self):
        # A tunnel of ours can outlive a machine that deleted itself; `up` must signal it
        # and give the port up to 3 seconds to become free instead of dying at once.
        port = free_port()
        code = ("import socket,time;"
                f"s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);"
                f"s.bind(('127.0.0.1',{port}));s.listen(5);time.sleep(60)")
        proc = subprocess.Popen([sys.executable, "-c", code, "ssm", "start-session",
                                 "--parameters", f"portNumber=8080,localPortNumber={port}"],
                                start_new_session=True)
        self.strays.append(proc)

        def listening():
            with socket.socket() as s:
                return s.connect_ex(("127.0.0.1", port)) == 0
        self.wait_for(listening, what="the old tunnel to hold the port")
        (self.home / "cloud.json").write_text(json.dumps({"tunnel_pid": proc.pid}))
        p = self.run_cloud("up", "--region", "us-east-1", QWEN_CLOUD_PORT=port)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Nothing was created", p.stdout)


class UpConfirmedTest(Base):
    """`up --yes`: the exact stack parameters, zone retries and waiting for readiness."""

    def tunnel_port(self, **cfg):
        """A QWEN_CLOUD_PORT override whose /health stand-in starts serving only once
        create-stack has been called. Step 4 of `up` refuses to continue while anything
        already listens on the port, so the fake tunnel must not be bound before that
        check — but step 13 needs an answer when it polls."""
        port = free_port()

        def serve_when_created():
            deadline = time.time() + 60
            while time.time() < deadline:
                if self.log_path.exists() \
                        and "create-stack" in self.log_path.read_text(errors="replace"):
                    break
                time.sleep(0.02)
            server = ThreadingHTTPServer(("127.0.0.1", port), HealthHandler)
            server.cfg = cfg
            self.server = server
            threading.Thread(target=server.serve_forever, daemon=True).start()

        threading.Thread(target=serve_when_created, daemon=True).start()
        return {"QWEN_CLOUD_PORT": port}

    def create_calls(self):
        return [c for c in self.calls()
                if len(c) > 2 and c[:2] == ["cloudformation", "create-stack"]]

    @staticmethod
    def params_of(call_argv):
        # The real CLI only accepts a JSON list of ParameterKey/ParameterValue pairs.
        raw = json.loads(call_argv[call_argv.index("--parameters") + 1])
        if not isinstance(raw, list):
            raise AssertionError(f"--parameters must be a list, got: {raw}")
        for p in raw:
            assert (isinstance(p, dict) and set(p) == {"ParameterKey", "ParameterValue"}
                    and all(isinstance(v, str) for v in p.values())), \
                f"bad --parameters entry: {p}"
        return {p["ParameterKey"]: p["ParameterValue"] for p in raw}

    @staticmethod
    def utc(argv_value, fmt="%Y-%m-%dT%H:%M:%S"):
        return datetime.strptime(argv_value, fmt).replace(tzinfo=timezone.utc)

    def test_up_yes_removes_a_leftover_stack_first(self):
        over = self.tunnel_port()
        self.seed_stack(status="ROLLBACK_COMPLETE")
        p = self.run_cloud("up", "--yes", "--region", "us-east-1", **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        texts = self.call_texts()
        deletes = [i for i, t in enumerate(texts) if t.startswith("cloudformation delete-stack")]
        creates = [i for i, t in enumerate(texts) if " create-stack " in f" {t} "]
        self.assertEqual(len(deletes), 1, texts)
        self.assertLess(deletes[0], creates[0], f"the stack was not removed first: {texts}")

    def test_up_yes_creates_with_exact_parameters_and_prints_the_settings_entry(self):
        over = self.tunnel_port()
        port = over["QWEN_CLOUD_PORT"]
        p = self.run_cloud("up", "--yes", "--region", "us-east-1", **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)

        creates = self.create_calls()
        self.assertEqual(len(creates), 1, self.call_texts())
        argv = creates[0]
        self.assertIn("--template-body", argv)
        template = argv[argv.index("--template-body") + 1]
        self.assertTrue(template.startswith("file://"), template)
        self.assertTrue(template.endswith("cloud/aws.yaml"), template)
        self.assertEqual(argv[argv.index("--capabilities") + 1], "CAPABILITY_IAM")
        self.assertEqual(argv[argv.index("--on-failure") + 1], "DELETE")

        params = self.params_of(argv)
        for value in params.values():
            self.assertIsInstance(value, str, f"{params} must send strings only")
        self.assertEqual(params["InstanceType"], "g5.2xlarge")
        self.assertEqual(params["AvailabilityZone"], "us-east-1a")  # sorted offerings first
        self.assertEqual(params["Spot"], "false")
        self.assertEqual(params["ContextTokens"], "250000")
        self.assertEqual(params["IdleMinutes"], "20")
        self.assertEqual(params["HardStop"], "0")  # no --max-hours: never hard-stops
        off_at = (self.utc(params["OffAt"]) - datetime.now(timezone.utc)).total_seconds()
        self.assertAlmostEqual(off_at, 3600, delta=120)  # now + one hour
        self.assertNotIn("Boundary", params)  # this account has no boundary policy
        self.assertNotIn("FlowLogBucket", params)

        self.assertIn("The machine is ready", p.stdout)
        self.assertIn("--model qwen4-35b-a3b-aws", p.stdout)
        for fragment in ('"id": "qwen4-35b-a3b-aws"', '"envKey": "QWEN_CLOUD_API_KEY"',
                         f'"baseUrl": "http://127.0.0.1:{port}/v1"',
                         '"contextWindowSize": 250000', '"timeout": 600000',
                         '"streamIdleTimeoutMs": 600000', '"max_tokens": 100000',
                         '"QWEN_CLOUD_API_KEY": "unused"',
                         # A fresh Qwen Code refuses to start without it.
                         '"selectedType": "openai"'):
            self.assertIn(fragment, p.stdout)

        # The state was saved before creating anything; the settings file was not touched.
        state = json.loads((self.home / "cloud.json").read_text())
        self.assertEqual(state["region"], "us-east-1")
        self.assertIsNone(state["profile"])
        self.assertEqual(state["account"], "123456789012")
        self.assertIs(state["maybe_live"], True)  # until `down` confirms it empty
        self.assertIsInstance(state["tunnel_pid"], int)
        self.assertFalse((Path(self.tmp / "no-such-real-home") / ".qwen").exists(),
                         "the program edited the user's Qwen settings")

    def test_up_yes_sends_spot_max_hours_idle_and_the_boundary_policy(self):
        over = self.tunnel_port()
        history = json.dumps([
            {"AvailabilityZone": "us-east-1b", "SpotPrice": "0.40",
             "Timestamp": "2026-12-15T02:00:00Z"},
            {"AvailabilityZone": "us-east-1a", "SpotPrice": "0.50",
             "Timestamp": "2026-12-15T02:00:00Z"}])
        p = self.run_cloud("up", "--yes", "--spot", "--max-hours", "2", "--idle", "30",
                           "--flow-logs", "arn:aws:s3:::my-logs",
                           "--region", "us-east-1", FAKE_AWS_SPOT_HISTORY=history,
                           FAKE_AWS_BOUNDARY="exists", **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("connections are recorded in arn:aws:s3:::my-logs", p.stdout)
        creates = self.create_calls()
        self.assertEqual(len(creates), 1)
        params = self.params_of(creates[0])
        self.assertEqual(params["AvailabilityZone"], "us-east-1b")  # cheapest zone first
        self.assertEqual(params["Spot"], "true")
        self.assertEqual(params["IdleMinutes"], "30")
        hard_stop = int(params["HardStop"])
        self.assertAlmostEqual(hard_stop - time.time(), 2 * 3600, delta=120)
        off_at = (self.utc(params["OffAt"]) - datetime.now(timezone.utc)).total_seconds()
        self.assertAlmostEqual(off_at, 3600, delta=120)  # one hour beats the two-hour stop
        self.assertEqual(params["Boundary"],
                         "arn:aws:iam::123456789012:policy/qwen-gpu-boundary")
        self.assertEqual(params["FlowLogBucket"], "arn:aws:s3:::my-logs")

    def test_the_boundary_policy_uses_the_sign_ins_partition(self):
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_PARTITION="aws-us-gov", FAKE_AWS_BOUNDARY="exists", **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        params = self.params_of(self.create_calls()[0])
        self.assertEqual(params["Boundary"],
                         "arn:aws-us-gov:iam::123456789012:policy/qwen-gpu-boundary")

    def test_flow_logs_come_from_the_environment_and_must_be_a_bucket_arn(self):
        p = self.run_cloud("up", "--region", "us-east-1",
                           QWEN_CLOUD_FLOW_LOGS="arn:aws:s3:::env-logs")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("connections are recorded in arn:aws:s3:::env-logs", p.stdout)
        p = self.run_cloud("up", "--region", "us-east-1", "--flow-logs", "my-logs")
        self.assertEqual(p.returncode, 1)
        self.assertIn("needs a bucket ARN", p.stderr)

    def test_up_yes_does_not_re_print_the_entry_when_settings_already_use_the_port(self):
        over = self.tunnel_port()
        qhome = self.tmp / "qhome"
        qhome.mkdir()
        (qhome / "settings.json").write_text(json.dumps(
            {"modelProviders": {"openai": [
                {"id": "already-there",
                 "baseUrl": f"http://127.0.0.1:{over['QWEN_CLOUD_PORT']}/v1"}]}}))
        p = self.run_cloud("up", "--yes", "--region", "us-east-1", QWEN_HOME=qhome, **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("The machine is ready", p.stdout)
        self.assertNotIn("QWEN_CLOUD_API_KEY", p.stdout)

    def test_up_yes_warns_and_continues_when_the_boundary_check_is_denied(self):
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_BOUNDARY="denied", **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("warning:", p.stdout)
        self.assertIn("boundary", p.stdout)
        creates = self.create_calls()
        self.assertEqual(len(creates), 1)
        self.assertNotIn("Boundary", self.params_of(creates[0]))

    def test_no_capacity_in_the_first_zone_tries_the_second(self):
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_ZONE_FAIL="us-east-1a",
                           FAKE_AWS_ZONE_REASON=(
                               "InsufficientInstanceCapacity: the A10Gs are gone (fake)"),
                           **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        zones = [self.params_of(c)["AvailabilityZone"] for c in self.create_calls()]
        self.assertEqual(zones, ["us-east-1a", "us-east-1b"])
        # The short line says what matters here; AWS's own long message is not printed.
        self.assertIn("us-east-1a has no free g5.2xlarge; trying another zone", p.stdout)
        self.assertNotIn("the A10Gs are gone (fake)", p.stdout)
        self.assertNotIn("a later duplicate failure", p.stdout)
        self.assertIn("The machine is ready", p.stdout)

    def test_another_failure_does_not_try_the_next_zone(self):
        over = self.tunnel_port()
        reason = "You have requested more vCPU than this account allows (fake)"
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_ZONE_FAIL="us-east-1a", FAKE_AWS_ZONE_REASON=reason,
                           **over)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(len(self.create_calls()), 1)
        self.assertIn(reason, p.stderr)
        # The failed stack ended DELETE_COMPLETE: AWS removed everything it made.
        self.assertNotIn("costing money", p.stderr)
        self.assertNotIn("The machine is ready", p.stdout)

    def test_a_stack_failure_that_was_not_deleted_says_to_run_down(self):
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_STACK_STATUS="CREATE_FAILED", **over)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(len(self.create_calls()), 1)
        self.assertIn("CREATE_FAILED", p.stderr)
        self.assertIn("`down`", p.stderr)
        # The stack was left behind, so a machine cannot be ruled out: warn.
        self.assertIn("costing money in us-east-1 (profile default)", p.stderr)

    def test_the_machine_disappearing_while_waiting_is_reported_with_console_lines(self):
        console = "\n".join(f"boot line {i:02d}" for i in range(1, 41)) \
            + "\nLASTLINE-QWEN-CONSOLE\n"
        # The machine vanishes from the third describe-instances on: step 3 sees it once,
        # then three empty wait polls (one empty answer is only EC2 lag) end the wait.
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           QWEN_CLOUD_PORT=free_port(),  # nothing answers /health here
                           FAKE_AWS_VANISH_AFTER="3", FAKE_AWS_CONSOLE=console)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("the machine disappeared while starting", p.stderr)
        texts = self.call_texts()
        self.assertTrue(any("get-console-output" in t for t in texts),
                        f"the console was never read: {texts}")
        self.assertIn("LASTLINE-QWEN-CONSOLE", p.stderr)   # the last lines are shown
        self.assertIn("boot line 40", p.stderr)
        self.assertNotIn("boot line 05", p.stderr)         # only the last 30 lines
        self.assertIn("costing money in us-east-1 (profile default)", p.stderr)

    def test_a_lagging_ec2_answer_does_not_stop_up(self):
        # Two empty describe-instances answers are lag, not a vanished machine; `up`
        # must carry on and get ready.
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_EMPTY_ANSWERS="2", **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("The machine is ready", p.stdout)

    def test_no_stack_id_from_aws_warns_about_money(self):
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_NO_STACK_ID="1", **over)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("no StackId", p.stderr)
        self.assertIn("costing money in us-east-1 (profile default)", p.stderr)

    def test_no_capacity_in_any_zone_does_not_warn_about_money(self):
        # The one offered zone failed and its stack ended DELETE_COMPLETE: AWS removed
        # everything it made, so there is nothing to warn about.
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           QWEN_CLOUD_PORT=free_port(), FAKE_AWS_ZONES="us-east-1a",
                           FAKE_AWS_ZONE_FAIL="us-east-1a")
        self.assertEqual(p.returncode, 1)
        # The last zone's short line has no "; trying another zone" tail ...
        self.assertIn("us-east-1a has no free g5.2xlarge\n", p.stdout)
        self.assertNotIn("trying another zone", p.stdout)
        # ... and the final error keeps AWS's own reason.
        self.assertIn("no zone could start g5.2xlarge in us-east-1", p.stderr)
        self.assertIn("InsufficientInstanceCapacity: no capacity (fake)", p.stderr)
        self.assertNotIn("costing money", p.stderr)

    def test_a_dead_tunnel_is_started_again_until_the_wait_gives_up(self):
        # Sessions that die at once leave the port free, so `up` keeps opening new ones;
        # with nothing ever answering it must give up and warn about the machine. (A
        # server answering on the port without a tunnel of ours is refused at once as
        # "other" now — see test_a_foreign_healthy_server_during_the_wait_refuses.)
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           QWEN_CLOUD_PORT=free_port(), FAKE_AWS_TUNNEL_DIES="1",
                           QWEN_CLOUD_READY_MINUTES="0.2", timeout=90)
        self.assertNotEqual(p.returncode, 0)
        starts = [t for t in self.call_texts() if "ssm start-session" in t]
        self.assertGreaterEqual(len(starts), 2, f"the tunnel was not restarted: {starts}")
        self.assertIn("Timed out", p.stderr)
        self.assertIn("costing money in us-east-1 (profile default)", p.stderr)

    def test_a_foreign_healthy_server_during_the_wait_refuses_and_warns(self):
        # The stand-in starts answering once create-stack was seen; without our model
        # in its list it is another program, so `up` must stop at once — and a machine
        # may be running by then, hence the money warning.
        over = self.tunnel_port(models_raw='{"data": [{"id": "someone-elses-model"}]}')
        p = self.run_cloud("up", "--yes", "--region", "us-east-1", **over)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(f"port {over['QWEN_CLOUD_PORT']}", p.stderr)
        self.assertIn("costing money in us-east-1 (profile default)", p.stderr)
        self.assertNotIn("The machine is ready", p.stdout)

    def test_sigint_while_waiting_for_health_warns_about_money(self):
        # Nothing answers /health on this port, so `up --yes` keeps waiting; the real
        # SIGINT must land in that wait and still say a machine may be costing money.
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "up", "--yes", "--region", "us-east-1"],
            env=self.env(QWEN_CLOUD_PORT=free_port()),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            # Windows has no SIGINT to send to one process; Ctrl-Break goes to a group.
            **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {}))
        try:
            # The log holds JSON argv lists, so match one quoted token of the call.
            self.wait_for(lambda: self.log_path.exists() and '"start-session"'
                          in self.log_path.read_text(errors="replace"),
                          timeout=60, what="the tunnel to open")
            proc.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGINT)
            out = proc.communicate(timeout=60)[0]
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        self.assertNotIn("Traceback", out, out)
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn("Interrupted", out)
        self.assertIn("costing money in us-east-1 (profile default)", out)
        self.assertIn("`down --region us-east-1` removes it", out)

    @unittest.skipIf(WINDOWS, "SIGTERM on Windows is TerminateProcess, which no program "
                                "can catch; Ctrl-Break is tested instead")
    def test_sigterm_while_waiting_for_health_warns_about_money(self):
        # A closing terminal or a kill must not silence the warning either.
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "up", "--yes", "--region", "us-east-1"],
            env=self.env(QWEN_CLOUD_PORT=free_port()),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        try:
            self.wait_for(lambda: self.log_path.exists() and '"start-session"'
                          in self.log_path.read_text(errors="replace"),
                          timeout=60, what="the tunnel to open")
            proc.send_signal(signal.SIGTERM)
            out = proc.communicate(timeout=60)[0]
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        self.assertNotIn("Traceback", out, out)
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn("Interrupted", out)
        self.assertIn("costing money in us-east-1 (profile default)", out)

    @unittest.skipIf(WINDOWS, "Windows has no SIGHUP or nohup")
    def test_an_ignored_sighup_stays_ignored_so_nohup_keeps_running(self):
        # `nohup` starts programs with SIGHUP ignored; installing a handler for it would
        # make a closing terminal stop an `up` the user deliberately detached.
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "up", "--yes", "--region", "us-east-1"],
            env=self.env(QWEN_CLOUD_PORT=free_port()),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
        try:
            self.wait_for(lambda: self.log_path.exists() and '"start-session"'
                          in self.log_path.read_text(errors="replace"),
                          timeout=60, what="the tunnel to open")
            proc.send_signal(signal.SIGHUP)  # as if the terminal closed
            time.sleep(1)
            self.assertIsNone(proc.poll(), "SIGHUP stopped an `up` started under nohup")
            proc.send_signal(signal.SIGTERM)  # SIGTERM is still ours to handle
            out = proc.communicate(timeout=60)[0]
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        self.assertNotIn("Traceback", out, out)
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn("costing money in us-east-1 (profile default)", out)

    def test_the_ready_timeout_warns_about_money_with_the_profile(self):
        p = self.run_cloud("up", "--yes", "--region", "us-east-1", "--profile", "work",
                           QWEN_CLOUD_READY_MINUTES="0.1",  # the wait, shortened for tests
                           QWEN_CLOUD_PORT=free_port(), timeout=90)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("Timed out", p.stderr)
        self.assertIn("costing money in us-east-1 (profile work)", p.stderr)
        self.assertIn("`down --region us-east-1 --profile work` removes it", p.stderr)

    def test_an_aws_error_after_the_stack_exists_warns_about_money(self):
        # Only the StackId polls match this failure: create-stack itself succeeds, and
        # the first describe-stacks by ARN then fails as if the sign-in had expired.
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_FAIL="describe-stacks --stack-name arn:",
                           QWEN_CLOUD_PORT=free_port())
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("error:", p.stderr)
        self.assertIn("is not allowed to work today", p.stderr)
        self.assertEqual(len(self.create_calls()), 1, self.call_texts())
        self.assertIn("costing money in us-east-1 (profile default)", p.stderr)
        self.assertIn("`down --region us-east-1` removes it", p.stderr)

    def test_a_zone_too_dear_is_left_out_and_never_tried(self):
        history = json.dumps([
            {"AvailabilityZone": "us-east-1a", "SpotPrice": "0.50",
             "Timestamp": "2026-12-15T02:00:00Z"},
            {"AvailabilityZone": "us-east-1b", "SpotPrice": "1.20",  # more than 1.5x $0.50
             "Timestamp": "2026-12-15T02:00:00Z"}])
        p = self.run_cloud("up", "--yes", "--spot", "--region", "us-east-1",
                           QWEN_CLOUD_PORT=free_port(), FAKE_AWS_SPOT_HISTORY=history,
                           FAKE_AWS_ZONE_FAIL="us-east-1a")
        self.assertEqual(p.returncode, 1)
        # The dear zone is named with its price before anything was created ...
        self.assertIn("left out (more than 1.5 times the cheapest): us-east-1b at "
                      "$1.20 per hour", p.stdout)
        # ... and never passed to create-stack, even after the cheap one ran out of
        # capacity: falling back to it would cost more than the user agreed to pay.
        zones = [self.params_of(c)["AvailabilityZone"] for c in self.create_calls()]
        self.assertEqual(zones, ["us-east-1a"], f"a dropped zone was tried: {zones}")
        self.assertIn("no zone could start", p.stderr)
        self.assertIn("Try again later, or without --spot.", p.stderr)

    def test_the_creating_line_shows_the_zones_spot_price(self):
        over = self.tunnel_port()
        history = json.dumps([
            {"AvailabilityZone": "us-east-1b", "SpotPrice": "0.40",
             "Timestamp": "2026-12-15T02:00:00Z"},
            {"AvailabilityZone": "us-east-1a", "SpotPrice": "0.50",
             "Timestamp": "2026-12-15T02:00:00Z"}])
        p = self.run_cloud("up", "--yes", "--spot", "--region", "us-east-1",
                           FAKE_AWS_SPOT_HISTORY=history, **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("Creating the stack qwen-gpu in us-east-1b at $0.40 per hour ...",
                      p.stdout)

    def test_other_out_of_capacity_wordings_also_try_the_next_zone(self):
        for reason in ("We do not have sufficient capacity right now",
                       "Your request was declined: no Spot capacity left"):
            with self.subTest(reason=reason):
                self.log_path.unlink(missing_ok=True)  # one clean call log per wording
                self.save_fake_state({"instances": [], "stacks": {}})
                over = self.tunnel_port()
                p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                                   FAKE_AWS_ZONE_FAIL="us-east-1a",
                                   FAKE_AWS_ZONE_REASON=reason, **over)
                self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
                zones = [self.params_of(c)["AvailabilityZone"] for c in self.create_calls()]
                self.assertEqual(zones, ["us-east-1a", "us-east-1b"])

    def test_the_spot_quota_message_explains_the_wait(self):
        reason = ('Resource handler returned message: "Max spot instance count exceeded '
                  '(Service: Ec2, Status Code: 400, ...)"')
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--spot", "--region", "us-east-1",
                           FAKE_AWS_ZONE_FAIL="us-east-1a", FAKE_AWS_ZONE_REASON=reason,
                           **over)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        # The quota covers the whole region: no other zone is tried.
        self.assertEqual(len(self.create_calls()), 1, self.call_texts())
        self.assertIn("All G and VT Spot Instance Requests", p.stderr)
        self.assertIn("10 minutes or more", p.stderr)
        self.assertIn(reason, p.stderr)
        # Nothing was left running, so no money warning.
        self.assertNotIn("costing money", p.stderr)

    def test_the_on_demand_quota_message_explains_the_wait(self):
        reason = ('You have requested more vCPU capacity than your current vCPU limit of '
                  '8 allows ... (Service: Ec2, ..., VcpuLimitExceeded)')
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_ZONE_FAIL="us-east-1a", FAKE_AWS_ZONE_REASON=reason,
                           **over)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        # The quota covers the whole region: no other zone is tried.
        self.assertEqual(len(self.create_calls()), 1, self.call_texts())
        self.assertIn("Running On-Demand G and VT instances", p.stderr)
        self.assertIn("10 minutes or more", p.stderr)
        self.assertIn(reason, p.stderr)
        # Nothing was left running, so no money warning.
        self.assertNotIn("costing money", p.stderr)

    def test_on_demand_tries_the_zone_most_likely_to_have_a_machine_first(self):
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_SCORES='{"us-east-1b": 9, "us-east-1a": 3}', **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        # The machine lands in the best-scored zone; without scores it would have gone
        # to us-east-1a, the first by name.
        zones = [self.params_of(c)["AvailabilityZone"] for c in self.create_calls()]
        self.assertEqual(zones, ["us-east-1b"])

    def test_equal_scores_keep_the_order_the_zones_came_in(self):
        over = self.tunnel_port()
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_SCORES='{"us-east-1b": 6, "us-east-1a": 6}', **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        zones = [self.params_of(c)["AvailabilityZone"] for c in self.create_calls()]
        self.assertEqual(zones, ["us-east-1a"])

    def test_a_zone_without_a_score_goes_last_but_is_still_tried(self):
        over = self.tunnel_port()
        # us-east-1b scores best but runs out of capacity; the zone AWS scored nothing
        # for goes last and must still be tried.
        p = self.run_cloud("up", "--yes", "--region", "us-east-1",
                           FAKE_AWS_SCORES='{"us-east-1b": 9}',
                           FAKE_AWS_ZONE_FAIL="us-east-1b", **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        zones = [self.params_of(c)["AvailabilityZone"] for c in self.create_calls()]
        self.assertEqual(zones, ["us-east-1b", "us-east-1a"])

    def test_spot_orders_kept_zones_by_score_and_never_tries_a_dropped_one(self):
        over = self.tunnel_port()
        history = json.dumps([
            {"AvailabilityZone": "us-east-1a", "SpotPrice": "0.50",
             "Timestamp": "2026-12-15T02:00:00Z"},
            {"AvailabilityZone": "us-east-1b", "SpotPrice": "0.60",
             "Timestamp": "2026-12-15T02:00:00Z"},
            {"AvailabilityZone": "us-east-1c", "SpotPrice": "2.00",  # more than 1.5x $0.50
             "Timestamp": "2026-12-15T02:00:00Z"}])
        p = self.run_cloud("up", "--yes", "--spot", "--region", "us-east-1",
                           FAKE_AWS_ZONES="us-east-1a,us-east-1b,us-east-1c",
                           FAKE_AWS_SPOT_HISTORY=history,
                           # The dear zone scores best and must still never be tried.
                           FAKE_AWS_SCORES='{"us-east-1c": 10, "us-east-1a": 3, '
                                           '"us-east-1b": 9}',
                           FAKE_AWS_ZONE_FAIL="us-east-1b", **over)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        # The kept zones are tried by score — not cheapest first: us-east-1a is the
        # cheapest but scores lowest, so it goes second.
        zones = [self.params_of(c)["AvailabilityZone"] for c in self.create_calls()]
        self.assertEqual(zones, ["us-east-1b", "us-east-1a"])
        # The price range is still the lowest and highest of the zones tried ...
        self.assertIn("$0.50 to $0.60 per hour, depending on the zone; "
                      "the zone most likely to have a machine is tried first", p.stdout)
        # ... even though the dearest kept zone (us-east-1b at $0.60) goes first.
        self.assertIn("Creating the stack qwen-gpu in us-east-1b at $0.60 per hour ...",
                      p.stdout)
        # The dropped zone is named with its price, and its best score changes nothing.
        self.assertIn("left out (more than 1.5 times the cheapest): us-east-1c at "
                      "$2.00 per hour", p.stdout)

    def test_a_failed_or_wrong_shaped_score_call_keeps_the_zone_order(self):
        # The score lookup is a hint only: when either call fails or its answer isn't as
        # expected, `up` carries on in the old order, prints nothing about it and exits 0.
        # Each case carries scores that would have tried us-east-1b first, so the old
        # order below only survives when the hint really was dropped.
        reorder = {"FAKE_AWS_SCORES": '{"us-east-1b": 9}'}
        cases = [
            ("the scores call fails", {**reorder, "FAKE_AWS_FAIL": "get-spot-placement-scores"}),
            ("the zone-list call fails", {**reorder, "FAKE_AWS_FAIL": "describe-availability-zones"}),
            ("a wrong-shaped scores answer", {
                **reorder, "FAKE_AWS_SCORES_SHAPE": '{"SpotPlacementScores": [{"Nope": 1}]}'}),
            ("a wrong-shaped zone-list answer", {
                **reorder, "FAKE_AWS_AZONES_SHAPE": '{"AvailabilityZones": [{"Nope": 1}]}'}),
        ]
        for what, over in cases:
            with self.subTest(what=what):
                self.log_path.unlink(missing_ok=True)  # one clean call log per case
                self.save_fake_state({"instances": [], "stacks": {}})
                p = self.run_cloud("up", "--yes", "--region", "us-east-1", **over,
                                   **self.tunnel_port())
                self.assertEqual(p.returncode, 0, f"{what}: {p.stderr + p.stdout}")
                zones = [self.params_of(c)["AvailabilityZone"]
                         for c in self.create_calls()]
                self.assertEqual(zones, ["us-east-1a"], f"{what} changed the order: {zones}")
                self.assertIn("The machine is ready", p.stdout)

    def test_up_yes_refuses_to_delete_a_stack_that_is_being_created(self):
        over = self.tunnel_port()
        self.seed_stack(status="CREATE_IN_PROGRESS")  # another `up` may be running
        p = self.run_cloud("up", "--yes", "--region", "us-east-1", **over)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("CREATE_IN_PROGRESS", p.stderr)
        self.assertIn("may be running", p.stderr)
        texts = self.call_texts()
        self.assertFalse(any(t.startswith("cloudformation delete-stack") for t in texts),
                         f"the stack was deleted: {texts}")
        self.assertFalse(self.create_calls(), texts)


class ConnectAndLogsTest(Base):
    """`connect` reopens the tunnel; `logs` shows the boot console."""

    def test_connect_says_so_when_the_tunnel_already_answers(self):
        server = self.start_server(health=200)
        self.seed_instance(iid="i-c0")
        # The stand-in answers only as "our machine" with a saved tunnel of ours.
        self.save_own_tunnel(server.server_address[1])
        p = self.run_cloud("connect", "--region", "us-east-1",
                           QWEN_CLOUD_PORT=server.server_address[1])
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("already open", p.stdout)

    def test_connect_opens_a_new_tunnel_and_waits_for_health(self):
        server = self.start_server(fail_first=1)  # the first probe must fail
        port = server.server_address[1]
        self.seed_instance(iid="i-c1")
        # A saved tunnel of ours makes the stand-in "not ready" rather than "another
        # program", so `connect` proceeds to close it and open a fresh one.
        self.save_own_tunnel(port)
        p = self.run_cloud("connect", "--region", "us-east-1", QWEN_CLOUD_PORT=port)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("The tunnel is open", p.stdout)

        # The fake tunnel process records its own call asynchronously; give it a moment.
        pidfile = self.tmp / "tunnel-pids"
        self.wait_for(lambda: pidfile.exists(), what="the tunnel to start")
        # The saved-tunnel helper logged one start-session too; only this test's counts.
        starts = [c for c in self.calls() if len(c) > 2 and c[:2] == ["ssm", "start-session"]
                  and "i-c1" in c]
        self.assertEqual(len(starts), 1, self.call_texts())
        argv = starts[0]
        self.assertIn("i-c1", argv)
        self.assertIn("AWS-StartPortForwardingSession", argv)
        self.assertIn(f"portNumber=8080,localPortNumber={port}", argv)

        state = json.loads((self.home / "cloud.json").read_text())
        self.assertEqual(state["tunnel_pid"], int(pidfile.read_text().split()[-1]))

    def test_connect_without_a_machine_dies(self):
        p = self.run_cloud("connect", "--region", "us-east-1")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no machine is running", p.stderr)

    def test_logs_prints_the_console_output_of_the_live_machine(self):
        console = "qwen: downloading the model\nqwen: READY after 300 seconds\n"
        self.seed_instance(iid="i-l1")
        p = self.run_cloud("logs", "--region", "us-east-1", FAKE_AWS_CONSOLE=console)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("qwen: READY after 300 seconds", p.stdout)
        gets = [c for c in self.calls() if len(c) > 2 and c[:2] == ["ec2",
                "get-console-output"]]
        self.assertEqual(len(gets), 1)
        self.assertIn("--latest", gets[0])
        self.assertIn("i-l1", gets[0])

    def test_logs_says_so_when_there_is_no_console_output_yet(self):
        self.seed_instance(iid="i-l2")
        p = self.run_cloud("logs", "--region", "us-east-1")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        self.assertIn("No console output yet", p.stdout)

    def test_logs_without_a_machine_dies(self):
        p = self.run_cloud("logs", "--region", "us-east-1")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no machine is running", p.stderr)


class ForeignPortTest(Base):
    """A listener that is not our tunnel must never be called the machine."""

    def test_another_program_on_the_port_is_refused_everywhere(self):
        server = self.start_server(health=200)  # healthy, and it lists our model id
        port = server.server_address[1]
        over = {"QWEN_CLOUD_PORT": port}

        # `up` must not be fooled; with no machine of its own to stop at first, it finds
        # the foreign listener at the port check before creating anything.
        p = self.run_cloud("up", "--yes", "--region", "us-east-1", **over)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("already listening", p.stderr)
        texts = self.call_texts()
        self.assertFalse(any("create-stack" in t for t in texts),
                         f"a stack was created: {texts}")

        # With a machine running, status reports the foreign listener ...
        self.seed_instance()
        p = self.run_cloud("status", "--region", "us-east-1", **over)
        self.assertEqual(p.returncode, 0, p.stderr)  # status only reports; it never fails
        self.assertIn(f"another program uses port {port}", p.stdout)

        # ... and connect refuses instead of opening a second listener onto the port.
        p = self.run_cloud("connect", "--region", "us-east-1", **over)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("not our tunnel", p.stderr)
        starts = [c for c in self.calls() if len(c) > 2 and c[:2] == ["ssm", "start-session"]]
        self.assertFalse(starts, f"connect opened a tunnel anyway: {starts}")

    def test_our_tunnel_with_another_programs_model_is_not_open(self):
        server = self.start_server(health=200, models_raw='{"data": [{"id": "llama-2-7b"}]}')
        self.seed_instance()
        port = server.server_address[1]
        self.save_own_tunnel(port)  # the saved pid passes tunnel_is_ours ...
        over = {"QWEN_CLOUD_PORT": port}

        p = self.run_cloud("status", "--region", "us-east-1", **over)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"another program uses port {port}", p.stdout)

        def starts():
            return [c for c in self.calls() if len(c) > 2 and c[:2] == ["ssm", "start-session"]]

        before = starts()
        p = self.run_cloud("connect", "--region", "us-east-1", **over)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("not our tunnel", p.stderr)
        self.assertEqual(len(starts()), len(before), f"connect opened a tunnel: {starts()}")

    def test_a_garbage_models_response_is_not_our_model(self):
        server = self.start_server(health=200, models_raw="not json at all")
        self.seed_instance()
        port = server.server_address[1]
        self.save_own_tunnel(port)
        p = self.run_cloud("status", "--region", "us-east-1", QWEN_CLOUD_PORT=port)
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        # Ours runs and is healthy, but nothing lists our model: not open yet, no crash.
        self.assertIn("not ready yet", p.stdout)


class AwsCliPresenceTest(Base):
    """Every command needs the `aws` CLI itself; without it nothing can be checked."""

    def test_status_connect_and_logs_need_the_aws_cli(self):
        empty = self.tmp / "empty-path"  # a PATH directory with no aws in it
        empty.mkdir()
        for cmd in ("status", "connect", "logs"):
            with self.subTest(cmd=cmd):
                p = self.run_cloud(cmd, "--region", "us-east-1", PATH=str(empty))
                self.assertEqual(p.returncode, 1)
                self.assertIn("the aws command is not on PATH", p.stderr)

    def test_down_without_the_aws_cli_says_a_machine_may_still_be_running(self):
        # Without the CLI, down cannot confirm anything: say so before giving up.
        empty = self.tmp / "empty-path"
        empty.mkdir()
        p = self.run_cloud("down", "--region", "us-east-1", PATH=str(empty))
        self.assertEqual(p.returncode, 1)
        self.assertIn("the aws command is not on PATH", p.stderr)
        self.assertIn("may still be running", p.stderr)


if __name__ == "__main__":
    unittest.main()
