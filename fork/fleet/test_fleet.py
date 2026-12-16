import unittest
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import fleet as f

T = "00000000-0000-4000-8000-000000000001"
U = "00000000-0000-4000-8000-000000000002"


def thread(status):
    return {"thread": {"id": T, "status": {"type": status}}}


class FleetTests(unittest.TestCase):
    def test_not_ssh_target(self):
        for host in ("east; id", "-oProxyCommand=bad", "192.168.1.1"):
            with self.assertRaises(ValueError), f.connect(host):
                self.fail()

    def test_lock(self):
        c = MagicMock()
        c.request.return_value = thread("notLoaded")
        with (
            patch.object(f, "connect", return_value=nullcontext(c)),
            patch.object(f, "other_writer", return_value=True),
            self.assertRaisesRegex(f.RPCError, "another app"),
        ):
            f.dispatch("local", T, "test", 0)
        self.assertEqual(c.request.call_count, 1)

    def test_active(self):
        c = MagicMock()
        c.request.return_value = thread("active")
        with (
            patch.object(f, "connect", return_value=nullcontext(c)),
            self.assertRaisesRegex(f.RPCError, "Not idle"),
        ):
            f.dispatch("east", T, "test", 0)
        self.assertEqual(c.request.call_count, 1)

    def test_lock_on_resume(self):
        c = MagicMock()
        c.request.side_effect = [
            thread("notLoaded"),
            f.RPCError("already has an active writer"),
        ]
        with (
            patch.object(f, "connect", return_value=nullcontext(c)),
            self.assertRaises(f.RPCError),
        ):
            f.dispatch("east", T, "test", 0)
        self.assertEqual(c.request.call_count, 2)

    def test_no_retry(self):
        c = MagicMock()
        c.request.side_effect = [thread("idle"), TimeoutError()]
        with patch.object(f, "connect", return_value=nullcontext(c)):
            x = f.dispatch("east", T, "test", 0)
        self.assertEqual(x["status"], "delivery_unknown")
        self.assertEqual(c.request.call_count, 2)

    def test_exact_turn(self):
        c = MagicMock()
        c.request.side_effect = [
            {"data": [{"id": T, "status": "completed"}], "nextCursor": "older"},
            {"data": [{"id": U, "status": "failed", "error": {"message": "failed"}}]},
            thread("idle"),
        ]
        x = f.observe(c, "east", T, U, 0)
        self.assertEqual((x["turn_id"], x["status"]), (U, "failed"))

    @patch("fleet.time.sleep")
    def test_resume_race(self, sleep):
        c = MagicMock()

        def turn(status):
            return {"data": [{"id": U, "status": status}]}

        c.request.side_effect = [
            turn("interrupted"),
            thread("idle"),
            turn("interrupted"),
            thread("active"),
            turn("completed"),
            thread("idle"),
        ]
        x = f.observe(c, "local", T, U, 30)
        self.assertEqual(x["status"], "completed")
        self.assertEqual(sleep.call_count, 2)

    @patch("fleet.time.sleep")
    @patch("fleet.time.monotonic", side_effect=[0, 0, 3])
    def test_real_interrupt(self, clock, sleep):
        c = MagicMock()
        c.request.side_effect = [
            {"data": [{"id": U, "status": "interrupted"}]},
            thread("idle"),
        ] * 2
        x = f.observe(c, "east", T, U, 30)
        self.assertEqual(x["status"], "interrupted")

    def test_approval(self):
        c = MagicMock()
        t = thread("active")
        t["thread"]["status"]["activeFlags"] = ["waitingOnApproval"]
        c.request.side_effect = [{"data": [{"id": U, "status": "inProgress"}]}, t]
        x = f.observe(c, "local", T, U, 60)
        self.assertEqual(x["daemon_status"]["activeFlags"], ["waitingOnApproval"])
        self.assertEqual(c.request.call_count, 2)

    def test_no_tool_output(self):
        r = f.visible(
            {
                "id": U,
                "status": "completed",
                "items": [
                    {"type": "commandExecution", "text": "hidden"},
                    {"type": "reasoning", "text": "hidden"},
                    {"type": "agentMessage", "text": "done"},
                ],
            },
            1000,
        )
        self.assertEqual(r["agent"], "done")
        self.assertNotIn("hidden", str(r))


if __name__ == "__main__":
    unittest.main()
