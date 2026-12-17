import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "updater"))
import activate
import rollout
import update


class Releases(unittest.TestCase):
    def test_failed_start_is_distinct_from_an_unreachable_running_daemon(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(activate, "HOME", Path(tmp)),
            patch.object(activate, "busy", side_effect=activate.reader.Refused()),
        ):
            self.assertTrue(activate.can_restore())
            pid = Path(tmp) / ".codex/app-server-daemon/daemon.pid"
            pid.parent.mkdir(parents=True)
            pid.write_text("123")
            self.assertFalse(activate.can_restore())

    def test_idle_requires_every_page_and_no_terminal_or_input(self):
        for state, queued, terminal, expected in [
            ("idle", False, False, None),
            ("active", False, False, "active or unknown thread"),
            ("notLoaded", False, False, "active or unknown thread"),
            ("idle", True, False, "queued submission"),
            ("idle", False, True, "running terminal"),
        ]:
            with self.subTest(state=state, queued=queued, terminal=terminal):

                def ask(
                    method, *, state=state, queued=queued, terminal=terminal, **params
                ):
                    if method == "thread/loaded/list":
                        if params["cursor"] is None:
                            return {"data": ["one"], "nextCursor": "next"}
                        return {"data": ["two"]}
                    tid = params["threadId"]
                    if method == "thread/read":
                        return {
                            "thread": {
                                "id": tid,
                                "status": {"type": state if tid == "two" else "idle"},
                            }
                        }
                    flags = {
                        "thread/queue/list": queued,
                        "thread/backgroundTerminals/list": terminal,
                    }
                    return {"data": [{}] if flags[method] and tid == "two" else []}

                with patch.object(activate.reader, "connect") as conn:
                    conn.return_value.__enter__.return_value.ask.side_effect = ask
                    self.assertEqual(activate.busy(), expected)

    def test_unknown_owner_or_unverified_queue_prevents_switch(self):
        with patch.object(activate.reader, "connect") as conn:
            client = conn.return_value.__enter__.return_value
            client.ask.side_effect = [{"data": ["first"]}, {"thread": {"id": "second"}}]
            self.assertEqual(activate.busy(), "unverified thread")
            client.ask.side_effect = [
                {"data": ["first"]},
                {"thread": {"id": "first", "status": {"type": "idle"}}},
                TimeoutError(),
            ]
            with self.assertRaises(TimeoutError):
                activate.busy()

    def test_numeric_release_selection(self):
        tags = ["0.99.9", "0.100.1", "0.100.3-alpha.1", "0.100.1^{}"]
        self.assertEqual(
            update.newest("\n".join("a" * 40 + " refs/tags/rust-v" + v for v in tags))[
                0
            ],
            "rust-v0.100.1",
        )

    def test_busy_and_failed_canary(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pending.json"
            rollout.save(
                path, {"order": ["one", "two", "three"], "done": [], "state": "ready"}
            )
            switched = []

            def run(h, _):
                switched.append(h)
                if h == "one" and len(switched) == 1:
                    return False
                if h == "two":
                    raise RuntimeError("unhealthy")
                return True

            with patch.object(rollout, "deploy", side_effect=run):
                self.assertEqual(rollout.advance(path), "busy")
                self.assertEqual(switched, ["one"])
                with self.assertRaises(RuntimeError):
                    rollout.advance(path)
                self.assertEqual(rollout.advance(path), "blocked")
                self.assertEqual(switched, ["one", "one", "two"])
                self.assertEqual(json.loads(path.read_text())["done"], ["one"])

    def test_busy_after_copy_and_rollback_after_switch(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            old, new = [root / s for s in ("old", "new")]
            for p in (old, new):
                (p / "bin").mkdir(parents=True)
                (p / "bin/codex").write_text(p.name)
                (p / "codex-package.json").write_text(json.dumps({"version": p.name}))
            sha = activate.digest(new / "bin/codex")
            switched = []

            def daemon(pkg, *args):
                if args[0] == "update":
                    switched.append((pkg / "bin/codex").read_text())

            with (
                patch.multiple(
                    activate,
                    ROOT=root,
                    RECEIPT=root / "status",
                    CURRENT=old,
                    daemon=daemon,
                ),
                patch.object(activate.time, "sleep"),
                patch.object(
                    activate, "busy", side_effect=[False, True, False, False, False]
                ),
                patch.object(
                    activate, "healthy", side_effect=[RuntimeError("fail"), None]
                ),
            ):
                self.assertEqual(activate.switch(new, "new", sha), "busy")
                self.assertEqual(switched, [])
                with self.assertRaises(RuntimeError):
                    activate.switch(new, "new", sha)
                self.assertEqual(switched, ["new", "old"])
                self.assertEqual(
                    json.loads((root / "status").read_text())["state"], "rolled_back"
                )
            for block in ("running terminal", "queued submission", TimeoutError()):
                switched.clear()
                with (
                    self.subTest(block=block),
                    patch.multiple(
                        activate,
                        ROOT=root,
                        RECEIPT=root / "status",
                        CURRENT=old,
                        daemon=daemon,
                    ),
                    patch.object(activate.time, "sleep"),
                    patch.object(activate, "busy", side_effect=[False, False, block]),
                    patch.object(
                        activate,
                        "healthy",
                        side_effect=[None, RuntimeError("fail"), None],
                    ),
                ):
                    with self.assertRaises(RuntimeError):
                        activate.switch(new, "new", sha)
                    self.assertEqual(switched, ["new"])
                    self.assertEqual(
                        json.loads((root / "status").read_text())["state"],
                        "rollback_blocked",
                    )

    def test_patch_moves_to_clean_tag_and_preserves_upstream(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            src = root / "seed"
            src.mkdir()
            g = update.git
            g(src, "init", "-b", "main")
            g(src, "config", "user.name", "Fixture")
            g(src, "config", "user.email", "fixture@example.org")
            (src / "history").write_text("v1\n")
            g(src, "add", "history")
            g(src, "commit", "-m", "base")
            g(src, "tag", "rust-v0.1.0")
            (src / "upstream").write_text("stable\n")
            g(src, "add", "upstream")
            g(src, "commit", "-m", "stable")
            g(src, "tag", "rust-v0.2.0")
            pin = g(src, "rev-parse", "rust-v0.2.0")
            g(src, "switch", "-c", "fork/0.1.0", "rust-v0.1.0")
            (src / "history").write_text("watch\n")
            (src / "helper").write_text("history\n")
            g(src, "add", "history", "helper")
            g(src, "commit", "-m", "fork")
            dest = root / "output"
            with patch.object(update, "UPSTREAM", src.as_uri()):
                update.port(src, "rust-v0.1.0", "rust-v0.2.0", pin, dest)
            self.assertEqual((dest / "history").read_text(), "watch\n")
            self.assertEqual((dest / "upstream").read_text(), "stable\n")
            self.assertEqual((dest / "helper").read_text(), "history\n")
            self.assertFalse((src / "upstream").exists())
