"""Check actual model input, projected history and receipt replay in a disposable profile."""

import json
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "fleet"), str(root / "operation-wait")]
import fleet
import hub
import test_restart as fixture


def run(binary):
    fixture.BINARY = Path(binary).absolute()
    with (
        fixture.isolated() as (home, calls, daemon, _),
        patch.object(
            fleet, "SOCK", home / ".codex/app-server-control/app-server-control.sock"
        ),
        patch.object(hub, "DB", home / "test.sqlite"),
        patch.dict(hub.HOSTS, {"east": "east"}),
    ):
        tid = fixture.start(home)
        marker = uuid.uuid4().hex
        req = {
            "op": "send",
            "host": "mac",
            "thread_id": tid,
            "message": marker,
            "message_id": str(uuid.uuid4()),
            "seconds": 25,
        }
        # Prior versions of the peer did not specify a delivery mode.
        result = hub.route("east", req)
        assert result["status"] == "noted" and not result["turn_id"], result
        assert hub.route("east", req) == result
        time.sleep(1)
        with fixture.client(home) as rpc:
            turns = rpc("thread/read", threadId=tid, includeTurns=True)["thread"][
                "turns"
            ]
            assert len(calls) == len(turns) == 1 and marker not in str(turns)
        daemon("stop")
        daemon("start")
        with fixture.client(home) as rpc:
            rpc("thread/resume", threadId=tid, excludeTurns=True)
            rpc("turn/start", threadId=tid, input=[{"type": "text", "text": "next"}])
            for _ in range(60):
                turns = rpc("thread/read", threadId=tid, includeTurns=True)["thread"][
                    "turns"
                ]
                if len(turns) >= 2 and turns[-1]["status"] == "completed":
                    break
                time.sleep(0.2)
            assert (
                len(calls) == len(turns) == 2
                and turns[-1]["status"] == "completed"
                and marker not in str(turns)
            )
            items = [i for i in calls[-1]["input"] if marker in json.dumps(i)]
            assert len(items) == 1 and items[0]["type"] == "agent_message", items
            print(
                "PASS passive status, no extra turn, single delivery after daemon restart"
            )

            tag = uuid.uuid4().hex
            task = dict(
                req,
                op="delegate",
                mode="task",
                message=tag,
                message_id=str(uuid.uuid4()),
                seconds=0,
            )
            sent = hub.route("east", task)
            reply = hub.route(
                "east", {"op": "wait", "message_id": sent["message_id"], "seconds": 20}
            )
            assert (
                reply["status"] == "completed"
                and reply["agent"] == "done"
                and reply["context_updated"]
            ), reply
            assert hub.route("east", task) == reply
            assert (
                len(calls) == 3
                and tag in str(calls[-1]["input"])
                and marker in str(calls[-1]["input"])
            )
            assert (
                rpc("thread/read", threadId=tid, includeTurns=True)["thread"]["turns"]
                == turns
            )
            assert not rpc("thread/queue/list", threadId=tid, limit=1)["data"]
            assert [
                x["id"] for x in rpc("thread/list", currentAccountOnly=True)["data"]
            ] == [tid]
            rpc("turn/start", threadId=tid, input=[{"type": "text", "text": "check"}])
            for _ in range(60):
                if len(calls) >= 4:
                    break
                time.sleep(0.1)
            items = [i for i in calls[-1]["input"] if tag in str(i)]
            assert (
                len(calls) == 4
                and len(items) == 1
                and items[0]["type"] == "agent_message"
                and "done" in str(items)
            )
            print(
                "PASS silent task, inherited context, receipt replay, unchanged history, queue and list"
            )
        daemon("stop")
        daemon("start")
        with patch.object(fleet, "other_writer", return_value=True):
            result = hub.route(
                "east", dict(task, message_id=str(uuid.uuid4()), seconds=20)
            )
            assert (
                result["status"] == "completed"
                and result["snapshot_only"]
                and not result["context_updated"]
            ), result
            print("PASS snapshot for a thread owned elsewhere")


if __name__ == "__main__":
    run(sys.argv[1])
