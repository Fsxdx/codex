"""A restored watch must return once, to its original owner only."""

import json
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import recovery as r

TID = "01a2704a-0000-7000-9000-000000000001"
OTHER = "01a2704a-0000-7000-9000-000000000002"
KEY = "01990000-0000-7000-8000-000000000003"
PREFIX = "rollout-2026-12-17T17-00-00-"


def compress_for_test(path):
    """Match Codex's cold on-disk representation in a temporary profile."""
    data = path.read_bytes()
    try:
        from compression import zstd
    except ImportError:
        data = subprocess.check_output(["/usr/bin/zstd", "-q", "-c"], input=data)
    else:
        data = zstd.compress(data)
    cold = path.with_suffix(".jsonl.zst")
    cold.write_bytes(data)
    path.unlink()
    return cold


class History(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.enterContext(patch.multiple(r, HOME=home, ROOT=home, DB=home / "db"))
        self.files = home / "sessions" / "2026" / "12" / "17"
        self.files.mkdir(parents=True)
        self.file = self.files / (PREFIX + TID + "_" + OTHER + ".jsonl")
        self.meta = {"type": "session_meta", "payload": {"id": TID}}
        self.file.write_text(json.dumps(self.meta) + "\n")

    def test_canonical_and_reverted_history(self):
        self.assertTrue(r.same_history(self.file, TID))
        standard = self.file.with_name(PREFIX + TID + ".jsonl")
        standard.write_bytes(self.file.read_bytes())
        self.assertTrue(r.same_history(standard, TID))
        for name in [
            OTHER + "_" + TID,
            TID + "_invalid",
            TID + "_",
            "X" + TID,
            TID + "_" + OTHER + "_" + TID,
        ]:
            wrong = self.file.with_name(PREFIX + name + ".jsonl")
            wrong.write_bytes(self.file.read_bytes())
            self.assertFalse(r.same_history(wrong, TID), name)
        wrong = self.file.parent.parent.parent.parent.parent / self.file.name
        wrong.write_bytes(self.file.read_bytes())
        self.assertFalse(r.same_history(wrong, TID))
        self.file.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": OTHER}}) + "\n"
        )
        self.assertFalse(r.same_history(self.file, TID))

    def test_reject_second_uuid_and_metadata_mismatch(self):
        self.assertFalse(r.same_history(self.file, OTHER))
        bad = self.file.with_name(PREFIX + TID + ".jsonl")
        bad.symlink_to(self.file)
        self.assertFalse(r.same_history(bad, TID))

    def test_command_log_containing_the_receipt_does_not_confirm(self):
        record = {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "read-log",
                "output": r.marker(KEY),
            },
        }
        with self.file.open("a") as out:
            out.write(json.dumps(record) + "\n")
        self.assertFalse(r.recorded(self.file, KEY))

    def test_only_real_completion_confirms_unpaired_result(self):
        prefix = "Background session 4 exited with code 0. Output tail:\n"

        def append(output):
            payload = {
                "type": "function_call_output",
                "name": "exec_command",
                "output": output,
            }
            with self.file.open("a") as out:
                out.write(
                    json.dumps({"type": "response_item", "payload": payload}) + "\n"
                )

        for fake in [
            prefix + "Log of pending watch: " + r.marker(KEY) + "\n",
            prefix + "file ready " + r.marker(KEY) + "\nextra log",
            prefix + "file failed " + r.marker(KEY) + "\n",
            r.marker(KEY) + ' {"unrelated":1}',
        ]:
            append(fake)
            self.assertFalse(r.recorded(self.file, KEY), fake)
        append(prefix + "file ready " + r.marker(KEY) + "\n")
        self.assertTrue(r.recorded(self.file, KEY))

    def test_marker_command_must_be_executed(self):
        for command in [
            "echo python3 wait.py --durable && cat old.log",
            "echo python3 wait.py --durable file f",
            "cat old.log # wait.py --durable",
            "cat old.log | grep python3 wait.py --durable",
        ]:
            self.assertFalse(r.watch_command(command), command)
        for command in [
            "python3 -B wait.py --durable file f",
            "cd /tmp && python3 ./wait.py --durable file f",
            "env PATH=/bin /usr/bin/python3 -Es /tmp/wait.py --durable file f",
            "exec /tmp/wait.py --durable file f",
        ]:
            self.assertTrue(r.watch_command(command), command)

    def test_busy_or_queued_or_wrong_account_is_never_restarted(self):
        for state, queue, visible, locked in [
            ("active", False, True, False),
            ("idle", True, True, False),
            ("notLoaded", False, False, False),
            ("notLoaded", False, True, True),
        ]:
            with self.subTest(
                state=state, queued=queue, visible=visible, locked=locked
            ):
                self.simulate(state, queue, visible, locked, receipt=False)

    def test_inline_receipt_requires_matching_wait_command(self):
        output = "Output:\nfile ready " + r.marker(KEY) + "\n"

        def append(payload):
            with self.file.open("a") as out:
                out.write(
                    json.dumps({"type": "response_item", "payload": payload}) + "\n"
                )

        command = {
            "type": "function_call",
            "name": "exec_command",
            "call_id": "watch",
            "arguments": json.dumps({"cmd": "python3 wait.py --durable file f"}),
        }
        pair = {"type": "function_call_output", "call_id": "watch", "output": output}
        append(
            dict(
                command,
                arguments=json.dumps({"cmd": "cat previous_results"}),
                call_id="read",
            )
        )
        append(dict(pair, call_id="read"))
        append(
            dict(
                command,
                arguments=json.dumps(
                    {"cmd": "cat previous_results # wait.py --durable"}
                ),
                call_id="log",
            )
        )
        append(dict(pair, call_id="log"))
        append(command)
        append(dict(pair, call_id="other"))
        append(dict(pair, output="Log: " + output.replace("\n", " ")))
        self.assertFalse(r.recorded(self.file, KEY))
        append(pair)
        self.assertTrue(r.recorded(self.file, KEY))
        append(
            dict(
                pair,
                output="Output:\nyt abc check_error MCP exit 3 "
                + r.marker(OTHER)
                + "\n",
            )
        )
        self.assertTrue(r.recorded(self.file, OTHER))

        # A quick automatic check can finish in the first exec_command response.
        auto = "00000000-0000-4000-8000-000000000022"
        result = dict(pair, call_id="auto", output=output.replace(KEY, auto))
        append(
            dict(
                command,
                call_id="log2",
                arguments=json.dumps({"cmd": "echo python3 wait.py file f"}),
            )
        )
        append(dict(result, call_id="log2"))
        self.assertFalse(r.recorded(self.file, auto))
        append(
            dict(
                command,
                call_id="auto",
                arguments=json.dumps({"cmd": "python3 wait.py --interval 5 file f"}),
            )
        )
        append(result)
        self.assertTrue(r.recorded(self.file, auto))

    def test_already_delivered_is_confirmed_in_reverted_history(self):
        self.simulate("notLoaded", False, True, False, receipt=True)

    def test_compressed_receipt_does_not_resume_or_redeliver(self):
        self.simulate("notLoaded", False, True, False, receipt=True, cold=True)
        self.assertFalse(self.file.exists())

    def test_compressed_wrong_id_and_symlink_are_rejected(self):
        self.file.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": OTHER}}) + "\n"
        )
        cold = compress_for_test(self.file)
        self.assertFalse(r.same_history(self.file, TID))
        cold.unlink()
        self.file.write_text(json.dumps(self.meta) + "\n")
        compress_for_test(self.file)
        real = cold.rename(cold.with_name("elsewhere.zst"))
        cold.symlink_to(real)
        self.assertFalse(r.same_history(self.file, TID))

    def test_wait_defers_while_the_account_switch_lock_is_held(self):
        with r.account_guard():
            self.assertFalse((r.HOME / "account-profiles").exists())
        vault = r.HOME / "account-profiles"
        vault.mkdir(mode=0o700)
        key = vault / ".lock"
        key.touch(mode=0o600)
        with key.open("rb") as switcher:
            r.fcntl.flock(switcher, r.fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError), r.account_guard():
                self.fail("attempted to deliver during a switch")
        with (
            r.account_guard(),
            key.open("rb") as switcher,
            self.assertRaises(BlockingIOError),
        ):
            r.fcntl.flock(switcher, r.fcntl.LOCK_EX | r.fcntl.LOCK_NB)

    def test_login_change_notification_during_queue_check_aborts_delivery(self):
        ws = Mock()
        ws.recv.side_effect = [
            json.dumps({"id": 1, "result": {}}),
            json.dumps(
                {
                    "method": "account/updated",
                    "params": {"reason": "workspaceRoutingReady"},
                }
            ),
            json.dumps({"id": 2, "result": {"data": [{"id": TID}]}}),
            json.dumps(
                {
                    "method": "account/updated",
                    "params": {"authMode": "chatgpt", "planType": "plus"},
                }
            ),
            json.dumps({"id": 3, "result": {"data": []}}),
        ]
        rpc = r.RPC(ws)
        rpc.call("thread/list", currentAccountOnly=True, includedThreadIds=[TID])
        with self.assertRaisesRegex(RuntimeError, "account"):
            rpc.call("thread/queue/list", threadId=TID)

    def test_owner_changed_during_last_queue_check(self):
        for parent in [None, OTHER]:
            with self.subTest(parent=parent):
                note = self.simulate(
                    "idle",
                    False,
                    True,
                    False,
                    False,
                    parent=parent,
                    listed_parent=parent,
                    change_at_queue=True,
                )
                self.assertEqual(note, "not visible to current account")

    def test_child_owner_changed_after_resume(self):
        for parent in [None, OTHER]:
            with self.subTest(parent=parent):
                note = self.simulate(
                    "notLoaded",
                    False,
                    True,
                    False,
                    False,
                    parent=parent,
                    listed_parent=parent,
                    change_after_resume=True,
                )
                self.assertEqual(note, "not visible to current account")

    def test_side_chat_recovery_checks_exact_relation_and_account(self):
        for visible, relation, reason in [
            (True, OTHER, "queued input"),
            (True, KEY, "not visible to current account"),
            (False, OTHER, "not visible to current account"),
        ]:
            with self.subTest(visible=visible, relation=relation):
                result = self.simulate(
                    "notLoaded",
                    True,
                    visible,
                    False,
                    False,
                    parent=OTHER,
                    listed_parent=relation,
                )
                self.assertEqual(result, reason)

    def simulate(
        self,
        state,
        queue,
        visible,
        locked,
        receipt,
        cold=False,
        parent=None,
        listed_parent=None,
        change_after_resume=False,
        change_at_queue=False,
    ):
        try:
            from websockets.sync.client import unix_connect  # noqa: F401
        except ImportError:
            self.skipTest("requires websockets")
        thread = {"id": TID, "path": str(self.file), "status": {"type": state}}
        if parent:
            thread["attachedToThreadId"] = parent
        calls = []

        def reply(method, **kwargs):
            calls.append(method)
            if method == "thread/read":
                return {"thread": thread}
            if method == "thread/list":
                self.assertIs(kwargs["currentAccountOnly"], True)
                self.assertEqual(kwargs["includedThreadIds"], [TID])
                self.assertEqual(kwargs.get("attachedToThreadId"), parent)
                if change_after_resume and "thread/resume" in calls:
                    return {"data": []}
                if change_at_queue and calls.count("thread/queue/list") >= 2:
                    return {"data": []}
                listed = dict(thread, attachedToThreadId=listed_parent)
                return {"data": [listed] if visible else []}
            if change_after_resume and method == "thread/resume":
                return {"thread": dict(thread, status={"type": "idle"})}
            if method == "thread/queue/list":
                return {"data": [{}] if queue else []}
            raise AssertionError(method)

        if receipt:
            record = {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "name": "exec_command",
                    "output": r.marker(KEY)
                    + ' {"kind": "file", "status": "ready", "exit_code": 0}'
                    + " Restored wait. Verify the operation in this thread and continue. Do not resubmit.",
                },
            }
            with self.file.open("a") as out:
                out.write(json.dumps(record) + "\n")
        if cold:
            compress_for_test(self.file)
        with (
            closing(r.db()) as c,
            patch("websockets.sync.client.unix_connect"),
            patch.object(r, "RPC") as rpc,
            patch.object(r, "writer", return_value=locked),
        ):
            rpc.return_value.call.side_effect = reply
            c.execute(
                "INSERT OR REPLACE INTO watches(id,tid,fingerprint,spec,deadline,interval,due,state,changed) VALUES(?,?,'f','{}',0,10,0,'ready',1)",
                (KEY, TID),
            )
            r.deliver(c, c.execute("select * from watches").fetchone(), "test")
            row = c.execute("select * from watches").fetchone()
            self.assertEqual(row["state"], "delivered" if receipt else "ready")
            self.assertNotEqual(row["note"], "unverified rollout")
            self.assertNotIn("turn/start", calls)
            self.assertEqual(calls.count("thread/resume"), int(change_after_resume))
            return row["note"]
