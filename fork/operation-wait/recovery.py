"""Restart recovery for Codex operation-wait. Never persist or replay commands."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import time
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
ROOT = Path.home() / ".local/state/codex-operation-wait"
DB = ROOT / "watches.sqlite3"
SOCK = HOME / "app-server-control/app-server-control.sock"
DONE = ("delivered", "cancelled", "archived", "unknown")
GRACE = 45


class Unconfirmed(RuntimeError):
    """The previous result needs reconciliation, not another observer."""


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


@contextlib.contextmanager
def account_guard():
    """Share the optional codex-accounts mutex while recovering a result."""
    path = HOME / "account-profiles" / ".lock"
    if path.resolve() != path:
        raise ValueError("Unsafe account lock")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        yield
        return
    with os.fdopen(fd, "rb") as mutex:
        meta = os.fstat(fd)
        if (
            not stat.S_ISREG(meta.st_mode)
            or meta.st_uid != os.getuid()
            or meta.st_mode & 0o077
        ):
            raise ValueError("Unsafe account lock")
        fcntl.flock(mutex, fcntl.LOCK_SH | fcntl.LOCK_NB)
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
def track(a, *, deadline=None):
    if HOME != (Path.home() / ".codex").resolve():
        raise ValueError("Durable waits require the default Codex profile")
    tid = thread_id()
    spec = json.dumps(spec_for(a), sort_keys=True)
    fp = hashlib.sha256(spec.encode()).hexdigest()
    key = str(uuid4())
    now = time.time()
    if deadline is None:
        deadline = now + a.timeout
    after = getattr(a, "after", None)
    if after:
        previous = str(UUID(after.removeprefix("operation-wait/")))
        if marker(previous) != after:
            raise Unconfirmed("Expected the operation-wait/UUID from the prior result")
    with contextlib.closing(db()) as c, lock(key):
        try:
            # Acknowledging a consumed result and registering its successor must
            # be atomic with respect to the recovery service and other callers.
            with lock(previous) if after else contextlib.nullcontext(), c:
                c.execute("BEGIN IMMEDIATE")
                last = c.execute(
                    """SELECT state FROM watches WHERE tid=? AND fingerprint=?
                    ORDER BY rowid DESC LIMIT 1""",
                    (tid, fp),
                ).fetchone()
                if last and last["state"] == "unknown":
                    raise Unconfirmed(
                        "Uncertain delivery. Check the original history and operation "
                        "before cancelling the old watch."
                    )
                if after:
                    accepted = c.execute(
                        """UPDATE watches SET state='delivered', changed=?, note='receipt acknowledged by owner'
                        WHERE id=? AND tid=? AND fingerprint=? AND state IN ('finished','delivered')
                        AND result IS NOT NULL AND rowid=(
                          SELECT max(rowid) FROM watches WHERE tid=? AND fingerprint=?
                        )""",
                        (now, previous, tid, fp, tid, fp),
                    ).rowcount
                    if not accepted:
                        raise Unconfirmed(
                            "Receipt does not match a completed wait in this thread"
                        )
                c.execute(
                    """INSERT INTO watches(id,tid,fingerprint,spec,deadline,interval,due,state,changed)
                 VALUES (?,?,?,?,?,?,?,'native',?)""",
                    (key, tid, fp, spec, deadline, a.interval, now, now),
                )
        except sqlite3.IntegrityError:
            row = c.execute(
                "SELECT id,state FROM watches WHERE tid=? AND fingerprint=? AND state NOT IN ('delivered','cancelled','archived','unknown')",
                (tid, fp),
            ).fetchone()
            if not row or row["state"] not in ("native", "checking"):
                raise Unconfirmed(
                    "Previous result awaiting confirmation. Check recovery.py list and the original tool output before continuing."
                ) from None
            print("Already watching", row["id"])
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
    encoded = json.dumps(summary, ensure_ascii=False)
    if len(encoded) > 2400:
        # Keep a complete, parseable receipt even when the block list is long.
        encoded = json.dumps(
            {
                k: summary[k]
                for k in ("kind", "status", "exit_code", "id")
                if k in summary
            }
        )
    msg = marker(key) + " " + encoded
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
                if (
                    m["method"] == "account/updated"
                    and (m.get("params") or {}).get("reason") != "workspaceRoutingReady"
                ):
                    raise RuntimeError("account changed during recovery")
                continue
            if m.get("id") != self.n or "error" in m:
                raise RuntimeError("RPC rejected: " + method)
            return m["result"]


def history_lines(path):
    """Codex keeps the logical .jsonl path even when only .jsonl.zst exists."""
    if path.is_file() and not path.is_symlink():
        with path.open("rb") as stream:
            yield from stream
        return
    cold = path.with_suffix(".jsonl.zst")
    if (
        path.is_symlink()
        or path.exists()
        or cold.resolve() != cold
        or not cold.is_file()
    ):
        raise ValueError("Missing or unsafe history")
    try:
        from compression import zstd
    except ImportError:
        # Older Linux Python. Read from stdin so the filename cannot be an option.
        with (
            cold.open("rb") as source,
            subprocess.Popen(
                ["/usr/bin/zstd", "-qdc"],
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process,
        ):
            yield from process.stdout
            if process.wait():
                raise ValueError("Invalid compressed history")
    else:
        with zstd.open(cold, "rb") as stream:
            yield from stream


def same_history(path, tid):
    """Match the thread ID, not the optional second UUID of a reverted rollout."""
    root = HOME / "sessions"
    if path.resolve() != path or not path.is_relative_to(root):
        return False
    name = re.fullmatch(
        r"rollout-([0-9T:-]{19})-([a-f0-9-]{36})(?:_([a-f0-9-]{36}))?\.jsonl",
        path.name,
    )
    if not name or name[2] != tid:
        return False
    try:
        datetime.strptime(name[1], "%Y-%m-%dT%H-%M-%S")
        if any(str(UUID(i)) != i for i in name.groups()[1:] if i):
            return False
        with contextlib.closing(history_lines(path)) as lines:
            meta = json.loads(next(lines, b""))
        return meta.get("type") == "session_meta" and meta["payload"]["id"] == tid
    except (ValueError, KeyError, OSError, TypeError, AttributeError):
        return False


def watch_command(command):
    """Recognize the wait invocation, not an echo, a comment or a log reader."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return False
    # Match the final simple command. Prefixing cd or environment setup is fine.
    for index in range(len(words) - 1, -1, -1):
        if words[index] in (";", "&&", "||", "|", "&"):
            words = words[index + 1 :]
            break
    if words and words[0] == "exec":
        words.pop(0)
    if words and Path(words[0]).name == "env":
        words.pop(0)
    while words and re.match(r"[a-zA-Z_]\w*=", words[0]):
        words.pop(0)
    if words and re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(words[0]).name):
        words.pop(0)
        while words and re.fullmatch("-[BEsuI]+", words[0]):
            words.pop(0)
    if not words or Path(words.pop(0)).name != "wait.py":
        return False
    import wait

    explicit = False
    while words:
        arg = words.pop(0)
        if arg == "--durable":
            explicit = True
        elif arg in ("--timeout", "--interval") and words and words[0].isdigit():
            words.pop(0)
        elif arg == "--after" and words and words[0].startswith("operation-wait/"):
            explicit = True
            words.pop(0)
        elif arg.startswith("--after=operation-wait/"):
            explicit = True
        elif re.fullmatch(r"--(timeout|interval)=\d+", arg):
            continue
        else:
            return bool(words) and (
                arg in wait.RESTORABLE or (explicit and arg == "check")
            )
    return False


