import uuid
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import MagicMock, patch

import hub


class Messaging(TestCase):
    def setUp(self):
        for name in ("HOSTS", "TARGETS"):
            hosts = patch.object(
                hub, name, {"mac": "local", "east": "east", "west": "west"}
            )
            hosts.start()
            self.addCleanup(hosts.stop)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = patch.object(hub, "DB", Path(tmp.name) / "test.sqlite")
        db.start()
        self.addCleanup(db.stop)
        self.tid = str(uuid.uuid4())
        self.c = MagicMock()
        self.conn = patch.object(
            hub.fleet, "connect", side_effect=lambda h: nullcontext(self.c)
        )
        self.conn.start()
        self.addCleanup(self.conn.stop)
        self.req = {
            "op": "send",
            "mode": "task",
            "thread_id": self.tid,
            "message": "hello",
            "message_id": str(uuid.uuid4()),
            "host": "mac",
        }

    def fake(self, method, **kwargs):
        if method == "thread/read":
            return {"thread": {"id": self.tid, "status": {"type": "idle"}}}
        if method == "thread/queue/add":
            return {}
        if method == "thread/turns/list":
            return {"data": []}
        raise AssertionError(method)

    def test_isolation_and_repeat(self):
        self.c.request.side_effect = self.fake
        x = hub.route("east", self.req)
        self.assertEqual(x["status"], "queued")
        hub.route("east", self.req)
        with self.assertRaises(ValueError):
            hub.route("west", {"op": "wait", "message_id": x["message_id"]})
        self.assertEqual(
            [a.args[0] for a in self.c.request.call_args_list].count(
                "thread/queue/add"
            ),
            1,
        )

    def test_no_shared_turn(self):
        self.c.request.side_effect = self.fake
        for h in ["west", "east"]:
            x = hub.route(h, dict(self.req, message_id=str(uuid.uuid4())))
            self.assertEqual(x["status"], "queued")
        calls = [
            a.kwargs["clientUserMessageId"]
            for a in self.c.request.call_args_list
            if a.args[0] == "thread/queue/add"
        ]
        self.assertEqual(len(set(calls)), 2)

    def test_exact_reply(self):
        self.c.request.side_effect = self.fake
        x = hub.route("east", self.req)
        self.c.request.side_effect = None

        def entry(mid, body):
            return {
                "id": str(uuid.uuid4()),
                "status": "completed",
                "items": [
                    {"type": "userMessage", "clientId": mid, "content": []},
                    {"type": "agentMessage", "text": body},
                ],
            }

        self.c.request.return_value = {
            "data": [entry("other", "wrong"), entry(x["message_id"], "mine")]
        }
        self.assertEqual(
            hub.route("east", {"op": "wait", "message_id": x["message_id"]})["agent"],
            "mine",
        )

    def test_mac_uses_queue_and_peer_cannot_claim_mac(self):
        self.c.request.side_effect = self.fake
        x = hub.route("mac", dict(self.req, host="east"))
        self.assertEqual(x["status"], "queued")
        with self.assertRaises(ValueError):
            hub.route(
                "west", {"op": "wait", "source": "mac", "message_id": x["message_id"]}
            )
        with self.assertRaises(ValueError):
            hub.route("east", dict(self.req, host="local", source="mac"))
        req = self.c.request.call_args
        self.assertEqual(req.args[0], "thread/queue/add")
        self.assertIn("Fleet · mac", req.kwargs["input"][0]["text"])
        self.assertEqual(
            hub.route("mac", {"op": "wait", "message_id": x["message_id"]})["status"],
            "queued",
        )

    def test_no_visible_fallback_after_lost_note_ack(self):
        def disconnect(method, **params):
            if method == "thread/inject_items":
                raise ConnectionError("lost reply")
            return self.fake(method, **params)

        self.c.request.side_effect = disconnect
        req = dict(self.req, op="note", mode="note")
        self.assertEqual(hub.route("east", req)["status"], "note_unknown")
        self.assertEqual(hub.route("east", req)["status"], "note_unknown")
        self.assertEqual(
            [x.args[0] for x in self.c.request.call_args_list],
            ["thread/read", "thread/inject_items"],
        )

    def test_scope(self):
        for req in (
            dict(self.req, host="other"),
            dict(self.req, host="west"),
            dict(self.req, op="command/exec"),
            dict(self.req, op="read"),
        ):
            with self.assertRaises(ValueError):
                hub.route("west", req)
        self.c.request.assert_not_called()


if __name__ == "__main__":
    main()
