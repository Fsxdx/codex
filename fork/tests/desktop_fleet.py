"""Exercise the actual stdio owner alongside a daemon using a disposable home."""

import json
import queue
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from passive_note import fixture, fleet, hub


def run(binary):
    import thread_tools

    fixture.BINARY = Path(binary).absolute()
    entered, release = threading.Event(), threading.Event()
    marker = uuid.uuid4().hex
    personal = uuid.uuid4().hex
    form = uuid.uuid4().hex

    def respond(calls):
        if form in str(calls[-1]["input"]):
            if "form-secret" not in str(calls[-1]["input"]):
                return {
                    "type": "function_call",
                    "name": "request_user_input",
                    "call_id": "ask",
                    "arguments": json.dumps(
                        {
                            "questions": [
                                {
                                    "id": "continue",
                                    "header": "Continue",
                                    "question": "Which value?",
                                    "options": [
                                        {"label": "A", "description": "First."},
                                        {"label": "B", "description": "Second."},
                                    ],
                                }
                            ]
                        }
                    ),
                }
            return {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "form answer"}],
            }
        if len(calls) == 3:
            entered.set()
            release.wait(25)
            return {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "read",
                "arguments": json.dumps({"cmd": "printf ok", "login": False}),
            }
        answer = "personal reply" if personal in str(calls[-1]["input"]) else "seed"
        if len(calls) == 2 and marker in str(calls[-1]["input"]):
            answer = "agent reply"
        return {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": answer}],
        }

    with (
        fixture.isolated(respond) as (home, calls, daemon, env),
        patch.object(
            fleet, "SOCK", home / ".codex/app-server-control/app-server-control.sock"
        ),
        patch.object(hub, "DB", home / "test.sqlite"),
        patch.dict(hub.HOSTS, {"east": "east"}),
    ):
        d = home / ".codex/fleet"
        d.mkdir(mode=0o700)
        (d / "desktop-enabled").touch(mode=0o600)
        # A check completed while Desktop was closed. Recovery must not
        # acquire the thread on the daemon, even before Desktop's first read.
        cold = fixture.start(home)
        daemon("stop")
        daemon("start")
        calls.clear()
        target = home / "done"
        target.write_text("ok")
        folder = Path(fixture.__file__).parent
        dbpath = home / ".local/state/codex-operation-wait/watches.sqlite3"
        subprocess.run(
            [sys.executable, "-B", folder / "wait.py", "--durable", "file", target],
            env={**env, "CODEX_THREAD_ID": cold},
            cwd=home,
            timeout=15,
            check=True,
        )

        def tick():
            with closing(sqlite3.connect(dbpath)) as conn, conn:
                conn.execute("UPDATE watches SET due=0")
            subprocess.run(
                [sys.executable, "-B", folder / "recovery.py", "tick"],
                env=env,
                cwd=home,
                timeout=40,
                check=True,
            )
            with closing(sqlite3.connect(dbpath)) as conn:
                return conn.execute("select state,note,turn from watches").fetchone()

        waiting = tick()
        assert waiting[1] == "waiting for Desktop" and not calls, waiting
        # A concurrent Fleet request must not race recovery for ownership.
        with hub.owner("local", cold) as agent:
            assert (
                hub.destination(agent, "local", cold)["status"]["type"] == "notLoaded"
            )
        with fixture.client(home) as read_daemon:
            assert cold not in read_daemon("thread/loaded/list", limit=50)["data"]
        events = queue.Queue()
        received = []
        p = subprocess.Popen(
            [
                fixture.BINARY,
                "-c",
                "features.default_mode_request_user_input=true",
                "app-server",
                "--analytics-default-enabled",
            ],
            env=env,
            cwd=home,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

        def read():
            for line in p.stdout:
                events.put(json.loads(line))

        def until(predicate):
            while True:
                e = events.get(timeout=30)
                received.append(e)
                if "error" in e or e.get("method") == "error":
                    raise RuntimeError(str(e)[:400])
                if predicate(e):
                    return e

        def rpc(i, method, **params):
            p.stdin.write(
                json.dumps({"id": i, "method": method, "params": params}) + "\n"
            )
            p.stdin.flush()
            return until(lambda e: e.get("id") == i)["result"]

        def completed():
            return until(lambda e: e.get("method") == "turn/completed")

        try:
            threading.Thread(target=read, daemon=True).start()
            rpc(
                1,
                "initialize",
                clientInfo={"name": "probe", "version": "1"},
                capabilities={"experimentalApi": True},
            )
            p.stdin.write('{"method":"initialized"}\n')
            tid = rpc(
                2,
                "thread/start",
                historyMode="paginated",
                cwd=str(home),
                sandbox="workspace-write",
                approvalPolicy="on-request",
            )["thread"]["id"]
            rpc(3, "turn/start", threadId=tid, input=[{"type": "text", "text": "seed"}])
            completed()
            assert (d / "desktop-v2.sock").is_socket()
            assert fleet.other_writer(
                "local", {"id": tid, "status": {"type": "notLoaded"}}
            )
            with fleet.connect("local") as api:
                try:
                    thread_tools.side_chat(api, "local", tid, "blocked", None)
                except ValueError as exc:
                    assert "another app" in str(exc)
                else:
                    raise AssertionError("Desktop writer was not respected")
            assert not rpc(110, "thread/list", attachedToThreadId=tid, limit=1)["data"]
            print("PASS open Desktop parent remains untouched", flush=True)
            req = {
                "op": "continue",
                "mode": "task",
                "host": "mac",
                "thread_id": tid,
                "message": marker,
                "message_id": str(uuid.uuid4()),
                "seconds": 15,
            }
            received.clear()
            first = hub.route("east", req)
            assert first.get("agent") == "agent reply", first
            turns = rpc(4, "thread/read", threadId=tid, includeTurns=True)["thread"][
                "turns"
            ]
            assert turns[-1]["id"] == first["turn_id"]
            assert marker not in str(turns) and "agent reply" not in str(turns)
            assert marker not in str(received) and "agent reply" not in str(received)
            print(
                "PASS stdio owner continued without Fleet prose in events or history",
                flush=True,
            )
            req.update(message_id=str(uuid.uuid4()), seconds=0, message="second task")
            sent = hub.route("east", req)
            assert entered.wait(12), sent
            rpc(
                5,
                "turn/start",
                threadId=tid,
                input=[{"type": "text", "text": personal}],
            )
            release.set()
            completed()
            reply = hub.route(
                "east", {"op": "wait", "message_id": sent["message_id"], "seconds": 15}
            )
            assert reply["status"] == "interrupted" and "agent" not in reply, reply
            history = rpc(6, "thread/read", threadId=tid, includeTurns=True)["thread"][
                "turns"
            ]
            assert personal in str(history) and "personal reply" in str(history)
            assert "second task" not in str(history)
            print("PASS user steering stays in original chat and never reaches sender")
            req.update(message_id=str(uuid.uuid4()), seconds=0, message=form)
            sent = hub.route("east", req)
            q = until(
                lambda e: (
                    e.get("method") in ("item/tool/requestUserInput", "turn/completed")
                )
            )
            assert q["method"] == "item/tool/requestUserInput", q
            check = {"op": "wait", "message_id": sent["message_id"], "seconds": 4}
            pending = hub.route("east", check)
            assert pending["status"] == "needs_input" and "agent" not in pending, (
                pending
            )
            p.stdin.write(
                json.dumps(
                    {
                        "id": q["id"],
                        "result": {
                            "answers": {"continue": {"answers": ["form-secret"]}}
                        },
                    }
                )
                + "\n"
            )
            p.stdin.flush()
            completed()
            reply = hub.route("east", dict(check, seconds=12))
            history = rpc(7, "thread/read", threadId=tid, includeTurns=True)["thread"][
                "turns"
            ]
            assert reply["status"] == "interrupted" and "agent" not in reply, reply
            assert "form answer" in str(history) and form not in str(history)
            print(
                "PASS form stays with the original user and no form result reaches sender"
            )
            before = len(calls)
            receipt = tick()
            assert receipt[0] == "delivered", receipt
            resumed = rpc(8, "thread/resume", threadId=cold, excludeTurns=True)[
                "thread"
            ]
            assert resumed["id"] == cold
            for _ in range(60):
                t = rpc(9, "thread/read", threadId=cold, includeTurns=True)["thread"]
                if len(t["turns"]) == 2 and t["turns"][-1]["status"] == "completed":
                    break
                time.sleep(0.15)
            assert t["turns"][-1]["id"] == receipt[2] and len(calls) == before + 1
            assert not any(i["type"] == "userMessage" for i in t["turns"][-1]["items"])
            with fixture.client(home) as read_daemon:
                assert cold not in read_daemon("thread/loaded/list", limit=50)["data"]
            assert tick() == receipt and len(calls) == before + 1
            print(
                "PASS closed Desktop defers recovery, same session opens, single wake, no daemon writer"
            )
            # Create an attached fork of a separate saved thread on the
            # daemon and immediately open that child from Desktop.
            main = fixture.start(home, historyMode="paginated")
            with fleet.connect("local") as api:
                child = thread_tools.side_chat(api, "local", main, "separate", None)
            assert child.get("released"), child
            sid = child["thread_id"]
            rows = rpc(
                111,
                "thread/list",
                currentAccountOnly=True,
                attachedToThreadId=main,
                limit=10,
            )["data"]
            assert any(
                row["id"] == sid and row["name"] == "separate" for row in rows
            ), rows
            opened = rpc(112, "thread/resume", threadId=sid, excludeTurns=True)[
                "thread"
            ]
            assert (
                opened["attachedToThreadId"] == main and opened["forkedFromId"] == main
            )
            print("PASS attached side chat opens on stdio", flush=True)
        finally:
            release.set()
            p.stdin.close()
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p.terminate()
                p.wait(timeout=10)
            p.stdout.close()


if __name__ == "__main__":
    run(sys.argv[1])