def receipt_output(out, key, paired):
    import wait

    token = marker(key)
    if not paired and out.startswith(token + " {"):
        try:
            data, _ = json.JSONDecoder().raw_decode(out[len(token) + 1 :])
            return (
                data["kind"] in {"file", "check", "ci", "nirvana", "yt", "yql"}
                and wait.LABEL[data["exit_code"]] == data["status"]
            )
        except (ValueError, KeyError, TypeError):
            return False
    last = out.rstrip().split("\n")[-1].strip()
    match = re.fullmatch(
        r"(?:(?:nirvana|yt|yql|ci) \S+|file|check) (ready|failed|review|check_error)(?: [^\n]{1,128})? "
        + re.escape(token),
        last,
    )
    if not match:
        return False
    if paired:
        return True
    background = re.fullmatch(
        r"Background session \d+ exited with code (\d+)\. Output tail:\n\s*"
        + re.escape(last)
        + r"\s*",
        out,
    )
    return bool(background and wait.LABEL.get(int(background[1])) == match[1])


def recorded(path, key):
    # Check persisted tool output, not arbitrary text in messages, logs or shell commands.
    token = marker(key).encode()
    inline = set()
    with contextlib.closing(history_lines(path)) as f:
        for line in f:
            if token not in line and b"wait.py" not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            p = e.get("payload", {})
            if e.get("type") != "response_item" or not isinstance(p, dict):
                continue
            call = p.get("call_id")
            if (
                p.get("type") == "function_call"
                and p.get("name") == "exec_command"
                and call
            ):
                try:
                    command = json.loads(p["arguments"])["cmd"]
                except (KeyError, ValueError, TypeError):
                    continue
                if (
                    isinstance(command, str)
                    and watch_command(command)
                    and marker(key) not in command
                ):
                    inline.add(call)
                continue
            if p.get("type") not in ("function_call_output", "custom_tool_call_output"):
                continue
            out = p.get("output", "")
            if not isinstance(out, str) or marker(key) not in out:
                continue
            # A paired result was already returned inside the initial yield window.
            known = (not call and p.get("name") == "exec_command") or call in inline
            if known and receipt_output(out, key, paired=bool(call)):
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

    with unix_connect(
        str(SOCK), uri="ws://localhost/rpc", proxy=None, open_timeout=5, close_timeout=1
    ) as ws:
        rpc = RPC(ws)
        t = rpc.call("thread/read", threadId=tid, includeTurns=False)["thread"]
        if t["id"] != tid:
            raise ValueError("wrong chat")
        path = Path(t["path"])
        if path.is_relative_to(HOME / "archived_sessions"):
            modify(c, key, state="archived")
            return
        if not same_history(path, tid):
            return later("unverified rollout")
        if recorded(path, key):
            modify(c, key, state="delivered", note="confirmed in history")
            return
        if row["state"] == "sending":
            # Never repeat a possibly accepted RPC after losing its response.
            if time.time() - row["changed"] > 180:
                modify(c, key, state="unknown", note="check history before retrying")
            return
        # A normal listing excludes side chats even with an explicit ID.
        parent = t.get("attachedToThreadId")
        relation = (
            {"attachedToThreadId": str(UUID(parent))} if parent is not None else {}
        )

        def visible():
            owned = rpc.call(
                "thread/list",
                currentAccountOnly=True,
                includedThreadIds=[tid],
                limit=1,
                **relation,
            )["data"]
            return any(
                x["id"] == tid and x.get("attachedToThreadId") == parent for x in owned
            )

        if not visible():
            return later("not visible to current account")
        if t["status"]["type"] == "notLoaded":
            # Never take over an active Desktop/CLI writer. On SSH the managed
            # server owns the chat, including the first load after a restart.
            if writer(tid):
                return later("other writer")
            if rpc.call("thread/queue/list", threadId=tid, limit=1)["data"]:
                return later("queued input")
            with account_guard():
                if not visible():
                    return later("not visible to current account")
                t = rpc.call("thread/resume", threadId=tid, excludeTurns=True)["thread"]
        if (
            t.get("attachedToThreadId") != parent
            or t.get("path") != str(path)
            or not same_history(path, tid)
        ):
            return later("history changed")
        if t["id"] != tid or t["status"]["type"] != "idle":
            return later("busy")
        if rpc.call("thread/queue/list", threadId=tid, limit=1)["data"]:
            return later("queued input")
        if recorded(path, key):
            modify(c, key, state="delivered", note="confirmed after resume")
            return
        # Release the account mutex during long history scans and receipt waits.
        with account_guard():
            if rpc.call("thread/queue/list", threadId=tid, limit=1)["data"]:
                return later("queued input")
            if not visible():
                return later("not visible to current account")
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
                    "UPDATE watches SET state='cancelled',changed=? WHERE id=? AND tid=? AND state IN ('native','checking','ready','finished','unknown')",
                    (time.time(), str(UUID(a.id)), tid),
                ).rowcount
            print("cancelled" if n else "no cancellable wait")


if __name__ == "__main__":
    main()
