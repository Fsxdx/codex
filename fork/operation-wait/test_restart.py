"""Boot a private daemon twice against a recording loopback Responses fixture."""

import errno
import fcntl
import http.server
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

BINARY = Path(sys.argv[1]).absolute() if __name__ == "__main__" else None


class Fixture(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(data)
        rid = "resp_" + str(len(self.server.calls))
        item = {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "done"}],
        }
        if len(self.server.calls) == 1 and getattr(self.server, "watch", False):
            item = {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "watch",
                "arguments": json.dumps(
                    {
                        "cmd": self.server.watch,
                        "login": False,
                        # Exercise the paired receipt deterministically even
                        # when Python startup exceeds the background yield.
                        # check_background_wake.py tests the fast shell path.
                        "run_in_background": "inline" not in sys.argv,
                    }
                ),
            }
        if hasattr(self.server, "respond"):
            item = self.server.respond(self.server.calls)
        events = [
            {"type": "response.created", "response": {"id": rid}},
            {"type": "response.output_item.done", "item": item},
            {
                "type": "response.completed",
                "response": {"id": rid, "status": "completed", "output": []},
            },
        ]
        body = "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def scratch():
    path = tempfile.mkdtemp(prefix="ow-", dir=os.getenv("CODEX_PROBE_TMP", "/tmp"))
    try:
        yield path
    finally:
        # A child plugin checkout can briefly outlive daemon stop.
        for attempt in range(10):
            try:
                shutil.rmtree(path)
                break
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.ENOENT) or attempt == 9:
                    raise
                if not Path(path).exists():
                    break
                time.sleep(0.3)


@contextmanager
def isolated(respond=None, *, binary=None):
    with (
        scratch() as tmp,
        http.server.HTTPServer(("127.0.0.1", 0), Fixture) as server,
    ):
        server.calls = []
        if respond is not None:
            server.respond = respond
        threading.Thread(target=server.serve_forever, daemon=True).start()
        home = Path(tmp).resolve()
        codex = home / ".codex"
        codex.mkdir()
        (codex / "config.toml").write_text(
            'model="gpt-5.4"\nmodel_provider="fixture"\n[model_providers.fixture]\nname="Fixture"\nwire_api="responses"\n'
            + f'base_url="http://127.0.0.1:{server.server_port}/v1"\n'
        )
        if "native" in sys.argv:
            server.watch = shlex.join(
                [
                    sys.executable,
                    "-B",
                    str(Path(__file__).with_name("wait.py").resolve()),
                    "--interval",
                    "1",
                    "file",
                    str(home / "result"),
                ]
            )
        env = {"PATH": os.defpath, "HOME": str(home), "CODEX_HOME": str(codex)}

        def daemon(*args):
            return json.loads(
                subprocess.check_output(
                    [binary or BINARY, "app-server", "daemon", *args],
                    env=env,
                    cwd=home,
                    timeout=35,
                    stderr=subprocess.PIPE,
                )
            )

        try:
            daemon("update", "--from-cli", "--yes")
            daemon("start")
            yield home, server.calls, daemon, env
        finally:
            daemon("stop")
            server.shutdown()


@contextmanager
def client(home):
    from websockets.sync.client import unix_connect

    with unix_connect(
        str(home / ".codex/app-server-control/app-server-control.sock"),
        uri="ws://localhost/rpc",
        proxy=None,
    ) as ws:

        def call(method, **params):
            ws.send(json.dumps({"id": 41, "method": method, "params": params}))
            while True:
                m = json.loads(ws.recv(timeout=20))
                if m.get("method") and "id" in m:
                    raise AssertionError(m["method"])
                if m.get("id") == 41:
                    assert "result" in m, m.get("error")
                    return m["result"]

        call(
            "initialize",
            clientInfo={"name": "wait_fixture", "version": "1"},
            capabilities={"experimentalApi": True},
        )
        ws.send(json.dumps({"method": "initialized"}))
        yield call


def start(home):
    with client(home) as rpc:
        tid = rpc(
            "thread/start",
            cwd=str(home),
            approvalPolicy="on-request",
            sandbox="workspace-write",
        )["thread"]["id"]
        rpc("turn/start", threadId=tid, input=[{"type": "text", "text": "test"}])
        for _ in range(90):
            t = rpc("thread/read", threadId=tid, includeTurns=True)["thread"]
            if t["turns"] and t["turns"][-1]["status"] == "completed":
                return tid
            time.sleep(0.15)
        raise TimeoutError()


