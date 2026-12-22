"""awdl-up sets the driver's hold from hold-ms, where the driver has one."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_sleep_hook as harness  # noqa: E402

AWDL_UP = Path(__file__).resolve().parent.parent / "userspace" / "awdl-up"


def function(source, name):
    start = source.index(f"\n{name}(){{") + 1
    return source[start:source.index("\n}\n", start) + 3]


class ApplyHoldTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conf = self.root / "conf"
        self.conf.mkdir()
        self.param = self.root / "awdl_hold_ms"

    def apply(self):
        script = ('log(){ echo "$*"; }\n' + function(AWDL_UP.read_text(), "apply_hold")
                  + "apply_hold\n")
        return subprocess.run(
            ["bash", "-c", script], text=True, capture_output=True,
            env={"PATH": "/usr/bin:/bin", "CONF": str(self.conf), "HOLD_PARAM": str(self.param)})

    def test_without_hold_ms_the_driver_gets_600(self):
        for value in ("0\n", "300\n"):
            self.param.write_text(value)
            done = self.apply()
            self.assertEqual(done.returncode, 0)
            self.assertEqual(self.param.read_text(), "600\n")
            self.assertIn("awdl_hold_ms = 600", done.stdout)

    def test_a_driver_without_the_switch_is_left_alone(self):
        (self.conf / "hold-ms").write_text("300\n")
        done = self.apply()
        self.assertEqual((done.returncode, done.stdout), (0, ""))
        self.assertFalse(self.param.exists())

    def test_hold_ms_overrides_and_0_turns_it_off(self):
        for wanted in ("300", "0"):
            self.param.write_text("600\n")
            (self.conf / "hold-ms").write_text(wanted + "\n")
            done = self.apply()
            self.assertEqual(done.returncode, 0)
            self.assertEqual(self.param.read_text(), wanted + "\n")
            self.assertIn(f"awdl_hold_ms = {wanted}", done.stdout)

    def test_a_bad_hold_ms_changes_nothing(self):
        for bad in ("", "fast\n", "-1\n", "2001\n", "0600\n", "6 00\n"):
            self.param.write_text("600\n")
            (self.conf / "hold-ms").write_text(bad)
            done = self.apply()
            self.assertEqual(done.returncode, 0, bad)
            self.assertEqual(self.param.read_text(), "600\n", bad)
            self.assertIn("not a number from 0 to 2000", done.stdout, bad)

    def test_a_value_already_in_force_is_not_rewritten(self):
        self.param.write_text("600\n")
        self.param.chmod(0o444)
        done = self.apply()
        self.assertEqual((done.returncode, done.stdout), (0, ""))

    def test_a_refused_write_is_reported_and_not_fatal(self):
        self.param.mkdir()
        (self.conf / "hold-ms").write_text("300\n")
        done = self.apply()
        self.assertEqual(done.returncode, 0)
        self.assertIn("could not set awdl_hold_ms to 300", done.stdout)


@unittest.skipUnless(shutil.which("unshare") and harness.userns_root(),
                     "awdl-up needs root; no unprivileged user namespace here")
class HoldAtWindowStartTests(harness.AwdlUpHarness):
    """A window start runs awdl-up --rebuild-stale, which leaves early when the schedule is current."""

    def test_an_edited_hold_ms_takes_effect_with_awdl0_present_and_its_schedule_current(self):
        param = self.stub / "awdl_hold_ms"
        param.write_text("600\n")
        self.env["AWDL_HOLD_PARAM"] = str(param)
        created = self.awdl_up()
        self.assertTrue((self.stub / "awdl0").exists(), created.stdout + created.stderr)
        conf = Path(self.env["OMDROP_CONF"])
        conf.mkdir(exist_ok=True)
        (conf / "hold-ms").write_text("300\n")
        before = len(self.calls())

        started = self.awdl_up("--rebuild-stale")

        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertEqual(param.read_text(), "300\n", started.stdout + started.stderr)
        # The schedule was current, so this was the early exit: awdl0 was not replaced.
        self.assertFalse([call for call in self.calls()[before:] if "awdl-if" in call])


if __name__ == "__main__":
    unittest.main()
