import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import wait as w

ID = "12345678-1234-1234-1234-123456789012"
Y = "a" * 24


def graph(
    result="undefined",
    code="train",
    state="running",
    block="running",
    bresult="undefined",
):
    return {
        "workflowInstanceId": ID,
        "status": state,
        "result": result,
        "blocks": [{"blockCode": code, "status": block, "result": bresult}],
    }


class Check(unittest.TestCase):
    def setUp(self):
        # Standalone checks must never register in the invoking developer's chat.
        env = patch.dict(w.os.environ, {"CODEX_TOOL_CALL_ID": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_suspend_does_not_allow_a_late_probe(self):
        for action, args in [
            ("check", ["check", "dummy"]),
            ("external", ["ci", "action", "job"]),
        ]:
            with (
                self.subTest(action=action),
                patch.object(w, "time") as clock,
                patch.object(w, action, side_effect=[w.PENDING, w.OK]) as probe,
            ):
                clock.time.return_value = 1000
                clock.monotonic.return_value = 500

                def suspend(seconds):
                    clock.time.return_value += seconds + 7200
                    clock.monotonic.return_value += seconds

                clock.sleep.side_effect = suspend
                rc, out = self.runwait("--interval", "60", "--timeout", "120", *args)
                self.assertEqual(rc, w.DEADLINE)
                self.assertEqual(probe.call_count, 1 if action == "check" else 0)
                self.assertEqual(len(out.splitlines()), 1)
                self.assertLessEqual(clock.sleep.call_args.args[0], 30)

    def test_wall_clock_rollback_never_extends_a_wait(self):
        with (
            patch.object(w, "time") as clock,
            patch.object(w, "check", return_value=w.PENDING) as probe,
        ):
            clock.time.return_value = 1000
            clock.monotonic.return_value = 200

            def rollback(seconds):
                clock.time.return_value -= 100
                clock.monotonic.return_value += seconds
                self.assertLessEqual(clock.monotonic.return_value, 265)

            clock.sleep.side_effect = rollback
            rc, _ = self.runwait(
                "--interval", "60", "--timeout", "65", "check", "dummy"
            )
            self.assertEqual(rc, w.DEADLINE)
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(clock.monotonic.return_value, 265)

    def test_graph(self):
        for g, rc in [
            (graph(), 75),
            (graph(block="undefined"), 75),
            (graph(state="undefined"), 125),
            (graph(state="completed", result="success", block="undefined"), 125),
            (graph("failure"), 1),
            (graph(bresult="cancel"), 1),
            (graph(block="skipped"), 1),
            (graph("success", state="completed"), 125),
            (graph(block="completed", bresult="success"), 0),
            (graph(code="missing"), 125),
            (graph(state="mystery"), 125),
            (dict(graph(), blocks=[]), 125),
            (dict(graph(), workflowInstanceId="else"), 125),
        ]:
            with self.subTest(g=g), patch.object(w, "mcp", return_value=json.dumps(g)):
                self.assertEqual(self.runwait("--once", "nirvana", ID, "train")[0], rc)

    def test_yql(self):
        for state, rc in [
            ("PENDING", 75),
            ("COMPLETED", 0),
            ("ERROR", 1),
            ("ABORTED", 1),
            ("?", 125),
        ]:
            with patch.object(
                w,
                "mcp",
                return_value=f"Operation ID: {Y}\nStatus: {state}\nErrors: None",
            ):
                self.assertEqual(self.runwait("--once", "yql", Y)[0], rc)
        with patch.object(w, "mcp", return_value="Operation ID: b\nStatus: COMPLETED"):
            self.assertEqual(self.runwait("--once", "yql", Y)[0], 125)

    def test_poll(self):
        with (
            patch.object(
                w,
                "mcp",
                side_effect=[
                    f"Operation ID: {Y}\nStatus: " + s
                    for s in ("RUNNING", "RUNNING", "COMPLETED")
                ],
            ),
            patch("time.sleep"),
        ):
            rc, out = self.runwait("yql", Y)
            self.assertEqual(rc, 0)
            self.assertEqual(len(out.splitlines()), 1)

    def test_generic(self):
        for code, rc in [(0, 0), (75, 75), (1, 1), (2, 125)]:
            with tempfile.TemporaryDirectory():
                cmd = [sys.executable, "-c", f'print("PRIVATE");exit({code})']
                result, out = self.runwait("--once", "check", *cmd)
                self.assertEqual(result, rc)
                self.assertNotIn("PRIVATE", out)

    def test_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "result"
            self.assertEqual(self.runwait("--once", "file", str(p))[0], 75)
            self.assertEqual(self.runwait("--once", "file", str(p / "x"))[0], 125)
            p.touch()
            self.assertEqual(self.runwait("--once", "file", str(p))[0], 75)
            self.assertEqual(self.runwait("--once", "file", str(p / "x"))[0], 125)
            p.write_text("done")
            self.assertEqual(self.runwait("--once", "file", str(p))[0], 0)
            self.assertEqual(self.runwait("--once", "file", d)[0], 125)

    def test_deadline(self):
        rc, _ = self.runwait(
            "--timeout",
            "1",
            "check",
            sys.executable,
            "-c",
            "import time;time.sleep(10)",
        )
        self.assertEqual(rc, 124)

    def runwait(self, *args):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = w.main(list(args))
        return rc, buf.getvalue()


if __name__ == "__main__":
    unittest.main()
