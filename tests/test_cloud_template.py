"""The AWS template's billing and access rules, its startup script, and the timer that deletes
the machine.

The startup script and the timer are the real ones, cut out of the template and run with fake
commands."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

TEMPLATE = Path(__file__).parent.parent / "qwen-subagent" / "cloud" / "aws.yaml"
TEXT = TEMPLATE.read_text()
PERMISSIONS = (TEMPLATE.parent / "aws-permissions.yaml").read_text()
BASH = shutil.which("bash")
NOW = 1_800_000_000
MINUTE = 60


def watchdog():
    body = re.search(r"<<'WATCHDOG'\n(.*?)\n +WATCHDOG\n", TEXT, re.S).group(1)
    return textwrap.dedent(body) + "\n"


def only_these(folder, *tools):
    """Link a few harmless tools into `folder`, which run_bash then uses as the whole PATH."""
    for tool in tools:
        (folder / tool).symlink_to(shutil.which(tool))


def run_bash(args, folder, **env):
    """Run bash so that it can reach only what is in `folder`.

    These scripts shut the computer down and can format a disk, so a missing fake command must
    never mean running the real one. Bash also loads ~/.bashrc, which can reset PATH, when its
    input is a socket and SHLVL is below 2. Hence no input, another home and SHLVL."""
    return subprocess.run([BASH, *args], capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL,
                          env={"PATH": str(folder), "HOME": str(folder), "SHLVL": "2", **env})


def metrics(processing=0, prompt=100, predicted=50):
    return (f"# TYPE llamacpp:requests_processing gauge\nllamacpp:requests_processing {processing}\n"
            f"llamacpp:prompt_tokens_total {prompt}\nllamacpp:tokens_predicted_total {predicted}\n")


ON_THE_MACHINE = unittest.skipIf(
    os.name == "nt", "these scripts run on the Linux GPU machine, never on Windows, and the "
    "tests confine them to fake commands through PATH, which Git Bash does not honour the "
    "same way: a real shutdown could be reached. Run them on Linux.")


@ON_THE_MACHINE
class Watchdog(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.dir, self.bin = self.tmp / "state", self.tmp / "bin"
        self.dir.mkdir()
        self.bin.mkdir()
        self.script = self.tmp / "watchdog"
        self.script.write_text(watchdog())
        self.fake("curl", 'cat "$FAKE/metrics" 2>/dev/null')
        self.fake("systemctl", 'echo "$*" >> "$FAKE/systemctl"')
        self.fake("aws", 'printf "%s\\n" "$*" >> "$FAKE/aws"; exit "${AWS_EXIT:-0}"')
        self.fake("date", 'if [ "$*" = +%s ]; then echo "$NOW"; else exec real-date "$@"; fi')
        (self.bin / "real-date").symlink_to(shutil.which("date"))
        only_these(self.bin, "awk", "cat", "timeout")
        self.env(hard_stop=0)
        self.put("started", NOW - 60 * MINUTE)
        self.put("ready", "")
        self.put("count", metrics().split("\n", 2)[2].rstrip("\n"))

    def fake(self, name, body):
        (self.bin / name).write_text(f"#!/bin/bash\n{body}\n")
        (self.bin / name).chmod(0o755)

    def env(self, hard_stop):
        self.put("env", f"IDLE_MINUTES=20\nSETUP_MINUTES=40\nHARD_STOP={hard_stop}\n"
                        "OFF_SWITCH=qwen-gpu-off\n")

    def put(self, name, value):
        (self.dir / name).write_text(f"{value}\n")

    def tick(self, now=NOW, aws_exit=0, served=None):
        """One run of the timer. Returns whether it deleted the machine, and the new off time."""
        for name in ("systemctl", "aws"):
            (self.tmp / name).unlink(missing_ok=True)
        (self.tmp / "metrics").unlink(missing_ok=True)
        if served is not None:
            (self.tmp / "metrics").write_text(served)
        run_bash([str(self.script)], self.bin, QWEN_DIR=str(self.dir), FAKE=str(self.tmp),
                 NOW=str(now), AWS_EXIT=str(aws_exit))
        calls = self.tmp / "aws"
        off = re.search(r"at\((.*?)\)", calls.read_text()).group(1) if calls.exists() else None
        stopped = self.tmp / "systemctl"
        return stopped.exists() and stopped.read_text() == "poweroff\n", off

    def test_idle_machine_is_deleted_at_the_limit_and_not_before(self):
        self.put("active", NOW - 20 * MINUTE + 1)
        self.assertFalse(self.tick(served=metrics())[0])
        self.put("active", NOW - 20 * MINUTE)
        self.assertEqual(self.tick(served=metrics()), (True, None))

    def test_one_long_request_keeps_the_machine(self):
        self.put("active", NOW)
        for minute in range(0, 24 * 60, 10):
            now = NOW + minute * MINUTE
            stopped, off = self.tick(now, served=metrics(processing=1))
            self.assertFalse(stopped, f"deleted while busy after {minute} minutes")
            self.assertIsNotNone(off, "the off switch was not pushed back")

    def test_short_requests_between_runs_count_as_use(self):
        self.put("active", NOW - 30 * MINUTE)
        self.assertFalse(self.tick(served=metrics(predicted=51))[0])
        self.assertTrue(self.tick(NOW + 20 * MINUTE, served=metrics(predicted=51))[0])

    def test_dead_server_counts_as_idle(self):
        self.put("active", NOW - 20 * MINUTE)
        self.assertEqual(self.tick(served=None), (True, None))

    def test_unreadable_state_counts_as_idle(self):
        self.put("active", "garbage")
        self.assertTrue(self.tick(served=metrics())[0])
        (self.dir / "active").unlink()
        self.assertTrue(self.tick(served=metrics())[0])

    def test_off_switch_moves_to_an_hour_ahead_every_five_minutes(self):
        self.put("active", NOW)
        self.assertEqual(self.tick(served=metrics()), (False, "2027-01-15T09:00:00"))
        self.assertEqual(self.tick(NOW + 299, served=metrics()), (False, None))
        self.assertEqual(self.tick(NOW + 300, served=metrics()), (False, "2027-01-15T09:05:00"))

    def test_failed_push_is_tried_again_next_minute(self):
        self.put("active", NOW)
        self.assertIsNotNone(self.tick(aws_exit=1, served=metrics())[1])
        self.assertIsNotNone(self.tick(NOW + MINUTE, served=metrics())[1])

    def test_setup_is_kept_alive_until_its_limit(self):
        (self.dir / "ready").unlink()
        self.put("started", NOW - 40 * MINUTE + 1)
        self.assertEqual(self.tick(), (False, "2027-01-15T09:00:00"))
        self.put("started", NOW - 40 * MINUTE)
        self.assertEqual(self.tick(), (True, None))

    def test_max_hours_stops_a_busy_machine_and_caps_the_off_switch(self):
        self.env(hard_stop=NOW + 10 * MINUTE)
        self.put("active", NOW)
        self.assertEqual(self.tick(served=metrics(processing=1)), (False, "2027-01-15T08:10:00"))
        self.assertTrue(self.tick(NOW + 10 * MINUTE, served=metrics(processing=1))[0])


@ON_THE_MACHINE
class Startup(unittest.TestCase):
    """The machine's whole startup script, with its absolute paths moved under a temp directory."""

    PATHS = ("/var/lib/qwen", "/usr/local/bin", "/etc/systemd/system", "/opt/dlami/nvme")
    FILES = {"Qwen4-35B-A3B-UD-Q3_K_XL-00001-of-00002.gguf": b"first half\n",
             "Qwen4-35B-A3B-UD-Q3_K_XL-00002-of-00002.gguf": b"second half\n"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root, self.bin = self.tmp / "root", self.tmp / "bin"
        self.bin.mkdir()
        for path in self.PATHS:
            (self.root / path.lstrip("/")).mkdir(parents=True)
        self.state = self.root / "var/lib/qwen"
        for name, body in {
            "systemctl": 'echo "systemctl $*" >> "$FAKE/calls"',
            "docker": 'echo "docker $*" >> "$FAKE/calls"\n'
                      'case $1 in pull) exit "${PULL_EXIT:-0}";; inspect) echo "${SERVER:-running}";; esac',
            # Metadata, the health check, or a download of whatever the test put in files/.
            "curl": 'for a; do case $a in\n'
                    '  */api/token) echo token; exit;;\n'
                    '  */instance-id) echo i-0abc; exit;;\n'
                    '  */health) [ "${SERVER:-running}" = running ]; exit;;\n'
                    '  https://*) cp "$FAKE/files/${a##*/}" "$out"; echo "download" >> "$FAKE/calls"; exit;;\n'
                    'esac; [ "$last" = -o ] && out=$a; last=$a; done; exit 1',
            "mountpoint": "exit 0", "sleep": "exit 0", "nvidia-smi": "exit 0",
        }.items():
            (self.bin / name).write_text(f"#!/bin/bash\n{body}\n")
            (self.bin / name).chmod(0o755)
        only_these(self.bin, "cat", "chmod", "cp", "date", "mkdir", "sha256sum", "touch")
        (self.tmp / "files").mkdir()
        for name, data in self.FILES.items():
            (self.tmp / "files" / name).write_bytes(data)

    def script(self):
        user_data = TEXT[TEXT.index("        UserData:"):TEXT.index("\n  Machine:")]
        first, second = re.split(r"\n +- \|\n", user_data)
        first = first[first.index("#!/bin/bash"):]
        first = "\n".join(line.strip() for line in first.splitlines())
        for name, value in {"IdleMinutes": "20", "HardStop": "0", "AWS::StackName": "qwen-gpu",
                            "OffSwitchRole.Arn": "arn:role", "AWS::Partition": "aws",
                            "ContextTokens": "250000", "AWS::Region": "us-east-1"}.items():
            first = first.replace("${%s}" % name, value)
        self.assertNotIn("${", first)
        text = first + "\n" + textwrap.dedent(second)
        # The real checksums, swapped for the fake files'.
        sums = iter(hashlib.sha256(data).hexdigest() for data in self.FILES.values())
        text, swapped = re.subn(r"(?<=fetch \$)(first|second) [0-9a-f]{64}",
                                lambda m: f"{m.group(1)} {next(sums)}", text)
        self.assertEqual(swapped, 2)
        for path in self.PATHS:
            text = text.replace(path, str(self.root / path.lstrip("/")))
        return text

    def start(self, **env):
        p = run_bash(["-c", self.script()], self.bin, FAKE=str(self.tmp), **env)
        return p, (self.tmp / "calls").read_text().splitlines()

    def test_real_system_commands_are_out_of_reach(self):
        for tool in ("systemctl", "docker", "curl", "sleep", "mountpoint", "nvidia-smi"):
            (self.bin / tool).unlink()
        p = run_bash(["-c", "type -P systemctl poweroff shutdown reboot docker curl mount mkfs.xfs "
                            "lsblk aws sudo; echo $PATH"], self.bin)
        self.assertEqual(p.stdout, f"{self.bin}\n")

    def test_a_good_start(self):
        p, calls = self.start()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        # The timer is on before any download, and nothing turns it off again.
        self.assertEqual([c for c in calls if c.startswith("systemctl")],
                         ["systemctl daemon-reload", "systemctl enable --now qwen-watchdog.timer"])
        self.assertLess(calls.index("systemctl enable --now qwen-watchdog.timer"),
                        calls.index("download"))
        # What the timer reads: without these it would delete every machine, or none.
        self.assertTrue((self.state / "ready").exists())
        for name in ("started", "active"):
            self.assertRegex((self.state / name).read_text(), r"^\d{10}\n$")
        self.assertIn("OFF_SWITCH=qwen-gpu-off\n", (self.state / "env").read_text())
        self.assertIn("Name: !Sub ${AWS::StackName}-off\n", TEXT)
        self.assertEqual(json.loads((self.state / "target.json").read_text()), {
            "Arn": "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances", "RoleArn": "arn:role",
            "Input": '{"InstanceIds":["i-0abc"]}'})
        timer = (self.root / "etc/systemd/system/qwen-watchdog.timer").read_text()
        self.assertIn("OnBootSec=60\nOnUnitInactiveSec=60\n", timer)
        self.assertTrue(os.access(self.root / "usr/local/bin/qwen-watchdog", os.X_OK))
        run = next(c for c in calls if c.startswith("docker run")).split()
        self.assertIn("--metrics", run)  # the timer can't see a busy machine without it
        self.assertEqual(run[run.index("-p") + 1], "127.0.0.1:8080:8080")

    def assert_deleted(self, why, **env):
        p, calls = self.start(**env)
        self.assertNotEqual(p.returncode, 0, why)
        self.assertEqual(calls[-1], "systemctl poweroff", why)
        self.assertFalse((self.state / "ready").exists(), why)
        return calls

    def test_a_changed_model_file_is_never_run(self):
        (self.tmp / "files" / list(self.FILES)[1]).write_bytes(b"something else\n")
        calls = self.assert_deleted("wrong checksum")
        self.assertFalse([c for c in calls if c.startswith("docker run")])

    def test_a_failed_setup_deletes_the_machine(self):
        self.assert_deleted("image download failed", PULL_EXIT="1")

    def test_a_server_that_stops_deletes_the_machine(self):
        self.assert_deleted("llama.cpp exited", SERVER="exited")


class Template(unittest.TestCase):
    def test_nothing_that_bills_without_a_machine(self):
        types = set(re.findall(r"^    Type: (AWS::\S+)$", TEXT, re.M))
        self.assertEqual({t for t in types if t.startswith(("AWS::EC2", "AWS::S"))} - {
            "AWS::SSM::Parameter::Value<AWS::EC2::Image::Id>", "AWS::EC2::AvailabilityZone::Name"}, {
            "AWS::EC2::VPC", "AWS::EC2::InternetGateway", "AWS::EC2::VPCGatewayAttachment",
            "AWS::EC2::Subnet", "AWS::EC2::RouteTable", "AWS::EC2::Route",
            "AWS::EC2::SubnetRouteTableAssociation", "AWS::EC2::SecurityGroup",
            "AWS::EC2::LaunchTemplate", "AWS::EC2::Instance", "AWS::Scheduler::Schedule",
            "AWS::EC2::FlowLog"})

    def test_flow_logs_are_optional_and_start_before_the_machine(self):
        flow = re.search(r"\n  FlowLog:\n(.*?)\n  \w", TEXT, re.S).group(1)
        self.assertIn("Condition: HasFlowLogs", flow)
        self.assertIn("TrafficType: ALL", flow)
        machine = TEXT[TEXT.index("\n  Machine:"):TEXT.index("\nOutputs:")]
        self.assertIn("!If [HasFlowLogs, !Ref FlowLog, none]", machine)
        for action in ("ec2:CreateFlowLogs", "ec2:DeleteFlowLogs",
                       "logs:CreateLogDelivery", "logs:DeleteLogDelivery"):
            self.assertIn(f"- {action}\n", PERMISSIONS)

    def test_shutting_down_deletes_the_machine_and_its_disk(self):
        self.assertIn("InstanceInitiatedShutdownBehavior: terminate", TEXT)
        self.assertIn("DeleteOnTermination: true", TEXT)
        self.assertNotIn("DeletionPolicy", TEXT)

    def test_no_way_in(self):
        self.assertNotIn("Ingress", TEXT)
        self.assertNotIn("KeyName", TEXT)
        self.assertIn("-p 127.0.0.1:8080:8080", TEXT)
        self.assertIn("HttpTokens: required\n", TEXT)
        self.assertIn("HttpPutResponseHopLimit: 1 ", TEXT)

    def test_timer_starts_before_anything_is_downloaded(self):
        self.assertLess(TEXT.index("trap finish EXIT"), TEXT.index("enable --now qwen-watchdog"))
        self.assertLess(TEXT.index("enable --now qwen-watchdog"), TEXT.index("docker pull"))

    def test_schedule_input_matches_what_the_machine_sends(self):
        line = re.search(r'^ *(\{"Arn": "\$OFF_ACTION".*\})$', TEXT, re.M).group(1)
        sent = json.loads(line.replace("$id", "i-1"))
        self.assertEqual(json.loads(sent["Input"]), {"InstanceIds": ["i-1"]})
        self.assertIn("""Input: !Sub '{"InstanceIds":["${Machine}"]}'""", TEXT)

    def test_every_role_takes_the_boundary(self):
        self.assertEqual(TEXT.count("Type: AWS::IAM::Role\n"), TEXT.count(
            "PermissionsBoundary: !If [HasBoundary, !Ref Boundary, !Ref AWS::NoValue]"))


class Permissions(unittest.TestCase):
    def test_no_yaml_aliases_since_cloudformation_rejects_them(self):
        for text in (TEXT, PERMISSIONS):
            self.assertIsNone(re.search(r"(?:: |- )[&*][A-Za-z]", text))

    def statement(self, sid):
        return re.search(rf"- Sid: {sid}\n(.*?)(?=\n +- Sid:|\n\nOutputs)", PERMISSIONS, re.S).group(1)

    def test_roles_can_only_be_created_or_changed_within_the_boundary(self):
        guarded = self.statement("RolesOnlyWithinTheBoundary")
        self.assertIn('StringEquals: {"iam:PermissionsBoundary": !Ref Boundary}', guarded)
        for action in ("iam:CreateRole\n", "iam:PutRolePolicy\n"):
            self.assertIn(action, guarded)
            self.assertEqual(PERMISSIONS.count(action), 1)

    def test_no_way_around_the_boundary(self):
        for action in ("iam:*", "iam:AttachRolePolicy", "iam:PutRolePermissionsBoundary",
                       "iam:DeleteRolePermissionsBoundary", "iam:CreatePolicyVersion",
                       "iam:SetDefaultPolicyVersion", "iam:UpdateAssumeRolePolicy"):
            self.assertNotIn(action, PERMISSIONS)

    def test_the_boundary_covers_what_the_roles_use(self):
        roles = TEXT[TEXT.index("  MachineRole:"):TEXT.index("  # AWS terminates the machine")]
        boundary = PERMISSIONS[:PERMISSIONS.index("  User:")]
        used = set(re.findall(r"\b(?:ssm|ssmmessages|scheduler|iam|ec2):[A-Z]\w+", roles))
        used.discard("iam:PassedToService")
        self.assertEqual(len(used), 8)
        for action in used:
            self.assertIn(action, boundary)

    def test_the_rest_of_ec2_only_works_through_the_stack(self):
        direct = {"ec2:DescribeAvailabilityZones", "ec2:DescribeInstances",
                  "ec2:DescribeInstanceTypeOfferings", "ec2:DescribeSpotPriceHistory",
                  "ec2:GetSpotPlacementScores", "ec2:GetConsoleOutput", "ec2:TerminateInstances"}
        user = PERMISSIONS[PERMISSIONS.index("  User:"):]
        for sid in re.findall(r"- Sid: (\w+)", user):
            text = self.statement(sid)
            actions = set(re.findall(r"(?:- |Action: )(ec2:\S+)", text))
            if actions - direct:
                self.assertIn('"ForAnyValue:StringEquals": {"aws:CalledVia": cloudformation.amazonaws.com}',
                              text, sid)

    def test_the_stack_cannot_use_what_the_account_already_has(self):
        own = self.statement("OnlyInItsOwnNetwork")
        self.assertIn('StringEquals: {"aws:ResourceTag/aws:cloudformation:stack-name": qwen-gpu}', own)
        # These act on a network, route table or group named in the template, so anywhere else
        # they may only cover the new part itself.
        for action in ("AssociateRouteTable", "AttachInternetGateway", "AuthorizeSecurityGroupEgress",
                       "CreateFlowLogs", "CreateRoute", "CreateRouteTable", "CreateSecurityGroup",
                       "CreateSubnet", "RunInstances"):
            self.assertIn(f"- ec2:{action}\n", own)
        for sid, resources in {
                "NewParts": {"route-table", "security-group", "subnet"},
                "NewRulesAndFlowLogs": {"security-group-rule", "vpc-flow-log"},
                "StartWith": {"launch-template", "network-interface", "spot-instances-request"},
                "StartWithSmallDisks": {"volume"}, "StartFromAmazonImages": {"image", "snapshot"}}.items():
            self.assertEqual(set(re.findall(r":([a-z-]+)/\*\n", self.statement(sid))), resources, sid)
        self.assertNotIn("RunInstances", self.statement("NewParts"))
        self.assertNotIn("CreateFlowLogs", self.statement("NewParts"))
        self.assertIn('StringEquals: {"ec2:Owner": amazon}', self.statement("StartFromAmazonImages"))
        self.assertIn('{"ec2:VolumeSize": 200}', self.statement("StartWithSmallDisks"))
        self.assertNotIn("NotResource", PERMISSIONS)

    def test_the_tunnel_only_reaches_this_machine_and_this_person(self):
        self.assertIn('StringEquals: {"aws:ResourceTag/aws:cloudformation:stack-name": qwen-gpu}',
                      self.statement("Tunnel"))
        self.assertTrue(self.statement("TunnelKind").endswith("document/AWS-StartPortForwardingSession"))
        self.assertEqual(PERMISSIONS.count(":document/"), 1)
        own = self.statement("OwnTunnel")
        for action in ("ssm:ResumeSession", "ssm:TerminateSession", "ssmmessages:OpenDataChannel"):
            self.assertIn(f"- {action}\n", own)
        self.assertIn('{"ssm:resourceTag/aws:ssmmessages:session-id": "${aws:userid}"}', own)

    def test_same_machine_sizes_as_the_template(self):
        sizes = re.search(r"AllowedValues: (\[g5.*?\])", TEXT).group(1)
        self.assertIn(f'"ec2:InstanceType": {sizes}', self.statement("StartOnlyTheseSizes"))


if __name__ == "__main__":
    unittest.main()