if __name__ == "__main__" and "probe" in sys.argv:
    with isolated() as (home, calls, daemon, env):
        tid = start(home)
        daemon("stop")
        daemon("start")
        with client(home) as rpc:
            t = rpc("thread/read", threadId=tid, includeTurns=False)["thread"]
            print(t["status"], t["path"])
            rpc("thread/resume", threadId=tid, excludeTurns=True)
            print(
                rpc(
                    "turn/start",
                    threadId=tid,
                    input=[],
                    toolOutput={
                        "name": "exec_command",
                        "output": "wait_receipt_a45b",
                        "retain": True,
                    },
                )["turn"]["id"]
            )
            time.sleep(2)
            print(
                "model calls",
                len(calls),
                [
                    (i["type"], i.get("role"), i.get("name"))
                    for i in calls[-1]["input"]
                    if "wait_receipt_a45b" in str(i)
                ],
            )
            print(
                "on disk",
                [
                    (m["type"], m["payload"].get("type"))
                    for m in map(json.loads, Path(t["path"]).read_text().splitlines())
                    if "wait_receipt_a45b" in str(m)
                ],
            )


if __name__ == "__main__" and "probe" not in sys.argv:
    import sqlite3

    folder = Path(__file__).parent.resolve()
    with isolated() as (home, calls, daemon, env):
        if "inline" in sys.argv:
            (home / "result").write_text("already complete")
        tid = start(home)
        if "side" in sys.argv:
            assert "native" not in sys.argv
            parent = tid
            with client(home) as rpc:
                child = rpc(
                    "thread/fork",
                    threadId=parent,
                    attachToSource=True,
                    excludeTurns=True,
                )["thread"]
                tid = child["id"]
                assert tid != parent and child["attachedToThreadId"] == parent
                assert not rpc(
                    "thread/list", includedThreadIds=[tid], currentAccountOnly=True
                )["data"]
                (side,) = rpc(
                    "thread/list",
                    attachedToThreadId=parent,
                    includedThreadIds=[tid],
                    currentAccountOnly=True,
                )["data"]
                assert side["id"] == tid and side["attachedToThreadId"] == parent
        with client(home) as rpc:
            baseline = rpc("thread/read", threadId=tid, includeTurns=True)["thread"]
            original_ids = [t["id"] for t in baseline["turns"]]
            assert baseline["id"] == tid
            if "side" in sys.argv:
                # The fork can inherit model context without a visible user turn.
                assert baseline["attachedToThreadId"] == parent
                before_parent = rpc("thread/read", threadId=parent, includeTurns=True)[
                    "thread"
                ]
                (parent_turn,) = before_parent["turns"]
            else:
                assert len(original_ids) == 1
        env["CODEX_THREAD_ID"] = tid
        dbpath = home / ".local/state/codex-operation-wait/watches.sqlite3"

        def query():
            with closing(sqlite3.connect(dbpath)) as d, d:
                return d.execute("select state,note,turn from watches").fetchall()

        def registered():
            # A background shell can return a session ID well before its child
            # has imported sqlite3 and committed its row. Do not create the DB.
            until = time.monotonic() + 10
            while time.monotonic() < until:
                if dbpath.is_file():
                    with closing(sqlite3.connect(dbpath)) as d:
                        if (
                            d.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='watches'"
                            ).fetchone()
                            and d.execute("SELECT 1 FROM watches").fetchone()
                        ):
                            return True
                time.sleep(0.1)
            return False

        def deliveries():
            # A path such as fork/operation-wait/wait.py also contains the prefix.
            with closing(sqlite3.connect(dbpath)) as d:
                ((key,),) = d.execute("select id from watches").fetchall()
            marker = "operation-wait/" + key
            print(
                "receipt matches",
                [
                    (i["type"], marker in str(i))
                    for i in calls[-1]["input"]
                    if "operation-wait/" in str(i)
                ],
            )
            return [i for i in calls[-1]["input"] if marker in str(i)]

        def tick():
            subprocess.run(
                [sys.executable, "-B", folder / "recovery.py", "tick"],
                env=env,
                cwd=home,
                check=True,
                timeout=55,
            )
            print(query(), flush=True)

        target = home / "result"
        wait = [
            sys.executable,
            "-B",
            folder / "wait.py",
            "--durable",
            "--interval",
            "1",
            "file",
            target,
        ]
        if "native" in sys.argv:
            if not registered():
                print(
                    [
                        str(i)[-600:]
                        for i in calls[-1]["input"]
                        if i["type"] == "function_call_output"
                    ]
                )
                raise AssertionError("no native watch")
            print("native watched", query(), len(calls), flush=True)
            if "inline" in sys.argv:
                assert len(calls) == 2 and query()[0][0] == "finished"
                with closing(sqlite3.connect(dbpath)) as d, d:
                    d.execute("update watches set due=0")
                tick()
                tick()
                with client(home) as rpc:
                    turns = rpc("thread/read", threadId=tid, includeTurns=True)[
                        "thread"
                    ]["turns"]
                assert (
                    len(turns) == 1 and len(calls) == 2 and query()[0][0] == "delivered"
                )
                assert len(deliveries()) == 1
                print("PASS inline receipt, no second turn")
                sys.exit(0)
            assert len(calls) == 2 and query()[0][0] == "native"
            if "live" in sys.argv:
                target.write_text("external result")
                for _ in range(60):
                    if len(calls) >= 3:
                        break
                    time.sleep(0.25)
            else:
                daemon("stop")
                target.write_text("external result")
                daemon("start")
            time.sleep(2)
            with closing(sqlite3.connect(dbpath)) as d, d:
                d.execute("update watches set due=0")
            tick()
            time.sleep(2)
            print("model calls", len(calls))
            assert len(calls) == 3 and query()[0][0] == "delivered"
            seen = deliveries()
            assert (
                len(seen) == 1
                and seen[0]["type"] == "function_call_output"
                and "ready" in str(seen[0])
            )
            print("PASS native live" if "live" in sys.argv else "PASS native restart")
            sys.exit(0)
        p = subprocess.Popen(wait, env=env, cwd=home)
        try:
            assert registered() and query()[0][0] == "native"
            assert subprocess.run(wait, env=env, cwd=home, check=False).returncode == 75
            tick()
            assert len(calls) == 1 and p.poll() is None
            daemon("stop")
        finally:
            p.kill()
            p.wait()
        target.write_text("external result")
        tick()
        assert query()[0][0] == "ready"
        if "compressed" in sys.argv:
            from test_history import compress_for_test

            (path,) = (home / ".codex/sessions").rglob(f"*-{tid}.jsonl")
            compress_for_test(path)
        daemon("start")
        if "side" in sys.argv:
            # Use a second process to exercise the optional account switch lock.
            mutex = home / ".codex/account-profiles/.lock"
            mutex.parent.mkdir(mode=0o700, exist_ok=True)
            mutex.touch(mode=0o600)
            with mutex.open("rb") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                with closing(sqlite3.connect(dbpath)) as d, d:
                    d.execute("update watches set due=0")
                tick()
                assert query() == [("ready", "BlockingIOError", None)]
                assert len(calls) == 1
            print("PASS deferred while the account switch lock was held")
        with closing(sqlite3.connect(dbpath)) as d, d:
            d.execute("update watches set due=0")
        tick()
        time.sleep(1)
        assert query()[0][0] == "delivered" and len(calls) == 2, (query(), len(calls))
        tools = deliveries()
        assert (
            len(tools) == 1
            and tools[0]["type"] == "function_call_output"
            and "ready" in str(tools[0])
        )
        with client(home) as rpc:
            after = rpc("thread/read", threadId=tid, includeTurns=True)["thread"]
            assert after["id"] == tid
            turns = after["turns"]
            assert [v["id"] for v in turns] == [*original_ids, query()[0][2]]
            assert turns[-1]["status"] == "completed"
            assert not any(i["type"] == "userMessage" for i in turns[-1]["items"])
            if "side" in sys.argv:
                assert after["attachedToThreadId"] == parent
                original = rpc("thread/read", threadId=parent, includeTurns=True)[
                    "thread"
                ]
                assert [v["id"] for v in original["turns"]] == [parent_turn["id"]]
                assert not rpc("thread/queue/list", threadId=tid)["data"]
                print("PASS side chat only, parent unchanged")
        daemon("stop")
        if "compressed" in sys.argv:
            compress_for_test(path)
        daemon("start")
        # Simulate lost acknowledgement between dispatch and journal update.
        with closing(sqlite3.connect(dbpath)) as d, d:
            d.execute("update watches set state='sending',due=0")
        tick()
        tick()
        time.sleep(1)
        assert len(calls) == 2 and query()[0][0] == "delivered"
        print(
            "PASS same chat, single delivery, no user message, duplicate blocked, lost ACK recovered"
        )
