"""User-scoped Codex app-server client. No listener, arbitrary hosts or shell input."""

import fcntl
import json
import re
import socket
import subprocess
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from websockets.exceptions import WebSocketException
from websockets.sync.client import unix_connect

CONFIG = Path(__file__).with_name("hosts.json")
SETTINGS = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}


def destinations(settings):
    hosts = {"local": None}
    for key, address in settings.get("addresses", {}).items():
        if (
            key in ("local", "mac")
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", key)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", address)
        ):
            raise ValueError("Invalid host configuration")
        hosts[key] = address
    peers = set(settings.get("peers", []))
    if not peers <= hosts.keys() - {"local"}:
        raise ValueError("Unknown peer")
    return hosts, peers


HOSTS, PEERS = destinations(SETTINGS)


def workspace(host, index=0):
    roots = SETTINGS.get("roots", {}).get(host, [])
    if type(index) is not int or not 0 <= index < len(roots):
        raise ValueError("Unknown workspace")
    value = roots[index]
    if not Path(value).is_absolute() or ".." in Path(value).parts:
        raise ValueError("Invalid workspace path")
    return value


SOCK = Path.home() / ".codex/app-server-control/app-server-control.sock"
PROXY = (
    'exec "$HOME/.codex/packages/app-server-daemon/current/bin/codex" app-server proxy'
)
SSH = [
    "/usr/bin/ssh",
    "-T",
    "-oBatchMode=yes",
    "-oConnectTimeout=8",
    "-oStrictHostKeyChecking=yes",
    "-oClearAllForwardings=yes",
    "-oForwardAgent=no",
    "-oForwardX11=no",
    "-oControlMaster=no",
    "-oControlPath=none",
]
URI = "ws://localhost/rpc"


def check_id(value):
    if str(uuid.UUID(value)) != value:
        raise ValueError("Expected canonical UUID")
    return value


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class RPCError(RuntimeError):
    pass


class Client:
    def __init__(self, ws):
        self.ws = ws
        self.seq = 0
        self.observer = False

    def request(self, method, **params):
        self.seq += 1
        self.ws.send(json.dumps({"id": self.seq, "method": method, "params": params}))
        deadline = time.monotonic() + 35
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(method)
            msg = json.loads(self.ws.recv(timeout=remaining))
            if "method" in msg:
                # A non-interactive observer must never grant approvals.
                # A Fleet worker only observes the owner's decision via
                # activeFlags. Leave the request unanswered for the UI and
                # continue to the matching response, even on a shared socket.
                if "id" in msg and not self.observer:
                    raise RPCError("Needs an interactive client: " + msg["method"])
                continue
            if msg.get("id") != self.seq:
                raise RPCError("Unexpected response ID")
            if "error" in msg:
                raise RPCError(method + ": " + str(msg["error"].get("message"))[:500])
            return msg["result"]


@contextmanager
def connect(host, *, desktop=False):
    if host not in HOSTS:
        raise ValueError("Use list_hosts for allowed host names")
    with ExitStack() as stack:
        options = {
            "uri": URI,
            "max_size": 64 * 1024 * 1024,
            "proxy": None,
            "compression": None,
            "open_timeout": 14,
            "close_timeout": 1,
        }
        if HOSTS[host]:
            a, b = socket.socketpair()
            stack.callback(a.close)
            with b:
                proc = subprocess.Popen(
                    [*SSH, HOSTS[host], PROXY],
                    stdin=b,
                    stdout=b,
                    stderr=subprocess.DEVNULL,
                )
                stack.callback(stop, proc)
            options["sock"] = a
        else:
            v2 = SOCK.parents[1] / "fleet/desktop-v2.sock"
            path = v2 if v2.is_socket() else SOCK.parents[1] / "fleet/desktop.sock"
            options["path"] = str(path if desktop else SOCK)
        try:
            ws = stack.enter_context(unix_connect(**options))
            c = Client(ws)
            c.desktop = desktop
            c.desktop_resume = desktop and options.get("path", "").endswith(
                "/desktop-v2.sock"
            )
            c.info = c.request(
                "initialize",
                clientInfo={"name": "codex_fleet", "version": "1.0"},
                capabilities={"experimentalApi": True},
            )
            ws.send(json.dumps({"method": "initialized"}))
        except (OSError, WebSocketException, EOFError) as e:
            raise ConnectionError(
                f"{host}: check SSH, known_hosts and app-server ({type(e).__name__})"
            ) from e
        yield c


