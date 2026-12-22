"""The radio backend hooks: argument checks, exit codes and the contract.

The hooks in userspace/radio/ are what omdrop-core's root supervisor runs for
everything Broadcom-specific (docs/backend-contract.md in omdrop-core). They
source omdrop-broadcom.sh, the code omdrop-discoverable runs, so these tests
check the hook layer: which argv each accepts, that nothing reaches the
firmware before the checks pass, how each outcome maps to an exit code, and
that no hook writes a file core owns.

Nothing here runs as root or touches a radio. Each test copies the hooks
beside a copy of the library whose run directory, trace parameter, driver
check and root check are redirected into a temporary directory, with stub
Python helpers beside them and stub ip, dmesg, sleep, nmcli and systemctl
first on PATH.
"""
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
USERSPACE = ROOT / "userspace"
sys.path.insert(0, str(USERSPACE))
import awdl_schedule  # noqa: E402


_HELPER_BIN = None


def helper_binary():
    """The real omdrop-awdl-helper, built once: the hooks' decoders are part of what is tested."""
    global _HELPER_BIN
    if _HELPER_BIN is None:
        helper = USERSPACE / "helper"
        target = helper / "target"
        # An explicit target directory: CARGO_TARGET_DIR would otherwise leave a stale binary here.
        subprocess.run(["cargo", "build", "--release", "--locked", "--quiet",
                        "--manifest-path", str(helper / "Cargo.toml"),
                        "--target-dir", str(target)], check=True, timeout=600)
        _HELPER_BIN = target / "release" / "omdrop-awdl-helper"
    return _HELPER_BIN


# The hooks that need root; `probe` is the one that must not.
HOOKS = ("up", "identity", "tick", "peer-watch", "peers", "diag", "read", "trace")
# Run-directory files core owns (backend contract, "Run directory").
CORE_FILES = ("log", "until", "reason", "rx_proven", "rx_base", "supervisor",
              "supervisor.token", "start.lock", "pids", "announce")

# brcm_iovar.py: log every call and the process group it ran in; a GET answers
# with the bytes of get.<iovar> or fails, and records its --raw path and
# whether that file already existed (raw.log); a SET fails when its value
# matches the regex in reject.<iovar>.
IOVAR = r'''import os, re, sys
stub = os.environ["STUB"]
args = sys.argv[1:]
with open(os.path.join(stub, "iovar.log"), "a") as f:
    f.write(" ".join(args) + "\n")
with open(os.path.join(stub, "iovar.pgrp"), "a") as f:
    f.write(f"{os.getpgrp()}\n")
op, name = args[2], args[3]
if op == "get":
    raw = args[args.index("--raw") + 1]
    with open(os.path.join(stub, "raw.log"), "a") as f:
        f.write(f"{raw} {os.path.isfile(raw) and not os.path.islink(raw)}\n")
    src = os.path.join(stub, "get." + name)
    if not os.path.exists(src):
        sys.exit("get failed")
    open(raw, "wb").write(open(src, "rb").read())
    sys.exit(0)
reject = os.path.join(stub, "reject." + name)
if os.path.exists(reject) and re.search(open(reject).read().strip(), args[4]):
    sys.exit("BCME_BADLEN")
'''

# A Python helper that logs its argv and exits with the code in <name>.rc,
# printing <name>.out first if it exists.
HELPER = r'''import os, sys
stub = os.environ["STUB"]
name = os.path.basename(sys.argv[0])
with open(os.path.join(stub, name + ".log"), "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
with open(os.path.join(stub, name + ".pgrp"), "a") as f:
    f.write(f"{os.getpgrp()}\n")
out = os.path.join(stub, name + ".out")
if os.path.exists(out):
    sys.stdout.write(open(out).read())
rc = os.path.join(stub, name + ".rc")
sys.exit(int(open(rc).read()) if os.path.exists(rc) else 0)
'''

# ip: awdl0 exists while $STUB/awdl0 does, and has a link-local address while
# $STUB/linklocal does. Every `ip link set` is only logged. An absent awdl0 is
# reported as iproute2 reports it, which awdl-up needs before it treats it as gone.
NO_AWDL0 = r'''{ echo 'Device "awdl0" does not exist.' >&2; exit 1; }'''
IP = r'''#!/usr/bin/env bash
echo "ip $*" >> "$STUB/ip.log"
case "$*" in
  "link show awdl0")
    [[ -e $STUB/awdl0 ]] || ''' + NO_AWDL0 + r'''
    echo "9: awdl0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP" ;;
  "-6 addr show dev awdl0 scope link")
    [[ -e $STUB/linklocal ]] && echo "    inet6 fe80::1/64 scope link" ;;
esac
exit 0
'''

STUBS = {
    "ip": IP,
    # -C clears; otherwise print the completions the probe should count.
    "dmesg": '#!/usr/bin/env bash\n[[ ${1:-} == -C ]] && exit 0\ncat "$STUB/dmesg" 2>/dev/null\nexit 0\n',
    "sleep": "#!/usr/bin/env bash\nexit 0\n",
    "nmcli": '#!/usr/bin/env bash\necho "nmcli $*" >> "$STUB/nmcli.log"\n'
             '[[ $1 == -g ]] && cat "$STUB/nm_state" 2>/dev/null\nexit 0\n',
    "systemctl": "#!/usr/bin/env bash\nexit 0\n",
}

# brcm_iovar.py for awdl-up's `awdl-if create`: records its pid and process
# group, then lands its write 1.5 s later unless it was stopped first.
CREATE_SLOWLY = r'''import os, sys, time
stub = os.environ["STUB"]
if "awdl-if" in sys.argv:
    with open(os.path.join(stub, "create.tmp"), "w") as f:
        f.write(f"{os.getpid()} {os.getpgrp()}\n")
    os.replace(os.path.join(stub, "create.tmp"), os.path.join(stub, "create.started"))
    time.sleep(1.5)
    open(os.path.join(stub, "create.landed"), "w").close()
sys.exit(1)
'''

PY_HELPERS = ("awdl-airdrop-adv.py", "awdl-peer-watch.py", "mkpsf.py")

TRANSMITTING = "".join(
    f"brcmfmac: awdl txstatus ring_ifidx=1 tx_status=0x0000 seq={i}\n" for i in range(20))


