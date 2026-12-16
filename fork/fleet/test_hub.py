import json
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
        sock = patch.object(hub.fleet, "SOCK", Path(tmp.name) / "control" / "test.sock")
        sock.start()
        self.addCleanup(sock.stop)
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
        if method == "thread/queue/list":
            return {"data": []}
        if method == "thread/fleet":
            if "message" in kwargs:
                return {"turnId": str(uuid.uuid4()), "status": "started"}
            return {
                "turnId": kwargs["turnId"],
                "answer": kwargs["messageId"],
                "status": "completed",
            }
        raise AssertionError(method)

    def test_exact_reply_and_receipt_ownership(self):
        self.c.request.side_effect = self.fake
        for source, dst in [("east", "mac"), ("mac", "east")]:
            req = dict(self.req, host=dst, message_id=str(uuid.uuid4()), seconds=4)
            x = hub.route(source, req)
            self.assertEqual(x["status"], "completed", x)
            self.assertEqual(x["agent"], req["message_id"])
            self.assertEqual(hub.route(source, req), x)
            for change in (
                {"message": "different"},
                {"thread_id": str(uuid.uuid4())},
                {"host": "west"},
            ):
                with self.assertRaises(ValueError):
                    hub.route(source, dict(req, **change))
            with self.assertRaises(ValueError):
                hub.route(
                    "west",
                    {"op": "wait", "source": source, "message_id": x["message_id"]},
                )
        targets = [
            a.kwargs["threadId"]
            for a in self.c.request.call_args_list
            if a.args[0] == "thread/fleet" and "message" in a.kwargs
        ]
        self.assertEqual(targets, [self.tid, self.tid])
        with self.assertRaises(ValueError):
            hub.route("east", dict(self.req, host="local", source="mac"))

    def test_uncertain_start_never_resubmitted(self):
        def disconnect(method, **params):
            if method == "thread/fleet":
                raise ConnectionError("lost ack")
            return self.fake(method, **params)

        self.c.request.side_effect = disconnect
        req = dict(self.req, seconds=4)
        self.assertEqual(hub.route("east", req)["status"], "delivery_unknown")
        self.assertEqual(hub.route("east", req)["status"], "delivery_unknown")
        self.assertEqual(
            [x.args[0] for x in self.c.request.call_args_list].count("thread/fleet"), 1
        )

    def test_busy_race_read_reconnect_and_wrong_turn(self):
        starts = reads = 0

        def respond(method, **params):
            nonlocal starts, reads
            if method == "thread/fleet":
                if "message" in params:
                    starts += 1
                    if starts == 1:
                        return {"status": "busy"}
                else:
                    reads += 1
                    if reads == 1:
                        raise ConnectionError("lost connection")
                    return {
                        "turnId": str(uuid.uuid4()),
                        "status": "completed",
                        "answer": "unrelated",
                    }
            return self.fake(method, **params)

        self.c.request.side_effect = respond
        with patch.object(hub, "RETRY_DELAY", 0.01):
            r = hub.route("east", dict(self.req, seconds=4))
        self.assertEqual((starts, reads), (2, 2))
        self.assertEqual(r["status"], "delivery_unknown")
        self.assertNotIn("agent", r)

    def test_interactive_request_does_not_consume_the_observers_reply(self):
        # The owner sees and answers the form. The observer can receive the
        # same server request while it waits for an unrelated RPC response.
        ws = MagicMock()
        outgoing = []
        pending = []

        def send(raw):
            message = json.loads(raw)
            outgoing.append(message)
            method = message["method"]
            params = message["params"]
            if method == "thread/fleet" and "turnId" in params:
                pending.append(
                    {
                        "id": 88,
                        "method": "item/tool/requestUserInput",
                        "params": {"threadId": self.tid, "turnId": params["turnId"]},
                    }
                )
                answer = {"status": "interrupted", "turnId": params["turnId"]}
            else:
                answer = self.fake(method, **params)
            pending.append({"id": message["id"], "result": answer})

        ws.send.side_effect = send
        ws.recv.side_effect = lambda **kw: json.dumps(pending.pop(0))
        self.c = hub.fleet.Client(ws)
        result = hub.route("east", dict(self.req, seconds=4))
        self.assertEqual(result["status"], "interrupted", result)
        self.assertNotIn("agent", result)
        self.assertFalse(any(m["id"] == 88 for m in outgoing))

    def test_locked_writer_times_out_without_copy(self):
        self.c.request.return_value = {
            "thread": {"id": self.tid, "status": {"type": "notLoaded"}}
        }
        with (
            patch.object(hub.fleet, "other_writer", return_value=True),
            patch.object(hub, "ADMISSION_SECONDS", 0.15),
        ):
            r = hub.route("east", dict(self.req, seconds=3))
        self.assertEqual(r["status"], "rejected")
        self.assertEqual(
            {a.args[0] for a in self.c.request.call_args_list}, {"thread/read"}
        )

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
