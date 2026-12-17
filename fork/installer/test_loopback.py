import tempfile
import unittest
from pathlib import Path

import loopback


class Loopback(unittest.TestCase):
    def test_listener(self):
        server, client = loopback.configs(Path("/home/demo"), "owner", 52555)
        self.assertIn("ListenAddress 127.0.0.1\n", server)
        self.assertEqual(server.count("ListenAddress"), 1)
        for setting in [
            "PermitListen none",
            "PermitOpen none",
            "AllowStreamLocalForwarding remote",
            "AuthenticationMethods publickey",
            "PermitTTY no",
            "AllowAgentForwarding no",
            "PasswordAuthentication no",
            "AllowUsers owner@127.0.0.1",
            "PermitUserEnvironment no",
        ]:
            self.assertIn(setting + "\n", server)
        for setting in [
            "HostName 127.0.0.1",
            "IdentityAgent none",
            "IdentitiesOnly yes",
            "StrictHostKeyChecking yes",
            "ForwardAgent no",
            "ControlPath none",
        ]:
            self.assertIn(setting + "\n", client)
        self.assertIn("CODEX_HOME=/home/demo/.codex", server)
        self.assertNotIn("/tmp/", server)

    def test_scoped_host_entry(self):
        _, cfg = loopback.configs(Path("/home/demo"), "owner", 52555)
        original = b"# preserve\nHost other\n  User example\n"
        new = loopback.add(original, cfg)
        self.assertTrue(new.endswith(original))
        self.assertEqual(loopback.add(new, cfg), new)
        for bad in [
            b"User example\n" + original,
            b"Host codex-mac\n",
            b"Host demo CODEX-MAC\n",
            b"Include other\n",
        ]:
            with self.assertRaises(ValueError):
                loopback.add(bad, cfg)

    def test_no_follow(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d).resolve()
            original = base / "config"
            original.write_bytes(b"old")
            route = base / "link"
            route.symlink_to(original)
            with self.assertRaises(ValueError):
                loopback.put(route, b"unsafe")
            self.assertEqual(original.read_bytes(), b"old")
            with self.assertRaises(ValueError):
                loopback.put(original, b"unsafe", expected=b"changed")
            self.assertEqual(original.read_bytes(), b"old")

    def test_arguments(self):
        for name, home, port in [
            ("a\nHost *", "/home/demo", 51222),
            ("ok", "/a b", 51222),
            ("ok", "/home/demo", 22),
        ]:
            with self.assertRaises(ValueError):
                loopback.configs(Path(home), name, port)