def meta(c, tid):
    response = c.request("thread/read", threadId=check_id(tid), includeTurns=False)
    t = {**response["thread"], "readState": response.get("readState")}
    if t["id"] != tid:
        raise RPCError("Thread ID mismatch")
    return t


def other_writer(host, t):
    if host != "local" or t["status"]["type"] != "notLoaded":
        return False
    # Advisory check only. app-server enforces ownership when resuming.
    lock = SOCK.parents[1] / "thread-writer-locks" / (check_id(t["id"]) + ".lock")
    try:
        with lock.open("rb") as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        pass
    except BlockingIOError:
        return True
    return False


def brief(t):
    return {
        "thread_id": t["id"],
        "title": (t.get("name") or t.get("preview") or "")[:160],
        "cwd": t.get("cwd"),
        "daemon_status": t.get("status"),
        "updated": t.get("updatedAt"),
        "read_state": t.get("readState"),
        "project_id": t.get("projectId"),
        "section_id": (t.get("section") or {}).get("id")
        if isinstance(t.get("section"), dict)
        else t.get("sectionId"),
    }


def page(c, tid, limit, cursor=None, view="full"):
    return c.request(
        "thread/turns/list",
        threadId=check_id(tid),
        limit=limit,
        cursor=cursor,
        sortDirection="desc",
        itemsView=view,
    )


