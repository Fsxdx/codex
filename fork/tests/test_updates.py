import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "updater"))
import activate
import rollout
import update


class Releases(unittest.TestCase):
    def test_receipt_requires_the_managed_executable_to_serve_the_socket(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path = root / "bin/codex"
            path.parent.mkdir()
            path.write_bytes(b"new")
            other = root / "previous"
            other.write_bytes(b"old")
            info = {"status": "running", "appServerVersion": "1"}
            with (
                patch.object(activate, "CURRENT", root),
                patch.object(activate, "daemon", return_value=info),
                patch.object(activate.reader, "connect"),
                patch.object(activate, "serving_executable", side_effect=[other, path]),
            ):
                with self.assertRaises(RuntimeError):
                    activate.healthy("1", activate.digest(path))
                activate.healthy("1", activate.digest(path))

    def test_preview_stops_on_a_failed_rollout_or_replaced_base(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            state = root / "state.json"
            now = datetime(2027, 1, 1, 8)
            rollout.save(
                state,
                {
                    "tag": "rust-v0.178.0",
                    "source": str(root),
                    "tag_object": "b" * 40,
                    "verified_on": "2026-12-18",
                },
            )
            with (
                patch.multiple(
                    update, AUTO=root, STATE=state, PENDING=root / "rollout.json"
                ),
                patch.object(
                    update, "latest", return_value=("rust-v0.179.0", "a" * 40)
                ) as lookup,
                patch.object(update, "git", return_value="c" * 40),
            ):
                flag = root / "needs-attention"
                flag.touch()
                self.assertEqual(update.plan(now)["action"], "blocked")
                lookup.assert_not_called()
                flag.unlink()
                with self.assertRaises(RuntimeError):
                    update.plan(now)

    def test_release_window_survives_busy_hosts_and_resets_only_on_verification(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            state = root / "state.json"
            pending = root / "rollout.json"
            rollout.save(
                state,
                {
                    "tag": "rust-v0.178.0",
                    "source": str(root),
                    "verified_on": "2026-12-18",
                    "interval_days": 14,
                },
            )

            def stage(s, tag, pin):
                s["next_source"] = str(root / "next")
                rollout.save(state, s)
                rollout.save(
                    pending,
                    {
                        "version": tag[6:],
                        "state": "ready",
                        "order": ["local", "builder", "peer"],
                        "done": [],
                    },
                )

            with (
                patch.multiple(update, AUTO=root, STATE=state, PENDING=pending),
                patch.object(
                    update, "latest", return_value=("rust-v0.181.0", "a" * 40)
                ),
                patch.object(update, "build", side_effect=stage) as build,
                patch.object(
                    rollout, "deploy", side_effect=[True, False, True, True]
                ) as deploy,
            ):
                self.assertEqual(update.tick(datetime(2026, 12, 31, 8)), "deferred")
                build.assert_not_called()
                deploy.assert_not_called()
                self.assertEqual(update.tick(datetime(2027, 1, 1, 8)), "busy")
                self.assertEqual(
                    json.loads(state.read_text())["verified_on"], "2026-12-18"
                )
                self.assertEqual(update.tick(datetime(2027, 1, 2, 8)), "verified")
                self.assertEqual(
                    [x.args[0] for x in deploy.call_args_list],
                    ["local", "builder", "peer", "builder"],
                )
                self.assertEqual(build.call_count, 1)
                self.assertEqual(
                    json.loads(state.read_text())["verified_on"], "2027-01-02"
                )
                self.assertFalse(pending.exists())

    def test_urgent_override_pins_one_stable_release_and_preview_never_installs(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "state.json"
            data = {
                "tag": "rust-v0.178.0",
                "verified_on": "2026-12-18",
                "interval_days": 14,
            }
            rollout.save(state, data)
            stable = "rust-v0.179.0"
            with (
                patch.multiple(update, STATE=state, PENDING=Path(d) / "pending"),
                patch.object(update, "latest", return_value=(stable, "a" * 40)),
                patch.object(update, "build", side_effect=AssertionError),
                patch.object(rollout, "advance", side_effect=AssertionError),
            ):
                now = datetime(2026, 12, 21, 8)
                self.assertEqual(update.plan(now)["eligible_on"], "2027-01-01")
                self.assertEqual(update.plan(now, stable)["action"], "urgent")
                self.assertEqual(update.plan(datetime(2027, 1, 4, 8))["action"], "due")
                with self.assertRaises(ValueError):
                    update.plan(now, "rust-v0.180.0")
                self.assertEqual(json.loads(state.read_text()), data)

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

    def test_git_tag_alone_is_not_a_published_stable_release(self):
        release = {"draft": False, "prerelease": False, "tag_name": "rust-v0.179.0"}
        refs = "a" * 40 + " refs/tags/rust-v0.179.0"
        with patch.object(update, "output", side_effect=[json.dumps(release), refs]):
            self.assertEqual(update.latest(), ("rust-v0.179.0", "a" * 40))
        for field in ("draft", "prerelease"):
            with (
                patch.object(
                    update,
                    "output",
                    return_value=json.dumps(dict(release, **{field: True})),
                ),
                self.assertRaises(ValueError),
            ):
                update.latest()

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
            anchor = "fn first() {\n}\n\nfn last() {\n}\n"
            extra = "fn recover_history() {\n}\n\n"
            watch = "fn keep_watches() {\n}\n\n"
            thread = src / "thread.rs"
            thread.write_text(anchor)
            g(src, "add", "history")
            g(src, "add", "thread.rs")
            g(src, "commit", "-m", "base")
            g(src, "tag", "rust-v0.1.0")
            (src / "upstream").write_text("stable\n")
            thread.write_text(anchor.replace("fn last", extra + "fn last"))
            g(src, "add", "thread.rs")
            g(src, "add", "upstream")
            g(src, "commit", "-m", "stable")
            g(src, "tag", "rust-v0.2.0")
            pin = g(src, "rev-parse", "rust-v0.2.0")
            g(src, "switch", "-c", "fork/0.1.0", "rust-v0.1.0")
            (src / "history").write_text("watch\n")
            thread.write_text(anchor.replace("fn last", watch + "fn last"))
            g(src, "add", "thread.rs")
            (src / "helper").write_text("history\n")
            g(src, "add", "history", "helper")
            g(src, "commit", "-m", "fork")
            dest = root / "output"
            with patch.object(update, "UPSTREAM", src.as_uri()):
                update.port(src, "rust-v0.1.0", "rust-v0.2.0", pin, dest)
            self.assertEqual((dest / "history").read_text(), "watch\n")
            self.assertEqual((dest / "upstream").read_text(), "stable\n")
            self.assertEqual((dest / "helper").read_text(), "history\n")
            self.assertEqual(
                (dest / "thread.rs").read_text(),
                anchor.replace("fn last", extra + watch + "fn last"),
            )
            self.assertFalse((src / "upstream").exists())
