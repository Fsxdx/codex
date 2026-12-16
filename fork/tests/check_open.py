"""Exercise the metadata lane with a disposable paginated thread, no live history."""

import json
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "scripts"))
from check_background_wake import fixture

binary = Path(sys.argv[2]).resolve()
with (
    tempfile.TemporaryDirectory(dir="/var/tmp") as home,
    fixture(binary, Path(home), {"cmd": "printf ok", "login": False}) as (p, requests),
):
    events = queue.Queue()

    def read():
        for line in p.stdout:
            events.put(json.loads(line))

    threading.Thread(target=read, daemon=True).start()

    def send(i, method, **params):
        p.stdin.write(json.dumps({"id": i, "method": method, "params": params}) + "\n")
        p.stdin.flush()

    def get():
        e = events.get(timeout=40)
        if "error" in e or e.get("method") == "error":
            raise RuntimeError(str(e)[:500])
        return e

    def rpc(i, method, **params):
        send(i, method, **params)
        while True:
            e = get()
            if e.get("id") == i:
                return e["result"]

    rpc(
        1,
        "initialize",
        clientInfo={"name": "probe", "version": "1"},
        capabilities={"experimentalApi": True},
    )
    t = rpc(
        2,
        "thread/start",
        cwd=home,
        historyMode="paginated",
        sandbox="read-only",
        approvalPolicy="never",
    )["thread"]
    assert t["historyMode"] == "paginated"
    tid = t["id"]
    n = 24
    for i in range(n):
        send(
            100 + i,
            "turn/start",
            threadId=tid,
            input=[{"type": "text", "text": str(i) + " abcd" * 1350}],
        )
        while True:
            e = get()
            if e.get("method") == "turn/completed":
                assert e["params"]["turn"]["status"] == "completed"
                break
    rpc(
        3,
        "thread/resume",
        threadId=tid,
        excludeTurns=True,
        initialTurnsPage={"limit": 1},
    )
    turns = rpc(
        4,
        "thread/turns/list",
        threadId=tid,
        sortDirection="asc",
        limit=n,
        itemsView="full",
    )["data"]
    for turn in turns:
        turn.pop("metadata", None)
    assert len(turns) == n, len(turns)
    for attempt in range(2):
        start = time.monotonic()
        for i in range(10, 15):
            send(i, "thread/resume", threadId=tid, excludeTurns=False)
        send(15, "thread/read", threadId=tid, includeTurns=False)
        send(16, "thread/turns/list", threadId=tid, limit=1)
        order = []
        while len(order) < 7:
            e = get()
            i = e.get("id")
            if i not in range(10, 17):
                continue
            assert i not in order
            order.append(i)
            if i == 15:
                latency = round(1000 * (time.monotonic() - start), 1)
                assert (
                    e["result"]["thread"]["id"] == tid
                    and not e["result"]["thread"]["turns"]
                )
            elif i == 16:
                assert len(e["result"]["data"]) == 1
            else:
                assert e["result"]["thread"]["turns"] == turns, "full history mismatch"
        print(
            json.dumps(
                {"run": attempt + 1, "turns": n, "order": order, "metadata_ms": latency}
            ),
            flush=True,
        )
        assert order.index(15) < order.index(10), "metadata blocked on warm history"