def clip(text, n):
    if len(text) <= n:
        return text
    return text[: n // 2] + "\n…[truncated]…\n" + text[-n // 2 :]


def visible(turn, n):
    users, agents = [], []
    for item in turn.get("items", []):
        if item["type"] == "userMessage":
            users.extend(x["text"] for x in item["content"] if x["type"] == "text")
        if item["type"] == "agentMessage":
            agents.append(item["text"])
    return {
        "turn_id": turn["id"],
        "status": turn["status"],
        "user": clip("\n".join(users), n // 3),
        "agent": clip("\n".join(agents), 2 * n // 3),
        "error": clip((turn.get("error") or {}).get("message", ""), 500),
    }


def threads(host, search, limit, cursor, archived):
    if not 1 <= limit <= 30:
        raise ValueError("limit must be 1..30")
    with connect(host) as c:
        r = c.request(
            "thread/list",
            limit=limit,
            cursor=cursor,
            currentAccountOnly=True,
            sortKey="updated_at",
            searchTerm=search or None,
            archived=archived,
        )
        return {
            "host": host,
            "threads": [
                brief({**t, "readState": (r.get("readStates") or {}).get(t["id"])})
                for t in r["data"]
            ],
            "next_cursor": r.get("nextCursor"),
        }


def history(host, tid, limit, cursor, comments=False):
    if not 1 <= limit <= 8:
        raise ValueError("limit must be 1..8")
    with connect(host) as c:
        t = meta(c, tid)
        p = page(c, tid, limit, cursor, "full" if comments else "summary")
        locked = other_writer(host, t)
        turns = [visible(x, 16000 // limit) for x in p["data"]]
        if not cursor and turns and turns[0]["status"] == "interrupted":
            if locked:
                turns[0]["status"] = "open_in_another_app"
            elif t["status"]["type"] == "active":
                turns[0]["status"] = "unconfirmed"
        return dict(
            host=host,
            **brief(t),
            turns=turns,
            next_cursor=p.get("nextCursor"),
            other_writer=locked,
            snapshot_only=t["status"]["type"] == "notLoaded",
        )


def lookup(c, tid, turn_id):
    # Never substitute a later turn's answer for the requested one.
    cursor = None
    for limit in (5, 25, 50, 50):
        p = page(c, tid, limit, cursor, "summary")
        for t in p["data"]:
            if t["id"] == turn_id:
                return t, (not cursor and t is p["data"][0])
        cursor = p.get("nextCursor")
        if not cursor:
            break
    return None, False


def observe(c, host, tid, turn_id, seconds):
    start = time.monotonic()
    end = start + seconds
    result = {"host": host, "thread_id": tid, "turn_id": turn_id}
    stable_since = None
    while True:
        t, latest = lookup(c, tid, turn_id)
        state = meta(c, tid)
        now = time.monotonic()
        status = state["status"]
        active = status["type"] == "active"
        observed = t["status"] if t else "not_in_recent_history"
        # A newly started turn may be persisted before the server marks it live.
        if latest and observed == "interrupted":
            if other_writer(host, state):
                return dict(**result, status="open_in_another_app", snapshot_only=True)
            if active:
                stable_since = None
                observed = "inProgress"
            elif stable_since is None or now - stable_since < 2:
                if stable_since is None:
                    stable_since = now
                observed = "unconfirmed"
        if observed in ("completed", "failed", "interrupted"):
            return {**result, **visible(t, 16000)}
        if (
            status.get("activeFlags")
            or now >= end
            or (not active and observed != "unconfirmed" and now - start > 4)
        ):
            return dict(**result, status=observed, daemon_status=status)
        time.sleep(min(2.5, max(0, end - now)))


def wait(host, tid, turn_id, seconds):
    check_id(turn_id)
    if not 0 <= seconds <= 86400:
        raise ValueError("Invalid timeout")
    with connect(host) as c:
        return observe(c, host, tid, turn_id, seconds)


def ensure_idle(t):
    if t["status"]["type"] != "idle":
        raise RPCError("Not idle. No message submitted: " + str(t["status"]))


def dispatch(
    host, tid, message, seconds, title=None, workspace_index=0, writable=False
):
    if not message.strip() or len(message) > 30000 or not 0 <= seconds <= 60:
        raise ValueError("Provide 1..30000 characters and wait_seconds 0..60")
    msg_id = str(uuid.uuid4())
    with connect(host) as c:
        if tid is None:
            if not title or len(title) > 120:
                raise ValueError("Provide a short title")
            cwd = workspace(host, workspace_index)
            t = c.request(
                "thread/start",
                cwd=cwd,
                sandbox="workspace-write" if writable else "read-only",
                approvalPolicy="on-request",
            )["thread"]
            tid = check_id(t["id"])
        else:
            t = meta(c, tid)
            if other_writer(host, t):
                raise RPCError("Open in another app. No message submitted.")
            if t["status"]["type"] == "notLoaded":
                t = c.request("thread/resume", threadId=tid, excludeTurns=True)[
                    "thread"
                ]
                if t["id"] != tid:
                    raise RPCError("Resume returned a different thread")
            ensure_idle(t)
        receipt = {"host": host, "thread_id": tid, "message_id": msg_id}
        try:
            turn = c.request(
                "turn/start",
                threadId=tid,
                clientUserMessageId=msg_id,
                input=[{"type": "text", "text": message}],
            )
            receipt.update(turn_id=turn["turn"]["id"], status="submitted")
            if title:
                c.request("thread/name/set", threadId=tid, name=title)
            if seconds:
                reply = observe(c, host, tid, receipt["turn_id"], seconds)
                reply.pop("user", None)
                receipt.update(reply)
        except (
            RPCError,
            OSError,
            WebSocketException,
            EOFError,
            KeyError,
            ValueError,
        ) as e:
            receipt.setdefault("status", "delivery_unknown")
            receipt["warning"] = f"{str(e)[:350]}. Read thread before any retry."
        return receipt
