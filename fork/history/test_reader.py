import json
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import reader

SOURCE, OTHER, TID, TURN = (str(uuid4()) for _ in range(4))


def request(text="a &amp; b", sender=SOURCE):
    return {
        "type": "functionCallOutput",
        "namespace": "codex_app",
        "name": "send_message_to_thread",
        "output": f"<codex_delegation>\n<source_thread_id>{sender}</source_thread_id>\n<input>{text}</input>\n</codex_delegation>",
    }


def response(text="verified", **args):
    return dict(type="agentMessage", text=text, **args)


def turn(*items, status="completed", tid=TURN):
    return {"id": tid, "status": status, "items": items}


class Reader(unittest.TestCase):
    def setUp(self):
        config = patch.object(reader, "host_config", return_value={})
        self.settings = config.start()
        self.addCleanup(config.stop)

    def test_links_keep_the_ssh_destination_and_child_id(self):
        self.settings.return_value = {
            "desktopSelf": "desk",
            "desktopHostIds": {
                "desk": "remote-ssh-discovered:my-mac",
                "east": "remote-ssh-codex-managed:" + OTHER,
            },
        }
        for alias, encoded in [
            ("local", "remote-ssh-discovered%3Amy-mac"),
            ("east", "remote-ssh-codex-managed%3A" + OTHER),
        ]:
            with (
                self.subTest(alias=alias),
                patch.object(
                    reader.sys,
                    "argv",
                    ["reader", "list", "--host", alias, "--search", "demo"],
                ),
                patch.object(reader, "connect") as conn,
            ):
                api = conn.return_value.__enter__.return_value
                api.pages.return_value = [{"id": TID, "attachedToThreadId": SOURCE}]
                (result,) = reader.main()
                self.assertEqual(
                    result["desktopLink"], f"codex://threads/{TID}?hostId={encoded}"
                )
                self.assertEqual(result["attachedToThreadId"], SOURCE)

    def test_missing_destinations_never_suggest_a_local_link(self):
        config = {"desktopHostIds": {"desk": "remote-ssh-discovered:my-mac"}}
        self.settings.return_value = config
        for action in ("read", "terminal"):
            for alias in ("local", "east"):
                with (
                    self.subTest(action=action, alias=alias),
                    patch.object(
                        reader.sys, "argv", ["reader", action, TID, "--host", alias]
                    ),
                    patch.object(reader, "connect") as conn,
                ):
                    api = conn.return_value.__enter__.return_value
                    api.turns.return_value = []
                    api.pages.return_value = []
                    self.assertIsNone(reader.main()["desktopLink"])
        for invalid in ("unknown", "local", None, ["desk"]):
            with self.assertRaises(reader.Refused):
                reader.desktop_ids(dict(config, desktopSelf=invalid))

    def test_link_rejects_a_malformed_thread_id(self):
        self.settings.return_value = {
            "desktopSelf": "desk",
            "desktopHostIds": {"desk": "remote-ssh-discovered:my-mac"},
        }
        with (
            patch.object(reader.sys, "argv", ["reader", "list"]),
            patch.object(reader, "connect") as conn,
        ):
            api = conn.return_value.__enter__.return_value
            api.pages.return_value = [{"id": TID + "?hostId=local"}]
            with self.assertRaises((ValueError, reader.Refused)):
                reader.main()

    def test_desktop_ids_do_not_confer_ssh_access(self):
        ids = {
            "east": "remote-ssh-discovered:east.example.org",
            "west": "remote-ssh-codex-managed:" + TID,
        }
        data = {"desktopHostIds": ids, "peers": [], "addresses": {}}
        self.assertEqual(reader.peers(data), {})
        self.assertEqual(reader.desktop_ids(data), ids)
        with (
            patch.object(reader.sys, "argv", ["reader", "hosts", "--desktop"]),
            patch.object(reader, "host_config", return_value=data),
            patch.object(reader, "connect") as conn,
        ):
            self.assertEqual(reader.main(), ids)
            conn.assert_not_called()
        for invalid in (
            {"local": ids["east"]},
            {"east": "local"},
            {"east": ids["west"], "west": ids["west"]},
            {"east": "remote-ssh-codex-managed:no-id"},
            {"east": "remote-ssh-discovered:east\nother"},
        ):
            with self.assertRaises(reader.Refused):
                reader.desktop_ids(dict(data, desktopHostIds=invalid))

    def test_limit_counts_chats_across_rollout_pages(self):
        # A reverted conversation may have multiple histories with the same ID.
        with (
            patch.object(reader.sys, "argv", ["reader", "list", "--limit", "2"]),
            patch.object(reader, "connect") as conn,
        ):
            api = conn.return_value.__enter__.return_value
            api.pages.return_value = iter(
                [
                    {"id": TID, "updatedAt": 120, "name": "same title"},
                    {"id": TID, "updatedAt": 113, "name": "same title"},
                    {"id": OTHER, "updatedAt": 80, "name": "same title"},
                ]
            )
            data = reader.main()
            self.assertEqual(
                [(x["id"], x["updatedAt"]) for x in data], [(TID, 120), (OTHER, 80)]
            )
            self.assertEqual(api.pages.call_args.kwargs["sortDirection"], "desc")

    def test_named_search_includes_side_chats_and_preserves_parent(self):
        with (
            patch.object(reader.sys, "argv", ["reader", "list", "--search", "demo"]),
            patch.object(reader, "connect") as conn,
        ):
            api = conn.return_value.__enter__.return_value
            api.pages.return_value = [{"id": TID, "attachedToThreadId": SOURCE}]
            result = reader.main()
            self.assertTrue(api.pages.call_args.kwargs["includeAttachedThreads"])
            self.assertEqual(result[0]["attachedToThreadId"], SOURCE)

    def test_parent_listing_excludes_unrelated_chats(self):
        with (
            patch.object(
                reader.sys, "argv", ["reader", "list", "--attached-to", SOURCE]
            ),
            patch.object(reader, "connect") as conn,
        ):
            api = conn.return_value.__enter__.return_value
            api.pages.return_value = [
                {"id": TID, "attachedToThreadId": SOURCE},
                {"id": OTHER},
            ]
            self.assertEqual([x["id"] for x in reader.main()], [TID])
            self.assertEqual(api.pages.call_args.kwargs["attachedToThreadId"], SOURCE)
            self.assertFalse(api.pages.call_args.kwargs.get("includeAttachedThreads"))

    def test_child_requires_its_own_scope_and_exact_parent(self):
        for parent in (SOURCE, OTHER, None):
            ws = Mock()
            ws.recv.side_effect = [
                json.dumps({"id": 1, "result": {"data": []}}),
                json.dumps(
                    {
                        "id": 2,
                        "result": {"data": [{"id": TID, "attachedToThreadId": parent}]},
                    }
                ),
            ]
            api = reader.Reader(ws)
            if parent == SOURCE:
                self.assertEqual(api.include(TID, SOURCE)["id"], TID)
            else:
                with self.assertRaises(reader.Refused):
                    api.include(TID, SOURCE)
            for call in ws.send.call_args_list:
                request = json.loads(call.args[0])
                self.assertEqual(request["method"], "thread/list")
                params = request["params"]
                self.assertEqual(params["attachedToThreadId"], SOURCE)
                self.assertTrue(params["currentAccountOnly"])
                self.assertEqual(params["includedThreadIds"], [TID])

    def test_limit_zero_is_invalid(self):
        with (
            patch.object(reader.sys, "argv", ["reader", "list", "--limit", "0"]),
            patch("sys.stderr"),
            patch.object(reader, "connect") as conn,
            self.assertRaises(SystemExit),
        ):
            reader.main()
        conn.assert_not_called()

    def test_denies_all_writes_or_unknown_routes(self):
        ws = Mock()
        r = reader.Reader(ws)
        for method in [
            "turn/start",
            "thread/resume",
            "thread/unsubscribe",
            "thread/name/set",
            "account/read",
            "foo",
        ]:
            with self.assertRaises(reader.Refused):
                r.ask(method)
        ws.send.assert_not_called()
        for bad in ["-oProxyCommand=echo", "host/other", "127.0.0.1:22", "z\nx"]:
            with self.assertRaises(reader.Refused):
                reader.peers({"peers": ["peer"], "addresses": {"peer": bad}})
        self.assertEqual(
            reader.peers(
                {"peers": ["test"], "addresses": {"test": "host", "unused": "other"}}
            ),
            {"test": "host"},
        )

    def test_no_attach_or_other_account(self):
        ws = Mock()
        ws.recv.side_effect = [
            json.dumps({"id": i, "result": {"data": []}}) for i in [1, 2]
        ]
        with self.assertRaises(reader.Refused):
            reader.Reader(ws).include(TID)
        for call in ws.send.call_args_list:
            m = json.loads(call.args[0])
            self.assertEqual(m["method"], "thread/list")
            self.assertTrue(m["params"]["currentAccountOnly"])
            self.assertEqual(m["params"]["includedThreadIds"], [TID])

    def test_pagination_mismatch_fails_closed(self):
        r = reader.Reader(Mock())
        with (
            patch.object(r, "ask", return_value={"data": [1], "nextCursor": "a"}),
            self.assertRaises(reader.Refused),
        ):
            list(r.pages("thread/list"))
        r.ws.recv.return_value = json.dumps({"id": 0, "result": {"thread": {}}})
        with self.assertRaises(reader.Refused):
            r.ask("thread/read", threadId=TID, includeTurns=True)
        self.assertFalse(
            json.loads(r.ws.send.call_args.args[0])["params"]["includeTurns"]
        )

    def test_account_changed_during_read_is_not_a_valid_result(self):
        ws = Mock()
        ws.recv.side_effect = [
            json.dumps(
                {
                    "method": "account/updated",
                    "params": {"reason": "workspaceRoutingReady"},
                }
            ),
            json.dumps({"id": 1, "result": {"data": [{"id": TID}]}}),
            json.dumps(
                {
                    "method": "account/updated",
                    "params": {"authMode": "chatgpt", "reason": None},
                }
            ),
            json.dumps({"id": 2, "result": {"data": [turn(response())]}}),
        ]
        client = reader.Reader(ws)
        client.include(TID)
        with self.assertRaises(reader.Refused):
            list(client.turns(TID, 4))

    def test_recheck_visibility_after_last_page_before_returning_content(self):
        for action, args in [
            ("read", []),
            ("terminal", []),
            ("reply", ["--source", SOURCE, "--turn", TURN]),
        ]:
            with (
                self.subTest(action=action),
                patch.object(reader.sys, "argv", ["reader", action, TID, *args]),
                patch.object(reader, "connect") as conn,
            ):
                api = conn.return_value.__enter__.return_value
                api.include.side_effect = [{"id": TID}, reader.Refused("login changed")]
                api.turns.return_value = [turn(request(), response())]
                api.pages.return_value = []
                with self.assertRaises(reader.Refused):
                    reader.main()

    def test_receipt_requires_verified_source_and_one_final(self):
        t = turn(request(), response("working", phase="commentary"), response())
        self.assertEqual(reader.reply([t], SOURCE, TURN, None)["reply"], "verified")
        self.assertEqual(
            reader.reply([t], SOURCE, None, reader.digest("a & b"))["turn"], TURN
        )
        with self.assertRaises(reader.Refused):
            reader.reply([t], OTHER, TURN, None)
        for bad in [
            turn(request(), request(), response()),
            turn(request(), response(), response()),
            turn(request(), {"type": "userMessage"}, response()),
            turn({"type": "userMessage", "text": str(request())}, response()),
            turn(dict(request(), namespace="other"), response()),
            turn(response(), request()),
            turn(request(), response(), status="interrupted"),
        ]:
            with self.subTest(items=bad["items"]), self.assertRaises(reader.Refused):
                reader.reply([bad], SOURCE, TURN, None)

    def test_watch_pending_ambiguous_and_duplicates(self):
        sig = reader.digest("a & b")
        with self.assertRaises(reader.Pending):
            reader.reply([], SOURCE, None, sig)
        with self.assertRaises(reader.Pending):
            reader.reply([turn(request(), status="inProgress")], SOURCE, TURN, sig)
        with self.assertRaises(reader.Refused):
            reader.reply(
                [turn(request(), response()), turn(request(), response(), tid=OTHER)],
                SOURCE,
                None,
                sig,
            )
        with self.assertRaises(reader.Refused):
            reader.reply([turn(request(), response())], SOURCE, None, None)
        with self.assertRaises(reader.Refused):
            reader.reply(
                [turn(request(), response())], SOURCE, TURN, reader.digest("wrong")
            )
        self.assertEqual(
            reader.reply(
                [
                    turn(request(), response()),
                    turn(request("z"), response("different"), tid=OTHER),
                ],
                SOURCE,
                None,
                sig,
            )["reply"],
            "verified",
        )

    def test_visibility(self):
        data = turn(
            {"type": "reasoning", "text": "private"},
            request(),
            response(),
            {"type": "commandExecution", "aggregatedOutput": "result"},
        )
        self.assertNotIn("private", json.dumps(reader.show(data, False)))
        self.assertNotIn("result", json.dumps(reader.show(data, False)))
        self.assertIn("result", json.dumps(reader.show(data, True)))
