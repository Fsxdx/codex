"""Verify old-chat ownership, continuity and queue state using a disposable profile only."""

import argparse
import json
import queue
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "operation-wait"))
import test_restart as fixture


@contextmanager
def local_session(binary, home, env):
    assert home.name.startswith("ow-") and Path(env["CODEX_HOME"]) == home / ".codex"
    events = queue.Queue()
    with subprocess.Popen(
        [binary, "app-server"],
        env=env,
        cwd=home,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as process:

        def read():
            for line in process.stdout:
                events.put(json.loads(line))

        def event(predicate):
            end = time.monotonic() + 20
            while True:
                message = events.get(timeout=max(0, end - time.monotonic()))
                if "error" in message or message.get("method") == "error":
                    raise RuntimeError(str(message)[:300])
                if predicate(message):
                    return message

        def rpc(number, method, **params):
            data = {"id": number, "method": method, "params": params}
            process.stdin.write(json.dumps(data) + "\n")
            process.stdin.flush()
            return event(lambda o: o.get("id") == number)["result"]

        try:
            threading.Thread(target=read, daemon=True).start()
            rpc(
                1,
                "initialize",
                clientInfo={"name": "migration_fixture", "version": "1"},
                capabilities={"experimentalApi": True},
            )
            process.stdin.write('{"method":"initialized"}\n')
            t = rpc(
                2,
                "thread/start",
                cwd=str(home),
                approvalPolicy="on-request",
                sandbox="read-only",
            )
            tid = t["thread"]["id"]
            start = rpc(
                3, "turn/start", threadId=tid, input=[{"type": "text", "text": "first"}]
            )
            turn = event(lambda e: e.get("method") == "turn/completed")["params"][
                "turn"
            ]
            assert turn["id"] == start["turn"]["id"] and turn["status"] == "completed"
            rpc(4, "thread/name/set", threadId=tid, name="Before upgrade")
            saved = rpc(5, "thread/read", threadId=tid, includeTurns=True)["thread"]
            assert len(saved["turns"]) == 1 and Path(
                saved["path"]
            ).resolve().is_relative_to(home)
            yield saved
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=8)


def check(before, candidate):
    with fixture.isolated(binary=candidate) as (home, calls, daemon, env):
        with local_session(before, home, env) as saved:
            tid = saved["id"]
            first = saved["turns"][0]["id"]

            def verify(thread, expected):
                assert thread["id"] == tid and thread["path"] == saved["path"]
                assert thread["name"] == "Before upgrade"
                assert [v["id"] for v in thread["turns"]] == expected
                assert all(v["status"] == "completed" for v in thread["turns"])

            with fixture.client(home) as rpc:
                verify(
                    rpc("thread/read", threadId=tid, includeTurns=True)["thread"],
                    [first],
                )
                try:
                    rpc("thread/resume", threadId=tid, excludeTurns=True)
                except AssertionError as error:
                    assert "active writer" in str(error).lower(), error
                else:
                    raise AssertionError("Candidate took a live writer")

        with fixture.client(home) as rpc:
            verify(
                rpc("thread/resume", threadId=tid, excludeTurns=False)["thread"],
                [first],
            )
            assert not rpc("thread/queue/list", threadId=tid, limit=1)["data"]
            result = rpc(
                "turn/start",
                threadId=tid,
                clientUserMessageId=str(uuid4()),
                input=[{"type": "text", "text": "second"}],
            )
            second = result["turn"]["id"]
            for _ in range(90):
                t = rpc("thread/read", threadId=tid, includeTurns=True)["thread"]
                if len(t["turns"]) == 2 and t["turns"][1]["status"] == "completed":
                    break
                time.sleep(0.15)
            verify(t, [first, second])

        daemon("stop")
        daemon("start")
        with fixture.client(home) as rpc:
            verify(
                rpc("thread/read", threadId=tid, includeTurns=True)["thread"],
                [first, second],
            )
            assert not rpc("thread/queue/list", threadId=tid, limit=1)["data"]
        assert len(calls) == 2
        print(
            "PASS old owner respected, same ID and name, two exact turns, zero queued"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("candidate", type=Path)
    options = parser.parse_args()
    check(options.before.absolute(), options.candidate.absolute())
