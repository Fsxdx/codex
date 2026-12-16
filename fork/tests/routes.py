"""Explicit live test. Uses three new read-only threads, leaves the user's own chats alone."""

import argparse
import concurrent.futures
import json
import subprocess
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path.home() / ".local/share/codex-fleet"))
import fleet
import hub

peer_program = """
import asyncio,json,peer,sys
async def check():
    dst,tid,msg,note=json.loads(sys.argv[1])
    history=json.loads(await peer.read_thread(dst,tid))
    assert history.get("thread_id")==tid and history["turns"], history.get("error")
    status=json.loads(await peer.send_message_to_thread(dst,tid,note))
    assert status.get("status")=="noted" and not status.get("turn_id"),status
    result=json.loads(await peer.send_message_to_thread(dst,tid,msg,wait_seconds=35,mode="task"))
    if result.get("status") in ("queued","submitted","inProgress"):
        result=json.loads(await peer.wait_for_reply(result["message_id"],35))
    print(json.dumps(result))
asyncio.run(check())
"""


def run(peers, peer_dir=None):
    if len(set(peers)) != 2 or not set(peers) <= fleet.PEERS:
        raise ValueError("Choose two configured peers")
    nonce = uuid.uuid4().hex[:8]
    hosts = ["local", *peers]
    chats = {}

    def message(word):
        return (
            "Transport self-test with no side effects. Do not call tools. Reply only with "
            + word
        )

    def start(h):
        r = fleet.dispatch(h, None, message(nonce), 45, "Fleet check " + nonce)
        chats[h] = r["thread_id"]
        print("created", h, chats[h], r["status"], flush=True)
        assert r.get("agent", "").strip() == nonce

    def send(pair):
        src, dst = pair
        token = uuid.uuid4().hex[:8]
        tid = chats[dst]
        note = "Transport check " + uuid.uuid4().hex
        before = fleet.history(dst, tid, 8, None)["turns"]
        if src == "local":
            status = hub.route(
                "mac",
                {
                    "op": "note",
                    "host": dst,
                    "thread_id": tid,
                    "message": note,
                    "message_id": str(uuid.uuid4()),
                },
            )
            assert status["status"] == "noted" and not status.get("turn_id"), status
            r = hub.route(
                "mac",
                {
                    "op": "continue",
                    "mode": "task",
                    "host": dst,
                    "thread_id": tid,
                    "message": message(token),
                    "message_id": str(uuid.uuid4()),
                    "seconds": 40,
                },
            )
            if r.get("status") in ("queued", "submitted", "inProgress"):
                r = hub.route(
                    "mac", {"op": "wait", "message_id": r["message_id"], "seconds": 35}
                )
        else:
            import shlex

            q = json.dumps(
                ["mac" if dst == "local" else dst, tid, message(token), note]
            )
            command = (
                "cd ~/.local/share/codex-fleet && .venv/bin/python -E -s -B - "
                + shlex.quote(q)
            )
            r = json.loads(
                subprocess.check_output(
                    [*fleet.SSH, fleet.HOSTS[src], command],
                    text=True,
                    input=(
                        f"import sys; sys.path.insert(0, {peer_dir!r})\n"
                        if peer_dir
                        else ""
                    )
                    + peer_program,
                    timeout=140,
                )
            )
        print(src, dst, r.get("status"), r.get("turn_id"), flush=True)
        assert r.get("thread_id") == tid and r.get("agent", "").strip() == token, r.get(
            "error"
        )

        after = fleet.history(dst, tid, 8, None)["turns"]
        assert (
            after[1:] == before
            and after[0]["turn_id"] == r["turn_id"]
            and not after[0]["user"]
            and not after[0]["agent"]
        ), r.get("status")
        with fleet.connect(dst) as c:
            assert not c.request("thread/queue/list", threadId=tid, limit=1)["data"]

    try:
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            list(pool.map(start, hosts))
            for n in (1, 2):
                list(pool.map(send, zip(hosts, hosts[n:] + hosts[:n], strict=True)))
        print("PASS six routes, silent notes, exact task replies")
    finally:
        for host, tid in chats.items():
            with fleet.connect(host) as c:
                t = fleet.meta(c, tid)
                if (
                    t.get("name") == "Fleet check " + nonce
                    and t["status"]["type"] == "idle"
                ):
                    c.request("thread/archive", threadId=tid)
                    print("archived", host, tid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", nargs=2, required=True)
    run(parser.parse_args().live)
