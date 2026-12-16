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
                patch.object(activate, "busy", side_effect=[False, True, False, False]),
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
            (src / "helper").write_text("fleet\n")
            g(src, "add", "history", "helper")
            g(src, "commit", "-m", "fork")
            dest = root / "output"
            with patch.object(update, "UPSTREAM", src.as_uri()):
                update.port(src, "rust-v0.1.0", "rust-v0.2.0", pin, dest)
            self.assertEqual((dest / "history").read_text(), "watch\n")
            self.assertEqual((dest / "upstream").read_text(), "stable\n")
            self.assertEqual((dest / "helper").read_text(), "fleet\n")
            self.assertFalse((src / "upstream").exists())
