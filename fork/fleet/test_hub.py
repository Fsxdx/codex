import sqlite3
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
        if method == "thread/fork":
            return {
                "thread": {
                    "id": str(uuid.uuid4()),
                    "status": {"type": "idle"},
                    "forkedFromId": self.tid,
                    "ephemeral": True,
                }
            }
        if method == "turn/start":
            turn = str(uuid.uuid4())

            def done(tid, turn, text):
                return {
                    "method": "turn/completed",
                    "params": {
                        "threadId": tid,
                        "turn": {
                            "id": turn,
                            "status": "completed",
                            "items": [{"type": "agentMessage", "text": text}],
                        },
                    },
                }

            self.c.events.extend(
                [
                    {
                        "id": 7,
                        "method": "item/commandExecution/requestApproval",
                        "params": {"threadId": self.tid, "turnId": str(uuid.uuid4())},
                    },
                    {
                        "id": 6,
                        "method": "item/commandExecution/requestApproval",
                        "params": {
                            "threadId": kwargs["threadId"],
                            "turnId": str(uuid.uuid4()),
                        },
                    },
                    done(self.tid, turn, "wrong chat"),
                    done(kwargs["threadId"], str(uuid.uuid4()), "wrong turn"),
                    done(kwargs["threadId"], turn, kwargs["clientUserMessageId"]),
                ]
            )
            return {"turn": {"id": turn}}
        if method in ("thread/unsubscribe", "thread/inject_items", "turn/interrupt"):
            return {}
        raise AssertionError(method)

    def test_exact_reply_and_receipt_ownership(self):
        self.c.request.side_effect = self.fake
        for source, dst in [("east", "mac"), ("mac", "east")]:
            req = dict(self.req, host=dst, message_id=str(uuid.uuid4()), seconds=4)
            x = hub.route(source, req)
            self.assertEqual(x["status"], "completed", x)
            self.assertEqual(x["agent"], req["message_id"])
            self.assertEqual(hub.route(source, req), x)
            with self.assertRaises(ValueError):
                hub.route(
                    "west",
                    {"op": "wait", "source": source, "message_id": x["message_id"]},
                )
        children = [
            a.kwargs["threadId"]
            for a in self.c.request.call_args_list
            if a.args[0] == "turn/start"
        ]
        self.assertEqual(len(children), 2)
        self.assertEqual(len(set(children)), 2)
        self.assertNotIn(self.tid, children)
        with self.assertRaises(ValueError):
            hub.route("east", dict(self.req, host="local", source="mac"))

    def test_approval_stops_only_the_fork(self):
        def approval(method, **params):
            if method == "turn/start":
                self.c.events.append(
                    {"id": 8, "method": "item/commandExecution/requestApproval"}
                )
            return self.fake(method, **params)

        self.c.request.side_effect = approval
        result = hub.route("east", dict(self.req, seconds=4))
        self.assertEqual(result["status"], "needs_input")
        targets = [
            a.kwargs["threadId"]
            for a in self.c.request.call_args_list
            if a.args[0] == "turn/interrupt"
        ]
        self.assertEqual(len(targets), 1)
        self.assertNotIn(self.tid, targets)

    def test_stale_client_cannot_reopen_visible_queue(self):
        for tid in (self.tid, None):
            mid = str(uuid.uuid4())
            with hub.db() as con:
                con.execute(
                    "INSERT INTO receipts VALUES (?,?,?,?,?,?,?)",
                    (mid, "mac", "east", tid, None, "pending", 1),
                )
            if tid:
                with self.assertRaises(sqlite3.IntegrityError):
                    hub.update(mid, self.tid, None, "delivery_unknown")
            else:
                hub.update(mid, self.tid, None, "delivery_unknown")
                self.assertEqual(hub.receipt("mac", mid)["state"], "delivery_unknown")

    def test_legacy_task_receipt_still_resolves(self):
        mid = self.req["message_id"]
        with hub.db() as con:
            con.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?,?,?)",
                (mid, "east", "mac", self.tid, None, "queued", 1),
            )
        self.c.request.return_value = {
            "data": [
                {
                    "id": str(uuid.uuid4()),
                    "status": "completed",
                    "items": [
                        {"type": "userMessage", "clientId": mid, "content": []},
                        {"type": "agentMessage", "text": "old reply"},
                    ],
                }
            ]
        }
        self.assertEqual(
            hub.route("east", {"op": "wait", "message_id": mid})["agent"], "old reply"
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