def executable(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def associated(mhz):
    """`iw dev X link` for an interface associated on this frequency."""
    return f"Connected to c6:4f:d5:41:10:72 (on wlstub)\n\tSSID: lab\n\tfreq: {mhz}.0"


# `iw dev X link` mid-association; `iw dev X info` still names the scan's channel then.
ASSOCIATING = "Not connected."

class HookHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stub = self.root / "stub"
        self.stub.mkdir()
        self.run_dir = self.stub / "run"
        self.lib = self.root / "lib"
        (self.lib / "radio").mkdir(parents=True)
        for hook in HOOKS:
            shutil.copy2(USERSPACE / "radio" / hook, self.lib / "radio" / hook)
        # The library exactly as shipped, then the redirections a test needs.
        # Root and the driver cannot be stubbed on PATH, so they are stubbed here.
        (self.lib / "omdrop-broadcom.sh").write_text(
            (USERSPACE / "omdrop-broadcom.sh").read_text() + f'''
RUN={self.run_dir}
LOG=$RUN/log
TRACE={self.stub}/awdl_trace
SCHEDULE={self.stub}/schedule
SYSNET={self.stub}/sysnet
need_root(){{ :; }}
driver_loaded(){{ [[ -e {self.stub}/driver ]]; }}
''')
        executable(self.lib / "brcm_iovar.py", IOVAR)
        for name in PY_HELPERS:
            executable(self.lib / name, HELPER)
        executable(self.lib / "awdl-up", "#!/usr/bin/env python3\n" + HELPER)
        shutil.copy2(helper_binary(), self.lib / "omdrop-awdl-helper")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, text in STUBS.items():
            executable(self.bin / name, text)
        # A PSF body, as mkpsf.py prints one; the template is not SET without it.
        (self.stub / "mkpsf.py.out").write_text("aabbccdd\n")
        # The schedule awdl-up recorded for the existing awdl0; a window refuses one without it.
        (self.stub / "schedule").write_text("44 6 mirror\n")
        # awdl0's own address, so the hooks never read the host's interfaces.
        (self.stub / "sysnet" / "awdl0").mkdir(parents=True)
        (self.stub / "sysnet" / "awdl0" / "address").write_text("f6:d4:88:00:00:01\n")

    def hook(self, name, *args, hooks=None, umask=None):
        env = dict(os.environ, STUB=str(self.stub),
                   PATH=f"{self.bin}:{os.environ['PATH']}",
                   OMDROP_CONF=str(self.root / "conf"))
        # As core runs a hook: in a process group of its own. umask stands in
        # for whatever the caller of pkexec had.
        with subprocess.Popen([str((hooks or self.lib / "radio") / name), *args],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env=env, cwd="/", start_new_session=True,
                              preexec_fn=None if umask is None else (lambda: os.umask(umask))) as p:
            out, err = p.communicate(timeout=60)
        result = subprocess.CompletedProcess(p.args, p.returncode, out, err)
        result.pid = p.pid
        # Conformance: a hook never writes core's files, whatever it did.
        written = [f for f in CORE_FILES if (self.run_dir / f).exists()]
        self.assertEqual(written, [], f"{name} wrote core files: {result.stderr}")
        return result

    def log(self, name):
        path = self.stub / name
        return path.read_text() if path.exists() else ""

    def touched_firmware(self):
        return any(self.log(f) for f in ("iovar.log", "ip.log", "awdl-airdrop-adv.py.log",
                                         "awdl-peer-watch.py.log", "awdl-up.log"))


class ArgumentTests(HookHarness):
    def test_extra_arguments_are_refused_before_any_work(self):
        cases = [("up", "x"), ("identity", "x"), ("tick", "1", "x"), ("tick",),
                 ("peer-watch", "--iface", "wlan0"), ("peers", "--json"), ("diag", "5", "x"),
                 ("read", "awdl_stats", "64", "x"), ("trace", "on", "x")]
        for argv in cases:
            with self.subTest(argv=argv):
                result = self.hook(*argv)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("usage", result.stderr)
                self.assertFalse(self.touched_firmware(), result.stderr)

    def test_tick_refuses_a_sequence_that_is_not_canonical(self):
        marker = self.root / "executed"
        for value in ("", "0", "01", "-1", "1e3", "1" * 20, f"a[$(touch {marker})]"):
            with self.subTest(value=value):
                result = self.hook("tick", value)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("usage", result.stderr)
                self.assertFalse(marker.exists())
                self.assertFalse(self.touched_firmware())

    def test_diag_refuses_durations_bash_would_misread(self):
        marker = self.root / "executed"
        for value in ("601", "08", "010", "9" * 20, f"a[$(touch {marker})]", "-1"):
            with self.subTest(value=value):
                result = self.hook("diag", value)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("at most 600", result.stderr)
                self.assertFalse(marker.exists())
                self.assertFalse(self.touched_firmware())

    def test_read_refuses_iovars_outside_awdl(self):
        for name in ("wsec_key", "pmk", "sae_password", "awdl", "awdl_X", "../ver", ""):
            with self.subTest(name=name):
                result = self.hook("read", name)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(self.touched_firmware())

    def test_read_refuses_lengths_out_of_range(self):
        for length in ("8193", "09", "-1", "1e3"):
            with self.subTest(length=length):
                result = self.hook("read", "awdl_stats", length)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("up to 8192", result.stderr)
                self.assertFalse(self.touched_firmware())

    def test_trace_refuses_an_unknown_mode(self):
        (self.stub / "awdl_trace").write_text("0")
        result = self.hook("trace", "maybe")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual((self.stub / "awdl_trace").read_text(), "0")


@unittest.skipIf(os.geteuid() == 0, "checks the refusal an unprivileged caller gets")
class UnprivilegedTests(HookHarness):
    def test_every_hook_refuses_a_caller_that_is_not_root(self):
        # The shipped hooks and library, unmodified: the root check comes
        # before anything that could reach the radio.
        valid = {"read": ("awdl_stats", "512"), "diag": ("1",), "trace": ("status",), "tick": ("1",)}
        for hook in HOOKS:
            with self.subTest(hook=hook):
                result = self.hook(hook, *valid.get(hook, ()), hooks=USERSPACE / "radio")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("needs root", result.stderr)
                self.assertFalse(self.touched_firmware())


class UpTests(HookHarness):
    def interface(self, linklocal=True):
        (self.stub / "awdl0").touch()
        (self.stub / "driver").touch()
        if linklocal:
            (self.stub / "linklocal").touch()
        (self.stub / "awdl_trace").write_text("0")

    def test_no_driver_exits_4_and_says_so(self):
        result = self.hook("up")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("Wi-Fi driver is not loaded", result.stderr.splitlines()[-1])
        self.assertEqual(self.log("awdl-up.log"), "")

    def test_missing_interface_with_the_driver_loaded_is_rebuilt_once(self):
        (self.stub / "driver").touch()
        result = self.hook("up")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("could not be started", result.stderr.splitlines()[-1])
        self.assertEqual(self.log("awdl-up.log").count("\n"), 1)

    def test_a_driver_without_awdl_is_named_and_not_rebuilt(self):
        # Issue 51: the kernel's own brcmfmac is loaded, so no create can work.
        (self.stub / "driver").touch()
        say = "AirDrop's Wi-Fi driver is not built for the running kernel; rebuild it."
        executable(self.lib / "radio" / "probe", "#!/usr/bin/env bash\nprintf '%s\\n' "
                   + shlex.quote(json.dumps({"backend": "awdl", "hooks": 1, "hardware": True,
                                             "missing": [{"id": "radio", "say": say}]})))
        result = self.hook("up")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertTrue(result.stderr.splitlines()[-1].endswith(say), result.stderr)
        self.assertEqual(self.log("awdl-up.log"), "")

    def test_a_transmitting_radio_with_a_link_local_exits_0(self):
        self.interface()
        (self.stub / "dmesg").write_text(TRANSMITTING)
        result = self.hook("up")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("gate: probe 20 frames -> 20 completions", result.stderr)
        # Core appends each line to its log, keeping a timestamp it finds.
        for line in result.stderr.splitlines():
            self.assertRegex(line, r"^\d\d:\d\d:\d\dZ ")
        # The probe borrows awdl_trace and puts it back.
        self.assertEqual((self.stub / "awdl_trace").read_text(), "0")
        self.assertNotIn("set awdl ", self.log("iovar.log"))
        # A window's probe is its AirDrop announcement.
        self.assertEqual(self.log("awdl-airdrop-adv.py.log").split(),
                         "--iface awdl0 --count 20 --interval 0.02 --seq 9000".split())

    def test_the_boot_warmup_probes_without_announcing_anything(self):
        # No window is open at boot, so the warm-up's gate must not announce an
        # AirDrop service or this machine's name (review 1029, R1).
        self.interface()
        (self.stub / "dmesg").write_text(TRANSMITTING)
        shutil.copy2(USERSPACE / "awdl-warmup", self.lib / "awdl-warmup")
        env = dict(os.environ, STUB=str(self.stub), PATH=f"{self.bin}:{os.environ['PATH']}",
                   OMDROP_CONF=str(self.root / "conf"), AWDL_UP_LOCK=str(self.stub / "awdl-up.lock"))
        result = subprocess.run([str(self.lib / "awdl-warmup")], capture_output=True, text=True,
                                env=env, timeout=30, cwd="/")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gate: probe 20 frames -> 20 completions", result.stderr)
        self.assertEqual(self.log("awdl-airdrop-adv.py.log").split(),
                         "--iface awdl0 --count 20 --interval 0.02 --seq 9000 --neutral".split())

    def test_a_failed_probe_exits_3(self):
        self.interface()
        (self.stub / "awdl-airdrop-adv.py.rc").write_text("1")
        result = self.hook("up")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("did not answer a test", result.stderr.splitlines()[-1])

    def test_parked_with_a_template_loaded_still_retoggles(self):
        # A recreated awdl0 keeps the firmware's template; refusing the
        # retoggle then parked every first window after a resume.
        self.interface()
        (self.stub / "get.awdl_payload").write_bytes(b"\0" * 512)
        result = self.hook("up")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(self.log("iovar.log").count("set awdl 00000000"), 3)

    def test_parked_without_a_template_retoggles_then_exits_3(self):
        self.interface()
        result = self.hook("up")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("second attempt usually works", result.stderr.splitlines()[-1])
        # AWDL_GATE_ENABLES is unset: three awdl=0/1 cycles.
        self.assertEqual(self.log("iovar.log").count("set awdl 00000000"), 3)

    def test_no_link_local_after_the_gate_exits_4(self):
        self.interface(linklocal=False)
        (self.stub / "dmesg").write_text(TRANSMITTING)
        result = self.hook("up")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("no link-local 15 s after the gate", result.stderr.splitlines()[-1])

    def test_a_managed_awdl0_is_released_and_named_when_it_stays_managed(self):
        self.interface(linklocal=False)
        (self.stub / "dmesg").write_text(TRANSMITTING)
        (self.stub / "nm_state").write_text("100 (connected)\n")
        result = self.hook("up")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("nmcli general reload conf", self.log("nmcli.log"))
        self.assertIn("NetworkManager is managing it", result.stderr.splitlines()[-1])

    def test_the_schedule_is_checked_against_the_wifi_channel_before_the_gate(self):
        # awdl-up finds the schedule stale, removes awdl0, and cannot create it again.
        self.interface()
        (self.stub / "dmesg").write_text(TRANSMITTING)
        executable(self.lib / "awdl-up", '#!/usr/bin/env bash\necho "$*" >> "$STUB/awdl-up.log"\n'
                   '[[ ${1:-} == --rebuild-stale ]] && echo "12:00:00Z removing awdl0 to create it again"\n'
                   'rm -f "$STUB/awdl0"\n')
        result = self.hook("up")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(self.log("awdl-up.log").splitlines(), ["--rebuild-stale", ""])
        self.assertRegex(result.stderr, r"(?m)^\d\d:\d\d:\d\dZ awdl-up: removing awdl0 to create it again$")
        self.assertEqual(self.log("awdl-airdrop-adv.py.log"), "")
        self.assertNotIn("set awdl ", self.log("iovar.log"))

    def test_a_window_is_not_opened_when_the_schedule_check_fails_and_awdl0_remains(self):
        # awdl-up could not remove a stale awdl0, or could not check it at all.
        self.interface()
        (self.stub / "dmesg").write_text(TRANSMITTING)
        (self.stub / "awdl-up.rc").write_text("2")
        result = self.hook("up")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("needs restarting", result.stderr.splitlines()[-1])
        self.assertNotIn("set awdl ", self.log("iovar.log"))
        self.assertEqual(self.log("awdl-airdrop-adv.py.log"), "")

    def test_a_window_is_not_opened_on_an_awdl0_without_a_recorded_schedule(self):
        for record in (None, "incomplete\n"):
            with self.subTest(record=record):
                self.interface()
                (self.stub / "dmesg").write_text(TRANSMITTING)
                (self.stub / "schedule").unlink(missing_ok=True)
                if record:
                    (self.stub / "schedule").write_text(record)
                result = self.hook("up")
                self.assertEqual(result.returncode, 4, result.stderr)
                self.assertIn("needs restarting", result.stderr.splitlines()[-1])
                self.assertNotIn("set awdl ", self.log("iovar.log"))
                self.assertEqual(self.log("awdl-airdrop-adv.py.log"), "")


class IdentityAndTickTests(HookHarness):
    def test_identity_falls_back_to_the_bcm4388_header_form(self):
        # BCM4388 firmware 23.20.95 rejects bare TLVs and takes
        # le16(4) + le16(4 + len) + TLVs.
        (self.stub / "reject.awdl_afs_pload").write_text("^aabb")
        result = self.hook("identity")
        self.assertEqual(result.returncode, 0, result.stderr)
        writes = [l for l in self.log("iovar.log").splitlines() if "set awdl_afs_pload" in l]
        self.assertEqual([w.split()[-1] for w in writes], ["aabbccdd", "04000800aabbccdd"])
        self.assertIn("le16(4)+le16(4+len) header", result.stderr)

    def test_identity_exits_0_when_the_firmware_rejects_every_write(self):
        for name in ("awdl_election_metric", "awdl_payload", "awdl_afs_pload", "awdl_aftxmode"):
            (self.stub / f"reject.{name}").write_text(".")
        result = self.hook("identity")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SERVICE WRITE FAILED", result.stderr)
        self.assertIn("TEMPLATE WRITE FAILED", result.stderr)
        self.assertFalse((self.run_dir / "election.state").exists())

    def test_tick_exits_1_and_records_nothing_when_the_template_is_rejected(self):
        (self.stub / "reject.awdl_payload").write_text(".")
        result = self.hook("tick", "1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((self.run_dir / "election.state").exists())

    def test_tick_writes_no_template_when_mkpsf_fails(self):
        (self.stub / "mkpsf.py.out").unlink()
        (self.stub / "mkpsf.py.rc").write_text("1")
        result = self.hook("tick", "1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("TEMPLATE NOT BUILT", result.stderr)
        self.assertNotIn("set awdl_payload", self.log("iovar.log"))
        self.assertFalse((self.run_dir / "election.state").exists())

    def test_tick_records_an_accepted_template_then_does_nothing(self):
        first = self.hook("tick", "1")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue((self.run_dir / "election.state").exists())
        writes = self.log("iovar.log").count("set awdl_payload")
        again = self.hook("tick", "2")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.log("iovar.log").count("set awdl_payload"), writes)

    def test_tick_reasserts_a_link_that_lost_its_link_local(self):
        (self.stub / "awdl0").touch()
        result = self.hook("tick", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("re-asserting the link", result.stderr)
        self.assertIn("ip link set awdl0 up", self.log("ip.log"))
        (self.stub / "ip.log").unlink()
        (self.stub / "linklocal").touch()
        result = self.hook("tick", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("link set", self.log("ip.log"))


class ReadOnlyHookTests(HookHarness):
    def test_read_reaches_the_firmware_for_awdl_iovars(self):
        (self.stub / "get.awdl_peer_table").write_bytes(bytes(range(4)))
        result = self.hook("read", "awdl_peer_table", "64")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("get awdl_peer_table -l 64", self.log("iovar.log"))
        self.assertEqual(result.stdout.splitlines(), ["awdl_peer_table: 4 bytes", "  00 01 02 03"])

    def test_read_without_a_reply_exits_4(self):
        for name in ("ver", "cap", "awdl_stats"):
            with self.subTest(name=name):
                result = self.hook("read", name)
                self.assertEqual(result.returncode, 4, result.stderr)
                self.assertIn(f"get {name} -l 512", self.log("iovar.log"))

    def test_peers_prints_the_table_and_exits_with_its_status(self):
        (self.stub / "get.awdl_advertisers").write_bytes(b"\1" * 16)
        result = self.hook("peers")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"^advertisers\.\S* table_len=257  peers=0\n\Z")
        self.assertEqual(list(self.run_dir.glob("advertisers.*")), [])

    def test_peers_without_a_reply_exits_4(self):
        result = self.hook("peers")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("no reply", result.stderr)

    def test_diag_runs_with_a_valid_duration(self):
        result = self.hook("diag", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("opmode      unreadable", result.stdout)
        self.assertIn("over 0s", result.stdout)

    def test_trace_switches_the_parameter(self):
        (self.stub / "awdl_trace").write_text("0")
        for mode, value in (("on", "1"), ("status", "1"), ("off", "0"), ("", "0")):
            with self.subTest(mode=mode):
                result = self.hook("trace", *([mode] if mode else []))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"awdl_trace={value}\n")

    def test_trace_without_the_parameter_exits_4(self):
        result = self.hook("trace", "on")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("no awdl_trace parameter", result.stderr)


class PeerWatchTests(HookHarness):
    def test_peer_watch_becomes_the_watcher(self):
        (self.stub / "awdl-peer-watch.py.rc").write_text("7")
        result = self.hook("peer-watch")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(self.log("awdl-peer-watch.py.log"), "--iface awdl0 --only \n")


class RunDirTests(HookHarness):
    """Root writes in the run directory only once nobody else can.

    pkexec keeps the caller's umask, so a helper without its own made the
    directory 0777 and its files 0666 after `umask 000`, and such a directory
    lasts until reboot. Every hook that writes there repairs it first.
    """

    @staticmethod
    def mode(path):
        return stat.S_IMODE(os.lstat(path).st_mode)

    def test_a_writable_run_directory_is_repaired_before_use(self):
        victim = self.root / "victim"
        victim.write_text("precious\n")
        self.run_dir.mkdir()
        self.run_dir.chmod(0o777)
        state = self.run_dir / "election.state"
        state.write_text("x\n")
        state.chmod(0o666)
        kept = self.run_dir / "identity.state"
        kept.write_text("y\n")
        kept.chmod(0o644)
        # Links where root used to open files by name.
        for name in ("log", "pids", "payload.bin", "read.awdl_stats.bin"):
            (self.run_dir / name).symlink_to(victim)
        (self.stub / "get.awdl_stats").write_bytes(b"\1\2")
        result = self.hook("read", "awdl_stats", "512")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("repaired", result.stderr)
        self.assertEqual(self.mode(self.run_dir), 0o755)
        # Anyone could have rewritten it, so it goes rather than being trusted.
        self.assertFalse(state.exists())
        self.assertEqual(kept.read_text(), "y\n")
        self.assertEqual([p.name for p in self.run_dir.iterdir() if p.is_symlink()], [])
        self.assertEqual(victim.read_text(), "precious\n")

    def test_a_safe_run_directory_is_left_alone(self):
        self.run_dir.mkdir()
        self.run_dir.chmod(0o755)
        state = self.run_dir / "election.state"
        state.write_text("x\n")
        state.chmod(0o644)
        result = self.hook("peers")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertNotIn("repaired", result.stderr)
        self.assertEqual(state.read_text(), "x\n")

    def test_a_link_in_place_of_the_run_directory_is_not_followed(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.run_dir.symlink_to(elsewhere)
        result = self.hook("tick", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.run_dir.is_symlink())
        self.assertTrue((self.run_dir / "election.state").exists())
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_a_run_directory_that_cannot_be_made_safe_stops_the_hook(self):
        self.run_dir.write_text("not a directory\n")
        for argv in (("up",), ("identity",), ("tick", "1"), ("peer-watch",), ("peers",),
                     ("diag", "0"), ("read", "awdl_stats", "512")):
            with self.subTest(argv=argv):
                result = self.hook(*argv)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("could not be made one", result.stderr.splitlines()[-1])
                self.assertFalse(self.touched_firmware())
        self.assertEqual(self.run_dir.read_text(), "not a directory\n")

    def test_files_are_created_root_only_whatever_the_umask(self):
        result = self.hook("tick", "1", umask=0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.mode(self.run_dir), 0o755)
        self.assertEqual(self.mode(self.run_dir / "election.state"), 0o644)


class ReplyFileTests(HookHarness):
    """Every GET's reply goes to a file mktemp made, never to a fixed name."""

    def assert_fresh_replies(self, count):
        entries = [line.rsplit(" ", 1) for line in self.log("raw.log").splitlines()]
        self.assertEqual(len(entries), count, entries)
        paths = [path for path, _ in entries]
        self.assertEqual(len(set(paths)), len(paths), "a reply file name was reused")
        for path, existed in entries:
            # Created exclusively before brcm_iovar.py opened it, in the run
            # directory, and gone once its reader is done.
            self.assertEqual(existed, "True", path)
            self.assertEqual(Path(path).parent, self.run_dir)
            self.assertFalse(Path(path).exists(), f"{path} left behind")

    def test_read(self):
        (self.stub / "get.awdl_stats").write_bytes(b"\1\2")
        self.assertEqual(self.hook("read", "awdl_stats", "512").returncode, 0)
        self.assert_fresh_replies(1)

    def test_diag(self):
        result = self.hook("diag", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_fresh_replies(5)

    def test_tick(self):
        for seq in ("1", "2"):
            self.assertEqual(self.hook("tick", seq).returncode, 0)
        self.assert_fresh_replies(4)

    def test_identity_with_rssi_thresholds(self):
        conf = self.root / "conf"
        conf.mkdir()
        (conf / "rssi-sync-threshold").write_text("-60\n")
        (self.stub / "get.awdl_election_tree").write_bytes(bytes(42))
        result = self.hook("identity")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rssi thresholds -60 dBm", result.stderr)
        # The readback with bytes 7 and 9-11 patched to -60 (0xc4).
        patched = bytearray(42)
        for off in (7, 9, 10, 11):
            patched[off] = 0xC4
        self.assertIn(f"set awdl_election_tree {patched.hex()}", self.log("iovar.log"))
        # The RSSI readback, then the election tree and opmode for the template.
        self.assert_fresh_replies(3)


class ProcessGroupTests(HookHarness):
    """Core cancels a hook by signalling its process group; nothing may leave it."""

    def test_firmware_calls_stay_in_the_hooks_group(self):
        (self.stub / "get.awdl_stats").write_bytes(b"\1\2")
        result = self.hook("read", "awdl_stats", "512")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.log("iovar.pgrp").split()), {str(result.pid)})

    def test_rebuilding_awdl0_stays_in_the_hooks_group(self):
        (self.stub / "driver").touch()
        result = self.hook("up")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(self.log("awdl-up.pgrp").split(), [str(result.pid)])

    def test_every_nested_timeout_keeps_the_callers_group(self):
        scripts = [USERSPACE / "omdrop-broadcom.sh", USERSPACE / "omdrop-discoverable",
                   USERSPACE / "awdl-up", *sorted((USERSPACE / "radio").iterdir())]
        for path in scripts:
            for n, line in enumerate(path.read_text().splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                with self.subTest(at=f"{path.name}:{n}"):
                    self.assertIsNone(re.search(r"\btimeout\s+(?!--foreground\b)[-\d]", line), line)

    def test_a_cancelled_rebuild_leaves_nothing_running(self):
        # The real awdl-up, run by the `up` hook as core runs it: only its root
        # check and the NetworkManager files it may write are redirected.
        awdl_up = (USERSPACE / "awdl-up").read_text()
        for old, new in (("[[ $EUID -eq 0 ]]", "true"),
                         ("NMCONF_VENDOR=/usr/lib/NetworkManager/conf.d/", f"NMCONF_VENDOR={self.stub}/vendor-"),
                         ("NMCONF=/etc/NetworkManager/conf.d/", f"NMCONF={self.stub}/")):
            self.assertIn(old, awdl_up)
            awdl_up = awdl_up.replace(old, new)
        executable(self.lib / "awdl-up", awdl_up)
        executable(self.lib / "brcm_iovar.py", CREATE_SLOWLY)
        shutil.copy(USERSPACE / "awdl_schedule.py", self.lib / "awdl_schedule.py")
        executable(self.bin / "iw", f"#!/usr/bin/env bash\nprintf '%s\\n' '{associated(5220)}'\n")
        (self.stub / "driver").touch()
        env = dict(os.environ, STUB=str(self.stub), PATH=f"{self.bin}:{os.environ['PATH']}",
                   OMDROP_CONF=str(self.root / "conf"), AWDL_STA="wlstub",
                   AWDL_UP_LOCK=str(self.stub / "awdl-up.lock"),
                   AWDL_CREATE_LOCK=str(self.stub / "awdl-up.create.lock"),
                   AWDL_SCHEDULE_FILE=str(self.stub / "schedule"))
        hook = subprocess.Popen([str(self.lib / "radio" / "up")], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env, cwd="/", start_new_session=True)
        self.addCleanup(hook.wait)
        started = self.stub / "create.started"
        deadline = time.monotonic() + 30
        while not started.exists():
            self.assertIsNone(hook.poll(), "the hook ended before awdl-up created the interface")
            self.assertLess(time.monotonic(), deadline, "awdl-up never reached the create")
            time.sleep(0.05)
        helper, group = map(int, started.read_text().split())
        self.addCleanup(self.kill_helper, helper)
        # As core cancels a hook: TERM to its process group, then KILL.
        os.killpg(hook.pid, signal.SIGTERM)
        time.sleep(0.2)
        try:
            os.killpg(hook.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        hook.wait(timeout=10)
        time.sleep(2)
        self.assertFalse((self.stub / "create.landed").exists(),
                         "the interface create landed after the hook was cancelled")
        self.assertEqual(group, hook.pid, "the firmware helper ran outside the hook's group")
        self.assertFalse(self.helper_running(helper), "the firmware helper outlived the hook")

    def helper_running(self, pid):
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return False
        return state != "Z" and str(self.lib / "brcm_iovar.py").encode() in cmdline

    def kill_helper(self, pid):
        if self.helper_running(pid):
            os.kill(pid, signal.SIGKILL)


# The stale-brcmutil case, not a model of kmod: `-r` removes only the module
# it is named, and only when nothing holds it. Loading brcmfmac fails while the
# stock brcmutil (marked `stock`) is resident, as the DKMS brcmfmac does on the
# missing CONFIG_BRCMDBG exports (issue 51).
MODPROBE = r'''#!/usr/bin/env bash
echo "modprobe $*" >> "$STUB/modprobe.log"
sys=$STUB/sys/module
if [[ $1 == -r ]]; then
  [[ -d $sys/$2 ]] || exit 0
  [[ -z $(ls -A "$sys/$2/holders") ]] || exit 1
  rm -rf "${sys:?}/$2"
  rm -f "$sys"/*/holders/"$2"
  exit 0
fi
[[ $1 == brcmfmac ]] || exit 1
[[ -e $sys/brcmutil/stock ]] && { echo "Unknown symbol brcmu_dbg_hex_dump" >&2; exit 1; }
mkdir -p "$sys/brcmutil/holders" "$sys/brcmfmac/holders"
touch "$sys/brcmutil/holders/brcmfmac"
'''


# brcm_iovar.py as awdl-up runs it (python3 PATH): records each call, makes awdl0 on a create and
# removes it on a destroy unless $FAIL_DESTROY is set,
# fails a SET of the iovar named in $FAIL_SET, SIGKILLs awdl-up (its grandparent, under
# timeout) at a SET of the iovar named in $KILL_SET, and at a SET of the iovar named in
# $UNSTAGE_SET removes awdl-up's staged schedule record so that committing it fails.
RECORD_IOVAR = r'''import os, sys
stub = os.environ["STUB"]
with open(os.path.join(stub, "iovar.log"), "a") as log:
    log.write("iovar " + " ".join(sys.argv[1:]) + "\n")
if sys.argv[-2:] == ["awdl-if", "create"]:
    open(os.path.join(stub, "awdl0.up"), "w").close()
if sys.argv[-2:] == ["awdl-if", "destroy"]:
    if os.environ.get("FAIL_DESTROY"):
        sys.exit(1)
    if os.path.exists(os.path.join(stub, "awdl0.up")):
        os.remove(os.path.join(stub, "awdl0.up"))
if "set" in sys.argv and os.environ.get("FAIL_SET") in sys.argv:
    sys.exit(1)
if "set" in sys.argv and os.environ.get("KILL_SET") in sys.argv:
    import signal
    awdl_up = int(open(f"/proc/{os.getppid()}/stat").read().rsplit(")", 1)[1].split()[1])
    os.kill(awdl_up, signal.SIGKILL)
    os.kill(os.getppid(), signal.SIGKILL)
    sys.exit(1)
if "set" in sys.argv and os.environ.get("UNSTAGE_SET") in sys.argv:
    import glob
    for staged in glob.glob(os.environ["AWDL_SCHEDULE_FILE"] + ".??????"):
        os.remove(staged)
'''


class ReloadTests(unittest.TestCase):
    """`awdl-up --reload` swaps in the patched driver without a reboot."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stub = self.root / "stub"
        self.sys = self.stub / "sys" / "module"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        executable(self.bin / "modprobe", MODPROBE)
        executable(self.bin / "sleep", "#!/usr/bin/env bash\nexit 0\n")
        # awdl-up reloads NetworkManager's configuration when awdl0 is absent or managed: never the host's.
        executable(self.bin / "nmcli", "#!/usr/bin/env bash\nexit 0\n")
        executable(self.bin / "systemctl", "#!/usr/bin/env bash\nexit 0\n")
        # No Wi-Fi interface ever appears, so a successful load ends at exit 4.
        executable(self.bin / "ip", "#!/usr/bin/env bash\n" + NO_AWDL0 + "\n")
        # The Wi-Fi interface is associated on channel 44.
        executable(self.bin / "iw", f"#!/usr/bin/env bash\nprintf '%s\\n' '{associated(5220)}'\n")
        awdl_up = (USERSPACE / "awdl-up").read_text()
        for old, new in (("[[ $EUID -eq 0 ]]", "true"),
                         ("NMCONF_VENDOR=/usr/lib/NetworkManager/conf.d/", f"NMCONF_VENDOR={self.stub}/vendor-"),
                         ("NMCONF=/etc/NetworkManager/conf.d/", f"NMCONF={self.stub}/"),
                         ("SYSMOD=/sys/module", f"SYSMOD={self.sys}")):
            self.assertIn(old, awdl_up)
            awdl_up = awdl_up.replace(old, new)
        self.awdl_up = self.root / "awdl-up"
        executable(self.awdl_up, awdl_up)
        shutil.copy(USERSPACE / "awdl_schedule.py", self.root / "awdl_schedule.py")
        # The stock modules a boot loaded, before the DKMS ones were installed.
        for mod, holders in (("brcmutil", ["brcmfmac"]), ("brcmfmac", ["brcmfmac_wcc"]),
                             ("brcmfmac_wcc", [])):
            (self.sys / mod / "holders").mkdir(parents=True)
            for holder in holders:
                (self.sys / mod / "holders" / holder).touch()
        (self.sys / "brcmutil" / "stock").touch()

    def reload(self, *args, **extra_env):
        env = dict(os.environ, STUB=str(self.stub), PATH=f"{self.bin}:{os.environ['PATH']}",
                   OMDROP_CONF=str(self.root / "conf"), AWDL_STA="wlstub", AWDL_WAIT_STA="0",
                   AWDL_WAIT_CHAN="0", AWDL_UP_LOCK=str(self.stub / "awdl-up.lock"),
                   AWDL_CREATE_LOCK=str(self.stub / "create.lock"), AWDL_SCHEDULE_FILE=str(self.stub / "schedule"),
                   AWDL_READBACK=str(self.stub / "readback"))
        env.update(extra_env)
        return subprocess.run([str(self.awdl_up), *(args or ("--reload",))], capture_output=True,
                              text=True, env=env, timeout=10, cwd="/")

    def wifi_reports(self, *channels):
        """`iw` answers with these channel lines in turn, repeating the last."""
        script = "\n".join(f"'{c}'" for c in channels)
        executable(self.bin / "iw", f"""#!/usr/bin/env bash
answers=({script})
n=$(cat "$STUB/iw.n" 2>/dev/null || echo 0); echo $((n + 1)) > "$STUB/iw.n"
(( n < ${{#answers[@]}} )) || n=$((${{#answers[@]}} - 1))
printf '%s\\n' "${{answers[$n]}}"
""")

    def wifi_up_without_awdl0(self):
        """The Wi-Fi interface exists on its permanent MAC and awdl0 does not; record any create."""
        executable(self.bin / "ip", '#!/usr/bin/env bash\n[[ " $* " == *" awdl0 "* ]] && ' + NO_AWDL0 + '\nexit 0\n')
        executable(self.root / "brcm_iovar.py", RECORD_IOVAR)

    def radio_changes(self):
        """The recorded iovar calls that create an interface or SET anything; GETs are reads."""
        log = self.stub / "iovar.log"
        calls = log.read_text().splitlines() if log.exists() else []
        return [c for c in calls if " awdl-if " in f"{c} " or " set " in f"{c} "]

    def test_a_create_never_reaches_an_nmcli_or_systemctl_outside_the_harness(self):
        outside = self.root / "outside"
        outside.mkdir()
        for name in ("nmcli", "systemctl"):
            executable(outside / name, f'#!/usr/bin/env bash\necho {name} >> "{self.root}/outside-calls"\nexit 0\n')
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        result = self.reload("create", PATH=f"{self.bin}:{outside}:{os.environ['PATH']}")
        self.assertIn("schedule set", result.stdout, result.stdout + result.stderr)
        self.assertFalse((self.root / "outside-calls").exists())

    def test_the_stock_brcmutil_is_replaced_with_the_driver(self):
        result = self.reload()
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("brcmfmac reloaded", result.stdout)
        self.assertTrue((self.sys / "brcmfmac").is_dir())
        self.assertFalse((self.sys / "brcmutil" / "stock").exists())

    def test_a_second_awdl_up_waits_for_the_first(self):
        # awdl0.service and awdl-warmup.service both run awdl-up at boot.
        lock = self.stub / "awdl-up.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(["flock", str(lock), "sleep", "1.5"])
        self.addCleanup(holder.wait)
        deadline = time.monotonic() + 5
        while not subprocess.run(["flock", "-n", str(lock), "true"]).returncode:
            self.assertLess(time.monotonic(), deadline, "the holder never took the lock")
            time.sleep(0.05)
        started = time.monotonic()
        result = self.reload()
        self.assertGreaterEqual(time.monotonic() - started, 1.0, result.stdout + result.stderr)
        self.assertIn("brcmfmac reloaded", result.stdout)

    RECORD = "44 149 dense\n"

    def recorded(self):
        """The schedule record before the run: what an earlier awdl-up left for the awdl0 then present."""
        self.stub.mkdir(parents=True, exist_ok=True)
        (self.stub / "schedule").write_text(self.RECORD)

    def assert_record_kept(self):
        self.assertEqual((self.stub / "schedule").read_text(), self.RECORD)

    def assert_record_cleared(self):
        self.assertFalse((self.stub / "schedule").exists())
        self.assert_advertiser_refuses()

    def test_a_second_brcmutil_user_stops_the_reload_before_the_unload(self):
        self.recorded()
        (self.sys / "brcmutil" / "holders" / "brcmsmac").touch()
        result = self.reload()
        self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
        self.assertIn("brcmutil is also used by brcmsmac", result.stdout)
        self.assertFalse((self.stub / "modprobe.log").exists())
        self.assertTrue((self.sys / "brcmfmac").is_dir())
        self.assert_record_kept()

    def test_a_schedule_that_never_visits_the_wifi_channel_stops_the_reload_before_the_unload(self):
        self.recorded()
        conf = self.root / "conf"
        conf.mkdir()
        (conf / "peer-chan").write_text("149\n")
        result = self.reload()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("never visits the Wi-Fi channel 44", result.stdout)
        self.assertFalse((self.stub / "modprobe.log").exists())
        self.assertTrue((self.sys / "brcmutil" / "stock").exists())
        self.assert_record_kept()

    def test_a_reload_with_no_readable_wifi_channel_stops_before_the_unload(self):
        for answer in ("", "Connected to c6:4f:d5:41:10:72 (on wlstub)\n\tfreq: abc", ASSOCIATING):
            with self.subTest(answer=answer):
                self.wifi_reports(answer)
                result = self.reload()
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("reports no current channel", result.stdout)
                self.assertFalse((self.stub / "modprobe.log").exists())

    def test_a_driver_unload_that_fails_keeps_the_record(self):
        self.recorded()
        # Something else holds brcmfmac, so it stays loaded and so does the awdl0 the record describes.
        (self.sys / "brcmfmac" / "holders" / "other").touch()
        result = self.reload()
        self.assertIn("modprobe -r brcmfmac failed", result.stdout, result.stdout + result.stderr)
        self.assertTrue((self.sys / "brcmfmac").is_dir())
        self.assert_record_kept()

    def test_an_unloaded_driver_takes_the_record_with_it_whatever_follows(self):
        load_fails = MODPROBE.replace("sys=$STUB/sys/module\n", "sys=$STUB/sys/module\n[[ $1 == -r ]] || exit 1\n")
        for name, setup, rc in (("no Wi-Fi interface comes back", lambda: None, 4),
                                ("the new driver does not load",
                                 lambda: executable(self.bin / "modprobe", load_fails), 1)):
            with self.subTest(name):
                self.setUp()
                self.recorded()
                setup()
                result = self.reload()
                self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
                self.assertIn("unloading brcmfmac", result.stdout)
                self.assert_record_cleared()

    def record_cannot_be_removed(self):
        """`rm` fails on the schedule record and works on everything else."""
        executable(self.bin / "rm", '#!/usr/bin/env bash\nfor a; do [[ $a == */schedule ]] && exit 1; done\n'
                                    f'exec {shutil.which("rm")} "$@"\n')

    def test_awdl0_that_cannot_be_looked_up_keeps_the_record_and_is_not_created(self):
        self.recorded()
        executable(self.root / "brcm_iovar.py", RECORD_IOVAR)
        executable(self.bin / "ip", '#!/usr/bin/env bash\n[[ " $* " == *" awdl0 "* ]] && '
                                    "{ echo 'Error: failed to read netlink reply' >&2; exit 1; }\nexit 0\n")
        result = self.reload("create")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("could not tell whether awdl0 exists", result.stdout)
        self.assertEqual(self.radio_changes(), [])
        self.assert_record_kept()

    def test_a_record_that_cannot_be_cleared_stops_the_create(self):
        self.recorded()
        self.wifi_up_without_awdl0()
        self.record_cannot_be_removed()
        result = self.reload("create")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("could not be cleared", result.stdout)
        self.assertIn("not creating awdl0", result.stdout)
        self.assertEqual(self.radio_changes(), [])

    def test_a_record_that_cannot_be_cleared_after_the_unload_still_gets_wifi_back(self):
        self.recorded()
        self.wifi_up_without_awdl0()
        self.record_cannot_be_removed()
        result = self.reload()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("could not be cleared", result.stdout)
        self.assertEqual((self.stub / "modprobe.log").read_text().splitlines()[-1], "modprobe brcmfmac")
        self.assertIn("wlstub back", result.stdout)
        self.assertIn("Wi-Fi is back", result.stdout)
        self.assertEqual(self.radio_changes(), [])

    def test_wifi_back_on_a_channel_the_sequence_never_visits_creates_no_awdl0(self):
        self.recorded()
        self.wifi_up_without_awdl0()
        # Checked on 44 before the unload; the link comes back on 165, which no master can schedule.
        self.wifi_reports(associated(5220), associated(5825))
        result = self.reload()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("brcmfmac reloaded", result.stdout)
        self.assertIn("never visits the Wi-Fi channel 165", result.stdout)
        self.assertEqual(self.radio_changes(), [])
        self.assert_record_cleared()

    def test_a_fresh_create_with_an_unsafe_schedule_writes_nothing(self):
        self.recorded()
        self.wifi_up_without_awdl0()
        conf = self.root / "conf"
        conf.mkdir()
        (conf / "peer-chan").write_text("149\n")
        result = self.reload("create")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("never visits the Wi-Fi channel 44", result.stdout)
        self.assertEqual(self.radio_changes(), [])
        self.assertFalse((self.stub / "modprobe.log").exists())
        # No awdl0 exists, so a record from one that did describes nothing.
        self.assert_record_cleared()

    def test_a_channel_change_while_awdl0_is_created_removes_it_unconfigured(self):
        self.recorded()
        self.awdl0_appears_on_create()
        # 44 while waiting and at the check before the create; 165, which no master can schedule, by the time the schedule is written.
        self.wifi_reports(associated(5220), associated(5220), associated(5825))
        result = self.reload("create")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("never visits the Wi-Fi channel 165", result.stdout)
        calls = (self.stub / "iovar.log").read_text()
        self.assertIn("awdl-if create", calls)
        self.assertIn("awdl-if destroy", calls)
        self.assertNotIn("awdl_chan_seq", calls)
        self.assert_record_cleared()

    def test_wifi_on_44_with_master_44_and_peer_149_configured_keeps_the_off_slots(self):
        for written, want_shape in (("149\n", "mac6g"), ("149 \n", "mac6g"), (" 149\t\n", "mac6g"), (" 44 \n", "mac6g44")):
            with self.subTest(written=written):
                self.awdl0_appears_on_create()
                (self.stub / "awdl0.up").unlink(missing_ok=True)
                (self.stub / "schedule").unlink(missing_ok=True)
                conf = self.root / "conf"
                conf.mkdir(parents=True, exist_ok=True)
                (conf / "master-chan").write_text("44\n")
                (conf / "peer-chan").write_text(written)
                self.wifi_reports(associated(5220))
                result = self.reload("create")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((self.stub / "schedule").read_text().split(), [written.strip(), "44", want_shape])

    def test_a_roam_from_1_to_44_between_the_checks_still_gets_the_44_default(self):
        self.recorded()
        self.awdl0_appears_on_create()
        # 1 while waiting and at the check before the create; 44 by the time the schedule is written.
        self.wifi_reports(associated(2412), associated(2412), associated(5220))
        result = self.reload("create")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.stub / "schedule").read_text().strip(), "44 149 mac6g44")

    def test_an_existing_awdl0_whose_schedule_is_refused_keeps_its_record(self):
        self.recorded()
        self.awdl0_appears_on_create()
        (self.stub / "awdl0.up").touch()
        # 165, which no master can schedule.
        self.wifi_reports(associated(5825))
        result = self.reload("create")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("schedule NOT re-applied", result.stdout)
        self.assertEqual(self.radio_changes(), [])
        self.assert_record_kept()

    def test_a_create_waits_for_the_association_not_the_scan_channel(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        conf = self.root / "conf"
        conf.mkdir()
        (conf / "chan-shape").write_text("mirror\n")
        # Associating, then up on 2.4 GHz channel 6, which `mirror` visits as the master channel.
        self.wifi_reports(ASSOCIATING, ASSOCIATING, associated(2437))
        result = self.reload("create", AWDL_WAIT_CHAN="5")
        self.assertNotIn("schedule refused", result.stdout, result.stdout + result.stderr)
        self.assertIn("schedule set (mirror", result.stdout)

    def created_schedule(self, mhz, master_conf=None, shape="mirror", peer_conf=None):
        """Create awdl0 with Wi-Fi associated on `mhz`; the chan_seq and sync_params master written.

        `shape=None` leaves chan-shape unset, as a fresh install does."""
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        conf = self.root / "conf"
        conf.mkdir()
        if shape:
            (conf / "chan-shape").write_text(f"{shape}\n")
        if master_conf:
            (conf / "master-chan").write_text(f"{master_conf}\n")
        if peer_conf:
            (conf / "peer-chan").write_text(f"{peer_conf}\n")
        self.wifi_reports(associated(mhz))
        result = self.reload("create")
        self.assertIn(f"schedule set ({shape or 'dense'}", result.stdout, result.stdout + result.stderr)
        sets = {c.split()[4]: c.split()[5] for c in (self.stub / "iovar.log").read_text().splitlines()
                if c.split()[3:4] == ["set"]}
        return sets["awdl_chan_seq"], int(sets["awdl_sync_params"][12:14], 16), (self.stub / "schedule").read_text().strip()

    def test_5ghz_wifi_without_a_configured_master_runs_master_149(self):
        seq, sync_master, applied = self.created_schedule(5220)
        self.assertEqual(seq, awdl_schedule.firmware_chanseq(awdl_schedule.slots_for(44, 149, "mirror")).hex())
        self.assertEqual((sync_master, applied), (149, "44 149 mirror"))

    def test_2_4ghz_wifi_without_a_configured_master_keeps_master_6(self):
        seq, sync_master, applied = self.created_schedule(2437)
        self.assertEqual(seq, awdl_schedule.firmware_chanseq(awdl_schedule.slots_for(44, 6, "mirror")).hex())
        self.assertEqual((sync_master, applied), (6, "44 6 mirror"))

    def test_a_configured_master_wins_over_the_wifi_band(self):
        seq, sync_master, applied = self.created_schedule(5220, master_conf=6)
        self.assertEqual(seq, awdl_schedule.firmware_chanseq(awdl_schedule.slots_for(44, 6, "mirror")).hex())
        self.assertEqual((sync_master, applied), (6, "44 6 mirror"))

    def test_a_master_that_cannot_be_chosen_refuses_rather_than_falling_back_to_6(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.wifi_up_without_awdl0()
        planner = self.root / "awdl_schedule.py"
        planner.write_text("import sys\nif sys.argv[1:2] == ['master']: sys.exit(1)\n" + planner.read_text())
        self.wifi_reports(associated(5220))
        result = self.reload("create")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("no master channel could be chosen", result.stdout)
        self.assertEqual(self.radio_changes(), [])

    def test_wifi_on_channel_1_with_nothing_configured_gets_a_schedule_that_visits_it(self):
        seq, sync_master, applied = self.created_schedule(2412, shape=None)
        self.assertEqual(seq, awdl_schedule.firmware_chanseq(awdl_schedule.slots_for(1, 6, "dense")).hex())
        self.assertEqual((sync_master, applied), (6, "1 6 dense"))

    def test_wifi_on_channel_11_without_a_configured_peer_takes_the_peer_slots(self):
        seq, sync_master, applied = self.created_schedule(2462)
        self.assertEqual(seq, awdl_schedule.firmware_chanseq(awdl_schedule.slots_for(11, 6, "mirror")).hex())
        self.assertEqual((sync_master, applied), (6, "11 6 mirror"))

    def test_a_master_configured_on_wifi_channel_1_keeps_the_peer_slots_on_44(self):
        seq, sync_master, applied = self.created_schedule(2412, master_conf=1, shape=None)
        self.assertEqual(seq, awdl_schedule.firmware_chanseq(awdl_schedule.slots_for(44, 1, "dense")).hex())
        self.assertEqual((sync_master, applied), (1, "44 1 dense"))

    def test_a_peer_configured_on_the_wifi_channel_is_used_as_written(self):
        seq, sync_master, applied = self.created_schedule(2412, peer_conf=1)
        self.assertEqual(seq, awdl_schedule.firmware_chanseq(awdl_schedule.slots_for(1, 6, "mirror")).hex())
        self.assertEqual((sync_master, applied), (6, "1 6 mirror"))

    def refused_before_the_unload(self, mhz):
        self.wifi_reports(associated(mhz))
        result = self.reload()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("schedule refused", result.stdout)
        self.assertFalse((self.stub / "modprobe.log").exists())
        self.assertTrue((self.sys / "brcmutil" / "stock").exists())

    def test_a_peer_chan_that_is_empty_or_not_a_number_stops_the_reload_before_the_unload(self):
        conf = self.root / "conf"
        conf.mkdir()
        # Wi-Fi is on 44 and then on 1: neither may fall back to a default.
        for mhz in (5220, 2412):
            for written in ("", "\n", "   \n", "auto\n"):
                with self.subTest(mhz=mhz, written=written):
                    (conf / "peer-chan").write_text(written)
                    self.refused_before_the_unload(mhz)

    def test_a_peer_chan_that_cannot_be_read_stops_the_reload_before_the_unload(self):
        (self.root / "conf" / "peer-chan").mkdir(parents=True)
        for mhz in (5220, 2412):
            with self.subTest(mhz=mhz):
                self.refused_before_the_unload(mhz)

    def test_a_peer_chan_read_that_fails_after_printing_a_channel_stops_the_reload_before_the_unload(self):
        conf = self.root / "conf"
        conf.mkdir()
        (conf / "peer-chan").write_text("44\n")
        executable(self.bin / "cat", '#!/usr/bin/env bash\n[[ ${1:-} == */peer-chan ]] && { echo 44; exit 1; }\n'
                                     f'exec {shutil.which("cat")} "$@"\n')
        self.refused_before_the_unload(5220)

    def test_a_configured_peer_wins_over_the_wifi_channel(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.wifi_up_without_awdl0()
        conf = self.root / "conf"
        conf.mkdir()
        (conf / "peer-chan").write_text("44\n")
        self.wifi_reports(associated(2412))
        result = self.reload("create")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("never visits the Wi-Fi channel 1", result.stdout)
        self.assertEqual(self.radio_changes(), [])

    def test_a_reload_on_wifi_channel_1_is_not_refused_before_the_unload(self):
        self.wifi_reports(associated(2412))
        result = self.reload()
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("brcmfmac reloaded", result.stdout)

    def test_wifi_back_on_channel_1_after_a_reload_gets_awdl0_on_a_schedule_that_visits_it(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        # Checked on 44 before the unload; the link comes back on channel 1.
        self.wifi_reports(associated(5220), associated(2412))
        result = self.reload()
        self.assertIn("schedule set (dense, peer 1, master 6)", result.stdout, result.stdout + result.stderr)
        self.assertEqual((self.stub / "schedule").read_text().strip(), "1 6 dense")

    def test_a_move_to_channel_1_while_awdl0_is_created_is_written_for_that_channel(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        # 44 while waiting and at the check before the create; channel 1 by the time the schedule is written.
        self.wifi_reports(associated(5220), associated(5220), associated(2412))
        result = self.reload("create")
        self.assertIn("schedule set (dense, peer 1, master 6)", result.stdout, result.stdout + result.stderr)
        self.assertEqual((self.stub / "schedule").read_text().strip(), "1 6 dense")

    def test_a_peer_that_cannot_be_chosen_refuses_rather_than_falling_back_to_44(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.wifi_up_without_awdl0()
        planner = self.root / "awdl_schedule.py"
        planner.write_text("import sys\nif sys.argv[1:2] == ['peer']: sys.exit(1)\n" + planner.read_text())
        self.wifi_reports(associated(2412))
        result = self.reload("create")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("no peer channel could be chosen", result.stdout)
        self.assertEqual(self.radio_changes(), [])

    def test_a_schedule_that_cannot_be_recorded_is_never_written(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        result = self.reload("create", AWDL_SCHEDULE_FILE=str(self.stub / "absent-dir" / "schedule"))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("could not be recorded", result.stdout)
        self.assertNotIn("ready:", result.stdout)
        calls = (self.stub / "iovar.log").read_text()
        self.assertIn("awdl-if destroy", calls)
        for name in ("set awdl ", "awdl_chan_seq", "awdl_sync_params"):
            self.assertNotIn(name, calls)

    def test_a_partly_written_schedule_leaves_a_record_the_advertiser_refuses(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        (self.stub / "schedule").write_text("44 6 mirror\n")
        result = self.reload("create", FAIL_SET="awdl_sync_params")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assert_advertiser_refuses()

    def test_awdl_up_killed_between_schedule_writes_leaves_a_record_the_advertiser_refuses(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        (self.stub / "schedule").write_text("44 6 mirror\n")
        self.wifi_reports(associated(5220))
        result = self.reload("create", KILL_SET="awdl_sync_params")
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stdout + result.stderr)
        self.assertIn("set awdl_chan_seq", (self.stub / "iovar.log").read_text())
        self.assertEqual((self.stub / "schedule").read_text().strip(), "incomplete")
        self.assert_advertiser_refuses()

    def test_a_schedule_written_but_not_recorded_fails_and_stays_incomplete(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        (self.stub / "schedule").write_text("44 6 mirror\n")
        self.wifi_reports(associated(5220))
        result = self.reload("create", UNSTAGE_SET="awdl_presencemode")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("set awdl_presencemode", (self.stub / "iovar.log").read_text())
        self.assertNotIn("ready:", result.stdout)
        self.assertEqual((self.stub / "schedule").read_text().strip(), "incomplete")
        self.assert_advertiser_refuses()

    def assert_advertiser_refuses(self):
        psf = subprocess.run([sys.executable, "-c", "import mkpsf; mkpsf.chanseq()"], capture_output=True, text=True,
                             env=dict(os.environ, AWDL_SCHEDULE_FILE=str(self.stub / "schedule"),
                                      OMDROP_CONF=str(self.root / "conf"), PYTHONPATH=str(USERSPACE),
                                      OMDROP_AWDL_IFACE="lo", OMDROP_INFRA_IFACE="lo",
                                      OMDROP_AWDL_HOST="test-host"))
        self.assertNotEqual(psf.returncode, 0)
        self.assertIn("schedule is unknown", psf.stderr)

    def reapplied(self, **extra_env):
        """awdl-up on an awdl0 that exists, idle, with no template: the path that re-applies the schedule."""
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        (self.stub / "awdl0.up").touch()
        (self.stub / "schedule").write_text("44 6 mirror\n")
        self.wifi_reports(associated(5220))
        return self.reload("create", **extra_env)

    def test_an_existing_awdl0_whose_schedule_cannot_be_recorded_fails_and_keeps_its_record(self):
        (self.stub / "locked").mkdir(parents=True)
        result = self.reapplied(AWDL_SCHEDULE_FILE=str(self.stub / "locked" / "absent" / "schedule"))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("schedule NOT re-applied", result.stdout)
        self.assertEqual(self.radio_changes(), [])
        self.assertEqual((self.stub / "schedule").read_text(), "44 6 mirror\n")

    def test_an_existing_awdl0_whose_schedule_write_fails_fails_and_is_not_advertised(self):
        result = self.reapplied(FAIL_SET="awdl_chan_seq")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("schedule NOT re-applied", result.stdout)
        self.assertEqual((self.stub / "schedule").read_text().strip(), "incomplete")

    def test_an_existing_awdl0_is_re_applied_and_recorded(self):
        result = self.reapplied()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("schedule re-applied", result.stdout)
        self.assertEqual((self.stub / "schedule").read_text().strip(), "44 149 mac6g44")

    def test_an_empty_chan_shape_is_refused_not_defaulted_and_a_written_one_wins(self):
        conf = self.root / "conf"
        conf.mkdir(parents=True, exist_ok=True)
        (conf / "chan-shape").write_text("")
        result = self.reapplied()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("unknown chan-shape ''", result.stdout)
        (conf / "chan-shape").write_text("dense\n")
        result = self.reapplied()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.stub / "schedule").read_text().strip(), "44 149 dense")

    def window_start(self, record, mhz, **extra_env):
        """`awdl-up --rebuild-stale`, as a window's start runs it, on an awdl0 that carries this schedule."""
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        (self.stub / "awdl0.up").touch()
        (self.stub / "schedule").write_text(record + "\n")
        self.wifi_reports(associated(mhz) if mhz else ASSOCIATING)
        return self.reload("--rebuild-stale", **extra_env)

    def test_a_window_start_replaces_an_awdl0_whose_schedule_is_not_the_one_for_the_wifi_channel(self):
        # Wi-Fi moved from channel 44 to channel 1 since awdl0 was created.
        result = self.window_start("44 149 mac6g44", 2412)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        changes = self.radio_changes()
        off, destroy, create = (next(i for i, call in enumerate(changes) if call.endswith(tail))
                                for tail in ("set awdl 00000000", "awdl-if destroy", "awdl-if create"))
        self.assertLess(off, destroy)
        self.assertLess(destroy, create)
        self.assertEqual((self.stub / "schedule").read_text().strip(), "1 6 dense")

    def test_a_window_start_leaves_alone_an_awdl0_on_the_schedule_for_the_wifi_channel(self):
        result = self.window_start("44 149 mac6g44", 5220)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.radio_changes(), [])
        self.assertEqual((self.stub / "schedule").read_text().strip(), "44 149 mac6g44")

    def test_a_window_start_replaces_an_awdl0_an_earlier_version_left_on_mac6g(self):
        result = self.window_start("44 149 mac6g", 5220)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue([call for call in self.radio_changes() if call.endswith("awdl-if create")])
        self.assertEqual((self.stub / "schedule").read_text().strip(), "44 149 mac6g44")

    def test_a_window_start_with_no_wifi_channel_leaves_awdl0_alone(self):
        result = self.window_start("44 149 mac6g44", None)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.radio_changes(), [])
        self.assertEqual((self.stub / "schedule").read_text().strip(), "44 149 mac6g44")

    def test_an_awdl0_that_cannot_be_removed_keeps_its_schedule_and_is_not_created_over(self):
        result = self.window_start("44 149 mac6g44", 2412, FAIL_DESTROY="1")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse([call for call in self.radio_changes() if "awdl-if create" in call])
        self.assertEqual((self.stub / "schedule").read_text().strip(), "44 149 mac6g44")

    def test_a_stale_schedule_with_no_replacement_leaves_no_awdl0_as_a_boot_there_would(self):
        # A configured peer of 44 and master of 149 never visit Wi-Fi on channel 36, so nothing can be written.
        conf = self.root / "conf"
        conf.mkdir(parents=True, exist_ok=True)
        (conf / "master-chan").write_text("149\n")
        (conf / "peer-chan").write_text("44\n")
        result = self.window_start("44 149 mac6g44", 5180)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("schedule refused", result.stdout)
        changes = self.radio_changes()
        self.assertTrue([call for call in changes if call.endswith("awdl-if destroy")])
        self.assertFalse([call for call in changes if "awdl-if create" in call])
        self.assertFalse((self.stub / "schedule").exists())

    def test_wifi_on_a_channel_no_schedule_visits_leaves_no_awdl0_and_says_why(self):
        # After a switch to channel 165 the window used to open on the old schedule.
        result = self.window_start("44 149 mac6g44", 5825)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("never visits the Wi-Fi channel 165", result.stdout)
        changes = self.radio_changes()
        self.assertTrue([call for call in changes if call.endswith("awdl-if destroy")])
        self.assertFalse([call for call in changes if "awdl-if create" in call])
        self.assertFalse((self.stub / "schedule").exists())

    def test_only_a_window_start_removes_an_awdl0_with_a_stale_schedule(self):
        # awdl0.service restarted mid-session must not take a live interface away.
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        (self.stub / "awdl0.up").touch()
        (self.stub / "schedule").write_text("44 149 mac6g44\n")
        self.wifi_reports(associated(2412))
        result = self.reload("create")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse([call for call in self.radio_changes() if "awdl-if" in call])

    def test_a_schedule_write_that_fails_removes_awdl0_however_the_rest_goes(self):
        self.stub.mkdir(parents=True, exist_ok=True)
        self.awdl0_appears_on_create()
        result = self.reload("create", FAIL_SET="awdl_chan_seq")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("awdl_chan_seq could not be set", result.stdout)
        self.assertNotIn("ready:", result.stdout)
        calls = (self.stub / "iovar.log").read_text()
        self.assertIn("awdl-if destroy", calls)
        self.assertNotIn("awdl_sync_params", calls)

    def awdl0_appears_on_create(self):
        executable(self.bin / "ip", '#!/usr/bin/env bash\n'
                   '[[ " $* " == *" awdl0 "* ]] && { [[ -e $STUB/awdl0.up ]] || ' + NO_AWDL0 + '; exit; }\nexit 0\n')
        executable(self.root / "brcm_iovar.py", RECORD_IOVAR)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sys = self.root / "test-root" / "sys"
        (self.sys / "module").mkdir(parents=True)
        (self.sys / "bus" / "pci" / "devices").mkdir(parents=True)
        # As the PKGBUILD installs it.
        self.probe = self.root / "probe"
        executable(self.probe, (USERSPACE / "radio" / "probe").read_text()
                   .replace("@VERSION@", "0.9.1"))

    def pci(self, vendor, cls):
        dev = self.sys / "bus" / "pci" / "devices" / f"0000:0{len(list(self.sys.glob('bus/pci/devices/*')))}:00.0"
        dev.mkdir()
        (dev / "vendor").write_text(vendor + "\n")
        (dev / "class").write_text(cls + "\n")

    def run_probe(self, *args, probe=None):
        env = dict(os.environ, OMDROP_RADIO_TEST_ROOT=str(self.root / "test-root"),
                   PATH=f"{self.root / 'bin'}:{os.environ['PATH']}")
        return subprocess.run([str(probe or self.probe), *args], capture_output=True,
                              text=True, env=env, timeout=5, cwd="/")

    def installed(self, awdl, release=None, marker="awdl_create_flags"):
        # The brcmfmac the running kernel would load, as modinfo reports it.
        (self.root / "test-root" / "lib" / "modules" / (release or os.uname().release)).mkdir(parents=True, exist_ok=True)
        parm = f"{marker}:AWDL (int)\nawdl_trace:Log AWDL tx completions (int)\n" if awdl else ""
        (self.root / "parm.name").write_text("roamoff:Do not use internal roaming engine (int)\n" + parm)
        self.modinfo()

    def modinfo(self):
        # By module name: parm.name. By file: parm.file, or a failure without it.
        (self.root / "bin").mkdir(exist_ok=True)
        executable(self.root / "bin" / "modinfo", f"""#!/usr/bin/env bash
case ${{@: -1}} in
  */*) [[ -e {self.root}/parm.file ]] || exit 1; cat {self.root}/parm.file ;;
  *) cat {self.root}/parm.name 2>/dev/null ;;
esac
""")

    def kernels_own(self, awdl, builtin=False, marker="awdl"):
        # The running kernel's own brcmfmac: an in-tree file, or built in.
        mods = self.root / "test-root" / "lib" / "modules" / os.uname().release
        parm = f"{marker}:Enable AWDL (int)\n" if awdl else "roamoff:Do not roam (int)\n"
        if builtin:
            mods.mkdir(parents=True, exist_ok=True)
            entry = "brcmfmac.parm=" + parm.rstrip("\n")
            (mods / "modules.builtin.modinfo").write_bytes(f"cfg80211.file=x\0{entry}\0".encode())
        else:
            ko = mods / "kernel/drivers/net/wireless/broadcom/brcm80211/brcmfmac/brcmfmac.ko.zst"
            ko.parent.mkdir(parents=True)
            ko.touch()
            (self.root / "parm.file").write_text(parm)
        self.modinfo()

    def loaded(self, awdl, switch=None):
        # switch: the awdl on/off parameter's value, for the series as
        # linux-aurora 7.2 carries it, which has no awdl_create_flags.
        params = self.sys / "module" / "brcmfmac" / "parameters"
        params.mkdir(parents=True)
        (params / "roamoff").touch()
        (params / "awdl_trace").write_text("0\n")
        if switch is not None:
            (params / "awdl").write_text(f"{switch}\n")
        elif awdl:
            (params / "awdl_create_flags").touch()

    def test_a_native_driver_with_the_awdl_switch_on_is_ready(self):
        self.loaded(awdl=True, switch=1)
        self.installed(awdl=True, marker="awdl")
        self.assertEqual(self.answer()["missing"], [])

    def test_a_native_driver_with_awdl_off_says_so(self):
        self.loaded(awdl=True, switch=0)
        say = self.answer()["missing"][0]["say"]
        self.assertIn("awdl=0", say)
        self.assertNotIn("not built", say)

    def test_awdl_off_wins_over_the_older_marker(self):
        self.loaded(awdl=True, switch=0)
        (self.sys / "module" / "brcmfmac" / "parameters" / "awdl_create_flags").touch()
        self.assertIn("awdl=0", self.answer()["missing"][0]["say"])

    def test_any_nonzero_switch_is_on(self):
        self.loaded(awdl=True, switch=-2)
        self.assertEqual(self.answer()["missing"], [])

    def test_an_unreadable_switch_is_unknown_not_ready_or_stock(self):
        # Fault boundaries: the published driver's switch is 0444 and an integer.
        self.installed(awdl=True, marker="awdl")
        params = self.sys / "module" / "brcmfmac" / "parameters"
        for value in ("", "on", None):
            with self.subTest(value=value):
                shutil.rmtree(self.sys / "module" / "brcmfmac", ignore_errors=True)
                self.loaded(awdl=True, switch=0)
                if value is None:
                    (params / "awdl").chmod(0)
                    if os.access(params / "awdl", os.R_OK):
                        continue  # root reads a mode-000 file
                else:
                    (params / "awdl").write_text(value)
                say = self.answer()["missing"][0]["say"]
                self.assertIn("could not be read", say)
                self.assertNotIn("kernel's own", say)

    def test_an_installed_switch_driver_counts_as_built(self):
        # The kernel's next boot loads a driver with the switch: not a missing build.
        self.loaded(awdl=False)
        self.installed(awdl=True, marker="awdl")
        self.assertIn("Restart to load AirDrop's driver", self.answer()["missing"][0]["say"])

    def test_awdl_trace_alone_is_not_awdl(self):
        self.loaded(awdl=False)
        self.installed(awdl=False)
        self.assertIn("not built", self.answer()["missing"][0]["say"])

    def answer(self):
        result = self.run_probe("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_a_loaded_driver_is_hardware_with_nothing_missing(self):
        self.loaded(awdl=True)
        self.assertEqual(self.answer(), {"backend": "awdl", "version": "0.9.1",
                                         "contract": "0.9.1", "hooks": 1,
                                         "hardware": True, "module": "unknown",
                                         "missing": []})

    def test_a_kernel_whose_own_brcmfmac_has_awdl_supplies_the_module(self):
        self.pci("0x14e4", "0x028000")
        for marker in ("awdl", "awdl_create_flags"):
            with self.subTest(marker=marker):
                shutil.rmtree(self.root / "test-root" / "lib", ignore_errors=True)
                self.kernels_own(awdl=True, marker=marker)
                self.assertEqual(self.answer()["module"], "kernel")

    def test_a_built_in_brcmfmac_with_awdl_supplies_the_module(self):
        self.loaded(awdl=True, switch=1)
        self.kernels_own(awdl=True, builtin=True)
        self.assertEqual(self.answer()["module"], "kernel")

    def test_a_stock_kernel_brcmfmac_leaves_awdl_to_dkms(self):
        # Whether or not our build is the one loaded: the source, not the state.
        for awdl_loaded in (True, False):
            with self.subTest(awdl_loaded=awdl_loaded):
                shutil.rmtree(self.root / "test-root", ignore_errors=True)
                self.setUp()
                self.loaded(awdl=awdl_loaded)
                self.kernels_own(awdl=False)
                self.assertEqual(self.answer()["module"], "dkms")

    def test_a_kernel_with_no_brcmfmac_of_its_own_leaves_awdl_to_dkms(self):
        self.loaded(awdl=True)
        self.installed(awdl=True)
        self.assertEqual(self.answer()["module"], "dkms")

    def test_an_unreadable_kernel_module_is_unknown_not_dkms(self):
        self.loaded(awdl=True)
        self.kernels_own(awdl=True)
        (self.root / "parm.file").unlink()
        self.assertEqual(self.answer()["module"], "unknown")

    def test_no_hardware_or_no_module_tree_is_unknown(self):
        self.assertEqual(self.answer()["module"], "unknown")
        self.loaded(awdl=True)
        self.assertEqual(self.answer()["module"], "unknown")

    def test_the_kernels_own_driver_loaded_in_place_of_ours_is_missing_the_radio(self):
        self.loaded(awdl=False)
        self.installed(awdl=True)
        answer = self.answer()
        self.assertEqual([m["id"] for m in answer["missing"]], ["radio"])
        self.assertIn("kernel's own", answer["missing"][0]["say"])

    def test_a_kernel_without_our_build_says_so_not_restart(self):
        # Issue 51: the DKMS build failed, so the stock brcmfmac is what loads.
        self.loaded(awdl=False)
        self.installed(awdl=False)
        say = self.answer()["missing"][0]["say"]
        self.assertIn("not built for the running kernel", say)
        self.assertIn("dkms autoinstall", say)
        self.assertNotIn("estart", say)

    def test_any_kernel_release_leaves_the_answer_valid_json(self):
        release = '7.1-custom"quote\\branch\t'
        self.installed(awdl=False, release=release)
        executable(self.root / "bin" / "uname", f"#!/usr/bin/env bash\nprintf '%s' {shlex.quote(release)}\n")
        self.loaded(awdl=False)
        self.assertIn("not built for the running kernel", self.answer()["missing"][0]["say"])

    def test_a_failed_modinfo_is_not_a_missing_build(self):
        self.loaded(awdl=False)
        self.installed(awdl=True)
        executable(self.root / "bin" / "modinfo", "#!/usr/bin/env bash\nexit 1\n")
        say = self.answer()["missing"][0]["say"]
        self.assertNotIn("not built", say)
        self.assertIn("if this message remains", say)

    def test_a_driver_with_awdl_has_nothing_missing(self):
        self.loaded(awdl=True)
        self.installed(awdl=True)
        self.assertEqual(self.answer()["missing"], [])

    def test_a_loaded_driver_with_awdl_never_asks_modinfo(self):
        # The loaded driver settles it, so a slow module read cannot delay doctor.
        self.loaded(awdl=True)
        self.installed(awdl=False)
        asked = self.root / "modinfo.asked"
        executable(self.root / "bin" / "modinfo", f"#!/usr/bin/env bash\ntouch {asked}\n")
        self.assertEqual(self.answer()["missing"], [])
        self.assertFalse(asked.exists())

    def test_a_running_kernel_without_a_module_tree_is_told_to_restart(self):
        # Upgraded without a restart: the new kernel's build is not ours to judge.
        self.pci("0x14e4", "0x028000")
        (self.root / "bin").mkdir()
        executable(self.root / "bin" / "modinfo", "#!/usr/bin/env bash\nexit 1\n")
        self.assertIn("Restart to load it", self.answer()["missing"][0]["say"])

    def test_a_broadcom_wifi_chip_without_the_driver_is_missing_the_radio(self):
        self.pci("0x106b", "0x060400")
        self.pci("0x14e4", "0x028000")
        answer = self.answer()
        self.assertTrue(answer["hardware"])
        self.assertEqual([m["id"] for m in answer["missing"]], ["radio"])
        self.assertIn("driver is not loaded", answer["missing"][0]["say"])

    def test_no_broadcom_wifi_is_no_hardware(self):
        # A Broadcom device that is not a network controller does not count.
        self.pci("0x14e4", "0x010802")
        self.pci("0x8086", "0x028000")
        answer = self.answer()
        self.assertFalse(answer["hardware"])
        self.assertEqual([m["id"] for m in answer["missing"]], ["hardware"])

    def test_anything_but_json_is_a_usage_error(self):
        for args in ((), ("--text",), ("--json", "x")):
            with self.subTest(args=args):
                result = self.run_probe(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_the_shipped_probe_answers_without_root(self):
        result = self.run_probe("--json", probe=USERSPACE / "radio" / "probe")
        self.assertEqual(result.returncode, 0, result.stderr)
        answer = json.loads(result.stdout)
        self.assertEqual((answer["backend"], answer["hooks"]), ("awdl", 1))


def definition(source, name):
    # A function as written in the script: one line, or up to its closing brace.
    start = source.index(f"\n{name}(){{") + 1
    end = source.index("\n", start)
    if not source[start:end].rstrip().endswith("}"):
        end = source.index("\n}\n", start) + 2
    return source[start:end + 1]


class DiscoverableModeTests(HookHarness):
    """omdrop-discoverable runs the same radio_up, with its own state seams."""

    def radio_up(self):
        source = (USERSPACE / "omdrop-discoverable").read_text()
        seams = "".join(definition(source, n) for n in
                        ("rx_packets", "rx_mark", "set_reason", "rx_reset", "rx_baseline"))
        script = f'''set -uo pipefail
LIB={self.lib}
. "$LIB/omdrop-broadcom.sh"
{seams}
radio_up
'''
        env = dict(os.environ, STUB=str(self.stub), PATH=f"{self.bin}:{os.environ['PATH']}",
                   OMDROP_CONF=str(self.root / "conf"))
        self.run_dir.mkdir()
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env=env, timeout=60, cwd="/")

    def test_a_failed_start_still_records_its_reason(self):
        result = self.radio_up()
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual((self.run_dir / "reason").read_text(), "no_awdl0")
        # And it still logs to the window's log, as 0.9.x always has.
        self.assertIn("Wi-Fi driver is not loaded", (self.run_dir / "log").read_text())

    def test_an_open_gate_still_takes_the_receive_baseline(self):
        for name in ("awdl0", "driver", "linklocal"):
            (self.stub / name).touch()
        (self.stub / "awdl_trace").write_text("0")
        (self.stub / "dmesg").write_text(TRANSMITTING)
        result = self.radio_up()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.run_dir / "rx_proven").read_text(), "0")
        self.assertTrue((self.run_dir / "rx_base").exists())


class PackageTests(unittest.TestCase):
    def test_package_installs_every_hook_beside_the_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "src"
            for d in ("brcmfmac", "brcmutil", "include"):
                (src / "kernel/drivers/net/wireless/broadcom/brcm80211" / d).mkdir(parents=True)
            shutil.copy2(ROOT / "dkms.conf.in", src / "dkms.conf.in")
            # What build() leaves behind; package() only installs it.
            built = src / "helper-target/release/omdrop-awdl-helper"
            built.parent.mkdir(parents=True)
            shutil.copy2(helper_binary(), built)
            pkg = tmp / "pkg"
            script = f'''set -e
source {ROOT}/PKGBUILD
srcdir={src} pkgdir={pkg} startdir={ROOT}
package
echo "$pkgver"
'''
            result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                    timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            pkgver = result.stdout.split()[-1]
            lib = pkg / "usr/lib/omdrop"
            self.assertTrue((lib / "omdrop-broadcom.sh").is_file())
            installed = sorted(p.name for p in (lib / "radio").iterdir())
            self.assertEqual(installed, sorted(HOOKS + ("probe",)))
            for hook in installed:
                mode = (lib / "radio" / hook).stat().st_mode
                self.assertEqual(stat.S_IMODE(mode), 0o755, hook)
            self.assertIn(f"VERSION={pkgver}\n", (lib / "radio/probe").read_text())
            helper = lib / "omdrop-awdl-helper"
            self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o755)
            self.assertFalse((lib / "awdl-peers.py").exists())
            reply = tmp / "advertisers"
            reply.write_bytes(b"\0\0\x10\0" + b"\0" * 12)
            decoded = subprocess.run([str(helper), "peers", str(reply)], capture_output=True,
                                     text=True, timeout=30)
            self.assertEqual(decoded.returncode, 0, decoded.stderr)
            self.assertEqual(decoded.stdout, "advertisers    table_len=16   peers=0\n")


class DiscoverableStillUsesTheLibraryTests(unittest.TestCase):
    def test_discoverable_reaches_the_moved_read_checks(self):
        # Validation runs before the root check, so this proves the 0.9.x
        # helper sources the library and dispatches into it, without root.
        result = subprocess.run([str(USERSPACE / "omdrop-discoverable"), "read", "wsec_key"],
                                capture_output=True, text=True, timeout=30, cwd="/")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("read is limited to awdl_* iovars, ver and cap", result.stderr)

    def test_discoverable_without_its_library_refuses_to_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "omdrop-discoverable"
            shutil.copy2(USERSPACE / "omdrop-discoverable", helper)
            result = subprocess.run([str(helper), "status"], capture_output=True, text=True,
                                    timeout=30, cwd="/")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("cannot read", result.stderr)

    def test_discoverable_writes_root_only_files_whatever_the_umask(self):
        # pkexec passes the caller's umask on. A usage error logs to $RUN/log,
        # which is enough to see the mode the helper creates files with.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run = tmp / "run"
            run.mkdir()
            run.chmod(0o755)
            helper = tmp / "omdrop-discoverable"
            shutil.copy2(USERSPACE / "omdrop-discoverable", helper)
            (tmp / "omdrop-broadcom.sh").write_text(
                (USERSPACE / "omdrop-broadcom.sh").read_text() + f"\nRUN={run}\nLOG=$RUN/log\n")
            result = subprocess.run([str(helper), "read", "wsec_key"], capture_output=True,
                                    text=True, timeout=30, cwd="/",
                                    preexec_fn=lambda: os.umask(0))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("limited to awdl_", (run / "log").read_text())
            self.assertEqual(stat.S_IMODE((run / "log").stat().st_mode), 0o644)


if __name__ == "__main__":
    unittest.main()
