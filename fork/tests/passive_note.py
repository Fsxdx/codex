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


if __name__ == "__main__":
    run(sys.argv[1])
