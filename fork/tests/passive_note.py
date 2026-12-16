"""Check actual model input, projected history and receipt replay in a disposable profile."""

import json
import re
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


def live(binary):
    fixture.BINARY = Path(binary).absolute()
    tag = uuid.uuid4().hex
    word = uuid.uuid4().hex
    result = "returned-" + word

    def respond(calls):
        def tool(name, **args):
            return {
                "type": "function_call",
                "name": name,
                "call_id": "job" + str(len(calls)),
                "arguments": json.dumps(args),
            }

        def answer(text):
            return {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            }

        if len(calls) == 1:
            return tool(
                "exec_command",
                cmd="read -r line && printf 'received-%s' \"$line\"",
                login=False,
                tty=True,
                yield_time_ms=250,
            )
        if len(calls) == 2:
            return answer("waiting")
        if len(calls) == 3:
            history = str(calls[-1]["input"])
            found = re.search(r"session ID (\d+)", history)
            if not found or tag not in history:
                return answer("missing terminal or task")
            return tool(
                "write_stdin",
                session_id=int(found[1]),
                chars=word + "\n",
                yield_time_ms=1000,
            )
        if len(calls) == 4:
            return answer(
                result
                if "received-" + word in str(calls[-1]["input"])
                else "wrong terminal"
            )
        return answer("ordinary reply")

    with (
        fixture.isolated(respond) as (home, calls, daemon, _),
        patch.object(
            fleet, "SOCK", home / ".codex/app-server-control/app-server-control.sock"
        ),
        patch.object(hub, "DB", home / "test.sqlite"),
        patch.dict(hub.HOSTS, {"east": "east"}),
    ):
        tid = fixture.start(home)
        assert len(calls) == 2, len(calls)
        task = {
            "op": "continue",
            "mode": "task",
            "host": "mac",
            "thread_id": tid,
            "message": tag,
            "message_id": str(uuid.uuid4()),
            "seconds": 0,
        }
        sent = hub.route("east", task)
        reply = hub.route(
            "east", {"op": "wait", "message_id": sent["message_id"], "seconds": 24}
        )
        assert (
            reply["status"] == "completed"
            and reply["agent"] == result
            and reply["thread_id"] == tid
        ), reply
        assert hub.route("east", task) == reply
        with fixture.client(home) as rpc:
            turns = rpc("thread/read", threadId=tid, includeTurns=True)["thread"][
                "turns"
            ]
            assert turns[-1]["id"] == reply["turn_id"] and len(calls) == 4
            assert not any(
                i["type"] in ("userMessage", "agentMessage") for i in turns[-1]["items"]
            ), turns[-1]
            assert not rpc("thread/queue/list", threadId=tid, limit=1)["data"]
            assert [
                x["id"] for x in rpc("thread/list", currentAccountOnly=True)["data"]
            ] == [tid]
            rpc("turn/start", threadId=tid, input=[{"type": "text", "text": "check"}])
            for _ in range(60):
                turns = rpc("thread/read", threadId=tid, includeTurns=True)["thread"][
                    "turns"
                ]
                if len(turns) >= 3 and turns[-1]["status"] == "completed":
                    break
                time.sleep(0.1)
            assert result in str(calls[-1]["input"]) and tag in str(calls[-1]["input"])
            assert (
                "ordinary reply" in str(turns[-1])
                and result not in str(turns)
                and tag not in str(turns)
            )
            print(
                "PASS original terminal, one receipt, no Fleet messages, next user turn visible"
            )
        daemon("stop")
        daemon("start")
        with fixture.client(home) as rpc:
            t = rpc("thread/read", threadId=tid, includeTurns=True)["thread"]
            assert tag not in str(t["turns"]) and result not in str(t["turns"])
            print("PASS no Fleet prose after restart")


if __name__ == "__main__":
    run(sys.argv[1])
    live(sys.argv[1])
