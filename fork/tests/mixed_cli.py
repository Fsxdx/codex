"""Check independent stock and fork sessions using only public RPC in a throwaway home."""

import json
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "operation-wait"))
import test_restart as fixture


def trial(stock, worker):
    # Neither process is launched by Desktop. This measures the public Fleet
    # channel only. It cannot certify the availability of the bundled plugin.
    fixture.BINARY = worker.resolve()
    stock = stock.resolve()
    tag = uuid.uuid4().hex
    answer = uuid.uuid4().hex

    def response(calls):
        data = str(calls[-1]["input"])
        if len(calls) == 1:
            return {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "watch",
                "arguments": json.dumps(
                    {
                        "cmd": "for i in {1..300}; do [ -e release ] && break; sleep 0.1; done; [ -e release ] || exit 1; printf 'CHECK_%s' finished",
                        "login": False,
                        "run_in_background": True,
                    }
                ),
            }
        text = answer if tag in data else "ok"
        return {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        }

    with fixture.isolated(response) as (home, calls, _, env):
        tmp = home / ".codex"
        flag = tmp / "fleet"
        flag.mkdir(exist_ok=True, mode=0o700)
        (flag / "desktop-enabled").touch(mode=0o600)
        # Match the user installation. Never copy a real inventory or receipts.
        fl = home / "fleet"
        fl.mkdir()
        for f in (root / "fleet").glob("*.py"):
            shutil.copyfile(f, fl / f.name)
        (fl / "hosts.json").write_text(json.dumps({"roots": {"local": [str(home)]}}))
        with fixture.client(home) as rpc:
            worker_id = rpc(
                "thread/start",
                cwd=str(home),
                approvalPolicy="never",
                sandbox="read-only",
            )["thread"]["id"]
            rpc(
                "turn/start",
                threadId=worker_id,
                input=[{"type": "text", "text": "watch"}],
            )

            def wait(n):
                for _ in range(160):
                    turns = rpc("thread/read", threadId=worker_id, includeTurns=True)[
                        "thread"
                    ]["turns"]
                    if len(turns) >= n and turns[-1]["status"] == "completed":
                        assert len(turns) == n
                        return turns
                    time.sleep(0.1)
                raise TimeoutError((n, len(calls), len(turns)))

            wait(1)
            assert len(calls) == 2 and "run_in_background" in str(calls[0]["tools"])
            assert (
                len(rpc("thread/backgroundTerminals/list", threadId=worker_id)["data"])
                == 1
            )
            with (tmp / "config.toml").open("a") as out:
                out.write(
                    f"\n[mcp_servers.codex_fleet]\ncommand={json.dumps(sys.executable)}\nargs={json.dumps(['-E', '-s', '-B', str(fl / 'server.py')])}\ncwd={json.dumps(str(home))}\n[mcp_servers.codex_fleet.env]\nHOME={json.dumps(str(home))}\nCODEX_HOME={json.dumps(str(tmp))}\n"
                )
            q = queue.Queue()
            p = subprocess.Popen(
                [stock, "app-server"],
                env=env,
                cwd=home,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )

            def read():
                for line in p.stdout:
                    q.put(json.loads(line))

            threading.Thread(target=read, daemon=True).start()

            def call(i, method, **params):
                p.stdin.write(
                    json.dumps({"id": i, "method": method, "params": params}) + "\n"
                )
                p.stdin.flush()
                while True:
                    event = q.get(timeout=32)
                    if "id" in event and "method" in event:
                        raise ValueError(event["method"])
                    if event.get("id") == i:
                        return event

            def ok(*args, **kwargs):
                r = call(*args, **kwargs)
                assert "result" in r, str(r)[:300]
                return r["result"]

            try:
                info = ok(
                    1,
                    "initialize",
                    clientInfo={"name": "split_test", "version": "1"},
                    capabilities={"experimentalApi": True},
                )
                print("stdio", info.get("userAgent", "")[:70], flush=True)
                p.stdin.write('{"method":"initialized"}\n')
                tid = ok(
                    2,
                    "thread/start",
                    cwd=str(home),
                    sandbox="read-only",
                    approvalPolicy="on-request",
                )["thread"]["id"]
                assert tid != worker_id
                ok(
                    3,
                    "turn/start",
                    threadId=tid,
                    input=[{"type": "text", "text": "ordinary"}],
                )
                for _ in range(80):
                    parent = ok(4, "thread/read", threadId=tid, includeTurns=True)[
                        "thread"
                    ]
                    if parent["turns"] and parent["turns"][-1]["status"] == "completed":
                        break
                    time.sleep(0.15)
                assert len(calls) == 3 and len(parent["turns"]) == 1
                for k in (0, 2):
                    desc = [
                        t for t in calls[k]["tools"] if t.get("name") == "exec_command"
                    ]
                    assert len(desc) == 1
                    schema = desc[0]["parameters"]["properties"]
                    print("exec_command properties", k, sorted(schema), flush=True)
                    assert ("run_in_background" in schema) == (k == 0)
                assert (
                    rpc("thread/read", threadId=tid, includeTurns=False)["thread"][
                        "status"
                    ]["type"]
                    == "notLoaded"
                )
                # A read-only probe for a reply with a nonexistent receipt. Never submit to the official owner.
                result = call(
                    5,
                    "thread/fleet",
                    threadId=tid,
                    messageId=str(uuid.uuid4()),
                    turnId=str(uuid.uuid4()),
                )
                assert "unknown variant `thread/fleet`" in str(result.get("error")), (
                    "Review native support before updating"
                )
                print("Confirmed: no native thread/fleet on stock CLI", flush=True)
                assert not (flag / "desktop-v2.sock").is_socket()
                (home / "release").touch()
                wait(2)
                assert len(calls) == 4
                output = [
                    item
                    for item in calls[-1]["input"]
                    if item.get("type") == "function_call_output"
                    and item.get("name") == "exec_command"
                ]
                assert len(output) == 1 and "CHECK_finished" in str(output)
                print("PASS single wake on original fork chat", flush=True)

                def tool(i, name, **args):
                    r = ok(
                        i,
                        "mcpServer/tool/call",
                        threadId=tid,
                        server="codex_fleet",
                        tool=name,
                        arguments=dict(host="local", **args),
                    )
                    assert not r.get("isError"), str(r)[:240]
                    return json.loads(r["content"][0]["text"])

                listed = tool(6, "list_threads", limit=4)
                assert worker_id in str(listed) and tid in str(listed)
                reply = tool(
                    7,
                    "send_message_to_thread",
                    thread_id=worker_id,
                    message=tag,
                    mode="task",
                    wait_seconds=15,
                )
                assert reply.get("agent") == answer, str(reply)[:240]
                history = wait(3)
                assert (
                    history[-1]["id"] == reply["turn_id"]
                    and tag not in str(history)
                    and answer not in str(history)
                )
                assert len(calls) == 5 and tag in str(calls[-1]["input"])
                own = ok(8, "thread/read", threadId=tid, includeTurns=True)["thread"]
                assert (
                    len(own["turns"]) == 1
                    and own["turns"][0]["id"] == parent["turns"][0]["id"]
                )
                print(
                    "PASS stock MCP -> original fork chat -> exact reply, no extra visible input, original owners unchanged",
                    flush=True,
                )
            finally:
                (home / "release").touch()
                p.terminate()
                p.wait(timeout=12)


if __name__ == "__main__":
    if len(sys.argv) != 3 or not __debug__:
        sys.exit("Run without -O: mixed_cli.py STOCK_CLI WORKER_CLI")
    trial(*map(Path, sys.argv[1:]))
