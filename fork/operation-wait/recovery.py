"""Restart recovery for Codex operation-wait. Never persist or replay commands."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from uuid import UUID, uuid4

HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
ROOT = Path.home() / ".local/state/codex-operation-wait"
DB = ROOT / "watches.sqlite3"
SOCK = HOME / "app-server-control/app-server-control.sock"
DONE = ("delivered", "cancelled", "archived", "unknown")
GRACE = 45


def db():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (
        ROOT.is_symlink()
        or ROOT.stat().st_uid != os.getuid()
        or ROOT.stat().st_mode & 0o077
    ):
        raise RuntimeError("Private operation-wait directory required")
    c = sqlite3.connect(DB, timeout=8)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS watches(
        id TEXT PRIMARY KEY, tid TEXT NOT NULL, fingerprint TEXT NOT NULL, spec TEXT NOT NULL,
        deadline REAL NOT NULL, interval INTEGER NOT NULL, due REAL NOT NULL,
        state TEXT NOT NULL, errors INTEGER DEFAULT 0, result INTEGER, changed REAL NOT NULL,
        note TEXT DEFAULT '', turn TEXT)""")
    c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS live ON watches(tid,fingerprint)
        WHERE state NOT IN ('delivered','cancelled','archived','unknown')""")
    return c


@contextlib.contextmanager
def lock(key):
    # Private lock files. A crash or daemon shutdown releases flock.
    path = ROOT / (str(UUID(key)) + ".lock")
    with path.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def thread_id():
    return str(UUID(os.environ["CODEX_THREAD_ID"]))


def spec_for(a):
    s = {"kind": a.kind}
    if a.kind == "nirvana":
        s.update(id=a.id, blocks=sorted(set(a.blocks)))
    elif a.kind == "yql":
        s.update(id=a.id)
    elif a.kind == "yt":
        s.update(id=a.id, cluster=a.cluster)
    elif a.kind == "ci":
        s.update(id=a.id, process=a.process)
    elif a.kind == "file":
        s.update(path=str(Path(a.path).absolute()))
    elif a.kind == "check":
        # A check may reference credentials, mutable files, or a sandboxed command.
        # Let the original chat re-evaluate it under the current permissions.
        s.update(
            digest=hashlib.sha256(
                json.dumps([os.getcwd(), a.argv]).encode()
            ).hexdigest()
        )
    else:
        raise ValueError("unsupported operation")
    return s


def modify(c, key, **fields):
    fields["changed"] = time.time()
    with c:
        c.execute(
            "UPDATE watches SET "
            + ",".join(k + "=?" for k in fields)
            + " WHERE id=? AND state NOT IN ('delivered','archived','cancelled')",
            (*fields.values(), key),
        )


def marker(key):
    return "operation-wait/" + key


@contextlib.contextmanager
def track(a):
    if HOME != (Path.home() / ".codex").resolve():
        raise ValueError("Durable waits require the default Codex profile")
    tid = thread_id()
    spec = json.dumps(spec_for(a), sort_keys=True)
    fp = hashlib.sha256(spec.encode()).hexdigest()
    key = str(uuid4())
    now = time.time()
    with contextlib.closing(db()) as c, lock(key):
        try:
            with c:
                c.execute(
                    """INSERT INTO watches(id,tid,fingerprint,spec,deadline,interval,due,state,changed)
                 VALUES (?,?,?,?,?,?,?,'native',?)""",
                    (key, tid, fp, spec, now + a.timeout, a.interval, now, now),
                )
        except sqlite3.IntegrityError:
            row = c.execute(
                "SELECT id FROM watches WHERE tid=? AND fingerprint=? AND state NOT IN ('delivered','cancelled','archived','unknown')",
                (tid, fp),
            ).fetchone()
            print("Already watching", row[0] if row else "")
            raise SystemExit(75)

        def finish(rc):
            modify(c, key, state="finished", result=rc, due=time.time() + GRACE)
            return marker(key)

        def cancelled():
            return (
                c.execute("SELECT state FROM watches WHERE id=?", (key,)).fetchone()[0]
                == "cancelled"
            )

        yield finish, cancelled


def probe(s, timeout):
    import wait

    # Deliberately no dispatch to wait.check or any command from the ledger.
    table = {
        "yt": wait.external,
        "ci": wait.external,
        "file": wait.file_ready,
        "yql": wait.yql,
        "nirvana": wait.nirvana,
    }
    return table[s["kind"]](argparse.Namespace(**s), timeout)


def recover(c, row):
    import wait

    key = row["id"]
    s = json.loads(row["spec"])
    now = time.time()
    rc = row["result"]
    if (
        s["kind"] == "ci"
        and rc is None
        and row["state"] == "native"
        and now < row["deadline"]
    ):
        modify(
            c,
            key,
            state="checking",
            due=min(row["deadline"], now + max(60, row["interval"])),
        )
        return
    if rc is None:
        if now >= row["deadline"]:
            rc = wait.DEADLINE
        elif s["kind"] == "check":
            rc = wait.BROKEN
        else:
            try:
                rc = probe(s, min(60, row["deadline"] - now))
            except (wait.Temporary, wait.subprocess.TimeoutExpired):
                if row["errors"] < 2:
                    modify(
                        c,
                        key,
                        state="checking",
                        errors=row["errors"] + 1,
                        due=min(row["deadline"], now + row["interval"]),
                    )
                    return
                rc = wait.BROKEN
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                rc = wait.BROKEN
        if rc == wait.PENDING:
            modify(
                c,
                key,
                state="checking",
                errors=0,
                due=min(
                    row["deadline"],
                    time.time() + max(row["interval"], 180 if s["kind"] == "ci" else 0),
                ),
            )
            return
        modify(c, key, state="ready", result=rc, errors=0)
    detail = wait.LABEL[rc]
    if s["kind"] == "check" and row["result"] is None:
        detail = "check_error"
    # Only emit a bounded description. Never pass through provider output.
    summary = {"kind": s["kind"], "status": detail, "exit_code": rc}
    for k in ("id", "blocks", "path", "cluster", "process"):
        if k in s:
            summary[k] = s[k]
    msg = marker(key) + " " + json.dumps(summary, ensure_ascii=False)[:2400]
    if s["kind"] == "check" and rc == wait.BROKEN:
        msg += " Check was interrupted or unavailable. Verify original operation in this thread. Resume only the read-only status check. Do not resubmit the job."
    else:
        msg += " Restored wait. Verify the operation in this thread and continue. Do not resubmit."
    deliver(c, row, msg)


class RPC:
    def __init__(self, ws):
        self.ws = ws
        self.n = 0
        self.call(
            "initialize",
            clientInfo={"name": "operation_wait", "version": "1"},
            capabilities={"experimentalApi": True},
        )
        ws.send(json.dumps({"method": "initialized"}))

    def call(self, method, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        end = time.monotonic() + 25
        while True:
            m = json.loads(self.ws.recv(timeout=max(0, end - time.monotonic())))
            if "method" in m:
                if "id" in m:
                    raise RuntimeError("interactive request")
                continue
            if m.get("id") != self.n or "error" in m:
                raise RuntimeError("RPC rejected: " + method)
            return m["result"]


def recorded(path, key):
    # Check persisted tool output, not arbitrary text in messages, logs or shell commands.
    token = marker(key).encode()
    with path.open("rb") as f:
        for line in f:
            if token not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            p = e.get("payload", {})
            if (
                e.get("type") == "response_item"
                and p.get("type") in ("function_call_output", "custom_tool_call_output")
                and token.decode() in str(p.get("output", ""))
            ):
                return True
    return False


def writer(tid):
    try:
        with (HOME / "thread-writer-locks" / (tid + ".lock")).open("rb") as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


def deliver(c, row, msg):
    from websockets.sync.client import unix_connect

    tid = str(UUID(row["tid"]))
    key = row["id"]

    def later(reason):
        modify(c, key, due=time.time() + 30, note=reason)

    with contextlib.ExitStack() as stack:

        def connect(path):
            return RPC(
                stack.enter_context(
                    unix_connect(
                        str(path),
                        uri="ws://localhost/rpc",
                        proxy=None,
                        open_timeout=5,
                        close_timeout=1,
                    )
                )
            )

        rpc = connect(SOCK)
        t = rpc.call("thread/read", threadId=tid, includeTurns=False)["thread"]
        if t["id"] != tid:
            raise ValueError("wrong chat")
        path = Path(t["path"]).resolve()
        if path.is_relative_to(HOME / "archived_sessions"):
            modify(c, key, state="archived")
            return
        if not path.is_relative_to(HOME / "sessions") or not path.name.endswith(
            tid + ".jsonl"
        ):
            return later("unverified rollout")
        if recorded(path, key):
            modify(c, key, state="delivered", note="confirmed in history")
            return
        if row["state"] == "sending":
            # Never repeat a possibly accepted RPC after losing its response.
            if time.time() - row["changed"] > 180:
                modify(c, key, state="unknown", note="check history before retrying")
            return
        if t["status"]["type"] == "notLoaded":
            owned = rpc.call(
                "thread/list", currentAccountOnly=True, includedThreadIds=[tid], limit=1
            )["data"]
            if not any(x["id"] == tid for x in owned):
                return later("not in current account")
            # The daemon sees Desktop-owned threads as notLoaded. Opening a
            # second writer here may lock Desktop out for the entire next job.
            if sys.platform == "darwin" and (HOME / "fleet/desktop-enabled").is_file():
                socket = HOME / "fleet/desktop-v2.sock"
                if not socket.is_socket():
                    return later("waiting for Desktop")
                try:
                    rpc = connect(socket)
                except OSError:
                    return later("waiting for Desktop")
                t = rpc.call("thread/read", threadId=tid, includeTurns=False)["thread"]
                if t["id"] != tid or Path(t["path"]).resolve() != path:
                    return later("different Desktop thread")
            if t["status"]["type"] == "notLoaded":
                if writer(tid):
                    return later("other writer")
                t = rpc.call("thread/resume", threadId=tid, excludeTurns=True)["thread"]
        if t["id"] != tid or t["status"]["type"] != "idle":
            return later("busy")
        if rpc.call("thread/queue/list", threadId=tid, limit=1)["data"]:
            return later("queued input")
        if recorded(path, key):
            modify(c, key, state="delivered", note="confirmed after resume")
            return
        with c:
            ok = c.execute(
                "UPDATE watches SET state='sending',changed=?,due=? WHERE id=? AND state IN ('ready','finished')",
                (time.time(), time.time() + 20, key),
            ).rowcount
        if not ok:
            return
        r = rpc.call(
            "turn/start",
            threadId=tid,
            input=[],
            toolOutput={"name": "exec_command", "output": msg, "retain": True},
        )
        modify(c, key, turn=r["turn"]["id"], note="awaiting persisted tool result")
        for _ in range(10):
            time.sleep(0.2)
            if recorded(path, key):
                modify(c, key, state="delivered", note="confirmed in history")
                return


def tick():
    if not DB.exists():
        return
    with contextlib.closing(db()) as c:
        with c:
            expired = c.execute(
                "DELETE FROM watches WHERE state IN ('delivered','archived','cancelled') AND changed<? RETURNING id",
                (time.time() - 7 * 86400,),
            ).fetchall()
        for item in expired:
            (ROOT / (str(UUID(item[0])) + ".lock")).unlink(missing_ok=True)
        keys = [
            r[0]
            for r in c.execute(
                "SELECT id FROM watches WHERE state IN ('native','checking','finished','ready','sending') AND due<=? ORDER BY due",
                (time.time(),),
            )
        ]
        for key in keys:
            try:
                with lock(key):
                    row = c.execute(
                        "SELECT * FROM watches WHERE id=?", (key,)
                    ).fetchone()
                    if not row or row["state"] in DONE or row["due"] > time.time():
                        continue
                    try:
                        recover(c, row)
                    except Exception as e:  # noqa: BLE001 - isolate transport errors per receipt
                        with c:
                            c.execute(
                                "UPDATE watches SET due=?,note=? WHERE id=?",
                                (time.time() + 30, type(e).__name__, key),
                            )
            except BlockingIOError:
                continue


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("tick", "list", "cancel"))
    parser.add_argument("id", nargs="?")
    a = parser.parse_args()
    if a.action == "tick":
        return tick()
    with contextlib.closing(db()) as c:
        tid = thread_id()
        if a.action == "list":
            for row in c.execute(
                "SELECT id,state,deadline,note,spec FROM watches WHERE tid=? AND state NOT IN ('cancelled','archived','delivered')",
                (tid,),
            ):
                d = dict(row)
                d["spec"] = json.loads(d["spec"])
                print(json.dumps(d, ensure_ascii=False))
        else:
            with c:
                n = c.execute(
                    "UPDATE watches SET state='cancelled',changed=? WHERE id=? AND tid=? AND state IN ('native','checking','ready','finished')",
                    (time.time(), str(UUID(a.id)), tid),
                ).rowcount
            print("cancelled" if n else "no cancellable wait")


if __name__ == "__main__":
    main()
