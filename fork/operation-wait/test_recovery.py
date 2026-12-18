import json
import os
import tempfile
import unittest
from argparse import Namespace
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import recovery as r
import wait as w

ID = "12345678-1234-1234-1234-123456789012"


class Recovery(unittest.TestCase):
    def test_sleep_past_recorded_deadline_finishes_the_same_watch_once(self):
        with (
            patch.object(w, "time") as clock,
            patch.object(w, "file_ready", side_effect=[w.PENDING, w.OK]) as probe,
            patch("builtins.print") as announce,
        ):
            start = r.time.time()
            clock.time.return_value = start
            clock.monotonic.return_value = 100

            def suspend(seconds):
                clock.time.return_value += seconds + 3600
                clock.monotonic.return_value += seconds

            clock.sleep.side_effect = suspend
            rc = w.main(
                [
                    "--durable",
                    "--timeout",
                    "120",
                    "--interval",
                    "60",
                    "file",
                    self.a.path,
                ]
            )
            row = self.row()
            self.assertEqual(row["deadline"], start + 120)
            self.assertEqual((row["state"], row["result"], rc), ("finished", 124, 124))
            probe.assert_called_once()
            announce.assert_called_once()
            self.assertIn(r.marker(row["id"]), announce.call_args.args[0])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        for p in (
            patch.multiple(
                r, ROOT=home, DB=home / "db", HOME=(Path.home() / ".codex").resolve()
            ),
            patch.dict(os.environ, {"CODEX_THREAD_ID": ID}),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.a = Namespace(kind="file", path=str(home / "out"), interval=1, timeout=100)

    def row(self):
        with closing(r.db()) as c:
            return c.execute("SELECT * FROM watches").fetchone()

    def test_no_replay(self):
        self.a.kind = "check"
        self.a.argv = ["forbidden-command", "fake-secret"]
        with r.track(self.a):
            pass
        self.assertNotIn("fake-secret", self.row()["spec"])
        with (
            patch.object(w, "check", side_effect=AssertionError),
            patch.object(r, "deliver") as send,
        ):
            r.tick()
            self.assertIn("Do not resubmit", send.call_args.args[2])

    def test_cancelled(self):
        with r.track(self.a) as (_, cancelled):
            with closing(r.db()) as c:
                r.modify(c, self.row()["id"], state="cancelled")
            self.assertTrue(cancelled())
        with patch.object(r, "deliver", side_effect=AssertionError):
            r.tick()

    def test_locked(self):
        with r.track(self.a):
            with patch.object(r, "probe", side_effect=AssertionError):
                r.tick()
            self.assertEqual(self.row()["state"], "native")
        r.tick()
        self.assertEqual(self.row()["state"], "checking")

    def test_original_deadline(self):
        with r.track(self.a):
            pass
        with closing(r.db()) as c:
            r.modify(c, self.row()["id"], deadline=0)
        with patch.object(r, "deliver") as send:
            r.tick()
            self.assertIn("review", send.call_args.args[2])

    def test_irrelevant_marker(self):
        path = Path(self.a.path)
        path.write_text(
            json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "output": r.marker(ID),
                    },
                }
            )
        )
        self.assertFalse(r.recorded(path, ID))

    def test_cli_providers(self):
        import contextlib
        import io

        for args, answer, rc in [
            (["yt", "hahn", "a-b-c-d"], '{"id":"a-b-c-d","state":"completed"}', 0),
            (
                ["yt", "watt", "a-b-c-d"],
                json.dumps('{"id":"a-b-c-d","state":"completed"}'),
                0,
            ),
            (
                ["yt", "watt", "a-b-c-d"],
                json.dumps('{"id":"a-b-c-e","state":"completed"}'),
                125,
            ),
            (["yt", "watt", "a-b-c-d"], "null", 125),
            (
                ["ci", "action", "job"],
                '{"flow_launch_id":"job","status":"RUNNING"}',
                75,
            ),
            (
                ["ci", "release", "job"],
                '{"flow_launch_id":"job","status":"FAILURE"}',
                1,
            ),
        ]:
            with (
                patch.object(w, "mcp", return_value=answer),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(w.main(["--once", *args]), rc)

    def test_providers(self):
        cases = [
            (
                {"kind": "yql", "id": "a" * 24},
                "Operation ID: " + "a" * 24 + "\nStatus: COMPLETED",
                0,
            ),
            (
                {"kind": "nirvana", "id": ID, "blocks": ["train"]},
                json.dumps(
                    {
                        "workflowInstanceId": ID,
                        "status": "running",
                        "blocks": [
                            {
                                "blockCode": "train",
                                "status": "completed",
                                "result": "success",
                            }
                        ],
                    }
                ),
                0,
            ),
            (
                {"kind": "yt", "id": "a-b-c-d", "cluster": "hahn"},
                '{"id":"a-b-c-d","state":"running"}',
                75,
            ),
            (
                {"kind": "yt", "id": "a-b-c-d", "cluster": "hahn"},
                '{"id":"a-b-c-d","state":"failed"}',
                1,
            ),
            (
                {"kind": "yt", "id": "a-b-c-d", "cluster": "hahn"},
                '{"id":"wrong","state":"completed"}',
                125,
            ),
            (
                {"kind": "ci", "id": "job", "process": "action"},
                '{"flow_launch_id":"job","status":"FINISHED"}',
                0,
            ),
            (
                {"kind": "ci", "id": "job", "process": "release"},
                '{"flow_launch_id":"job","status":"WAITING_FOR_MANUAL_TRIGGER"}',
                124,
            ),
            (
                {"kind": "ci", "id": "job", "process": "release"},
                '{"flow_launch_id":"wrong","status":"FINISHED"}',
                125,
            ),
        ]
        for spec, answer, rc in cases:
            with (
                self.subTest(spec=spec, rc=rc),
                patch.object(w, "mcp", return_value=answer),
            ):
                self.assertEqual(r.probe(r.spec_for(Namespace(**spec)), 10), rc)


if __name__ == "__main__":
    unittest.main()
