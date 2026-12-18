"""Read the current account's chat history, without resuming or subscribing to threads."""

import argparse
import contextlib
import hashlib
import html
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from websockets.exceptions import WebSocketException
from websockets.sync.client import unix_connect

CONFIG = Path.home() / ".config/codex-fork/hosts.json"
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
METHODS = {
    "initialize",
    "thread/list",
    "thread/loaded/list",
    "thread/read",
    "thread/turns/list",
    "thread/backgroundTerminals/list",
    "thread/queue/list",
    "threadSection/list",
}


class Refused(Exception):
    pass


class Pending(Exception):
    pass


def valid(value):
    if str(UUID(value)) != value:
        raise Refused("Invalid thread or turn ID")
    return value


def host_config():
    if not CONFIG.exists():
        return {"peers": [], "addresses": {}}
    if (
        CONFIG.resolve() != CONFIG
        or CONFIG.stat().st_uid != os.getuid()
        or CONFIG.stat().st_mode & 0o022
    ):
        raise Refused("Unsafe SSH host configuration")
    return json.loads(CONFIG.read_bytes())


def desktop_ids(data=None):
    """Verified labels for native actions. Never use these as SSH destinations."""
    if data is None:
        data = host_config()
    ids = data.get("desktopHostIds", {})
    if not isinstance(ids, dict):
        raise Refused("Invalid Desktop host configuration")
    seen = set()
    for label, host in ids.items():
        if (
            label == "local"
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", label)
            or not isinstance(host, str)
            or host in seen
        ):
            raise Refused("Invalid or ambiguous Desktop host")
        managed = "remote-ssh-codex-managed:"
        if host.startswith(managed):
            try:
                valid(host[len(managed) :])
            except ValueError as error:
                raise Refused("Invalid Desktop host ID") from error
        elif not re.fullmatch(
            r"remote-ssh-discovered:[a-zA-Z0-9][a-zA-Z0-9._-]{0,252}", host
        ):
            raise Refused("Invalid Desktop host ID")
        seen.add(host)
    if "desktopSelf" in data and (
        not isinstance(data["desktopSelf"], str) or data["desktopSelf"] not in ids
    ):
        raise Refused("Unknown Desktop host for this machine")
    return ids


def desktop_link(tid, destination):
    # A bare link can select the local writer over the intended SSH server.
    if destination is None:
        return None
    return f"codex://threads/{valid(tid)}?hostId={quote(destination, safe='')}"


def peers(data=None):
    if data is None:
        data = host_config()
    allowed = {}
    for name in data["peers"]:
        host = data["addresses"][name]
        if (
            name == "local"
            or name in allowed
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", name)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host)
        ):
            raise Refused("Invalid SSH host")
        allowed[name] = host
    return allowed


class Reader:
    def __init__(self, ws):
        self.ws = ws
        self.n = 0

    def ask(self, method, **params):
        if method not in METHODS:
            raise Refused("Read-only connection")
        if method == "thread/list":
            params["currentAccountOnly"] = True
        if method == "thread/read":
            params["includeTurns"] = False
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        end = time.monotonic() + 25
        while True:
            obj = json.loads(self.ws.recv(timeout=max(0, end - time.monotonic())))
            if "method" in obj:
                if "id" in obj:
                    raise Refused("Interactive request belongs to Desktop")
                if (
                    obj["method"] == "account/updated"
                    and (obj.get("params") or {}).get("reason")
                    != "workspaceRoutingReady"
                ):
                    raise Refused(
                        "Account changed during read. Check the current login."
                    )
                if time.monotonic() > end:
                    raise TimeoutError
                continue
            if obj.get("id") != self.n or "result" not in obj:
                raise Refused(f"{method} failed or reply ID did not match")
            return obj["result"]

    def pages(self, method, limit=40, bound=20, **params):
        seen = set()
        cursor = None
        for _ in range(bound):
            page = self.ask(method, cursor=cursor, limit=limit, **params)
            yield from page["data"]
            cursor = page.get("nextCursor")
            if not cursor:
                return
            if cursor in seen:
                raise Refused("Repeated page")
            seen.add(cursor)
        raise Refused("Page budget exceeded. Narrow the search.")

    def include(self, tid, parent=None):
        relation = {"attachedToThreadId": valid(parent)} if parent is not None else {}
        for archived in (False, True):
            for t in self.pages(
                "thread/list",
                archived=archived,
                includedThreadIds=[valid(tid)],
                **relation,
            ):
                if t["id"] == tid and t.get("attachedToThreadId") == parent:
                    return t
        raise Refused(
            "Chat not listed for this account and host. For a side chat supply --attached-to PARENT_ID."
        )

    def turns(self, tid, limit):
        seen = set()
        for turn in self.pages(
            "thread/turns/list",
            limit=min(8, limit),
            bound=100,
            threadId=tid,
            itemsView="full",
            sortDirection="desc",
        ):
            if turn["id"] in seen:
                raise Refused("History changed during pagination")
            seen.add(turn["id"])
            yield turn
            if len(seen) >= limit:
                break


@contextlib.contextmanager
def connect(host="local", *, config=None):
    with contextlib.ExitStack() as stack:
        if host == "local":
            p = Path.home() / ".codex/app-server-control/app-server-control.sock"
            # The daemon uses an owner-only short path when Apple's socket limit applies.
            target = p.resolve()
            if (
                not target.is_socket()
                or target.stat().st_uid != os.getuid()
                or target.parent.stat().st_uid != os.getuid()
                or target.parent.stat().st_mode & 0o022
            ):
                raise Refused("Local server unavailable")
            options = {"path": str(target)}
        else:
            allowed = peers(config)
            if host not in allowed:
                raise Refused("Unknown SSH alias")
            a, b = socket.socketpair()
            stack.enter_context(a)
            with b:
                proc = subprocess.Popen(
                    [
                        *SSH,
                        allowed[host],
                        'exec "$HOME/.codex/packages/app-server-daemon/current/bin/codex" app-server proxy',
                    ],
                    stdin=b,
                    stdout=b,
                    stderr=subprocess.DEVNULL,
                )

            def finish():
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)

            stack.callback(finish)
            options = {"sock": a}
        ws = stack.enter_context(
            unix_connect(
                uri="ws://localhost/rpc",
                max_size=48 * 1024 * 1024,
                compression=None,
                proxy=None,
                open_timeout=12,
                close_timeout=2,
                **options,
            )
        )
        r = Reader(ws)
        info = r.ask(
            "initialize",
            clientInfo={"name": "codex_history", "version": "1"},
            capabilities={"experimentalApi": True},
        )
        if (
            host == "local"
            and Path(info.get("codexHome", "")).resolve() != Path.home() / ".codex"
        ):
            raise Refused("Unexpected profile")
        ws.send('{"method":"initialized"}')
        yield r


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def delegation(i):
    if (i.get("type"), i.get("namespace"), i.get("name")) != (
        "functionCallOutput",
        "codex_app",
        "send_message_to_thread",
    ):
        return None
    text = i.get("output")
    if isinstance(text, list):
        text = "\n".join(c.get("text", "") for c in text if isinstance(c, dict))
    if not isinstance(text, str):
        return None
    match = re.fullmatch(
        r"\s*<codex_delegation>\s*<source_thread_id>\s*([0-9a-f-]{36})\s*</source_thread_id>\s*<input>(.*?)</input>\s*</codex_delegation>\s*",
        text,
        re.DOTALL,
    )
    if not match or "</input>" in match[2]:
        return None
    return match[1], html.unescape(match[2])


def reply(turns, source, turn_id, signature):
    valid(source)
    if turn_id:
        valid(turn_id)
    if (not turn_id and not signature) or (
        signature and not re.fullmatch("[a-f0-9]{64}", signature)
    ):
        raise Refused("Provide the native turn ID or the exact message SHA-256")
    found = None
    for t in turns:
        if turn_id and t["id"] != turn_id:
            continue
        inputs = [(n, val) for n, i in enumerate(t["items"]) if (val := delegation(i))]
        hits = [
            n
            for n, (s, msg) in inputs
            if s == source and (not signature or digest(msg) == signature)
        ]
        if not hits:
            if turn_id and t["status"] != "inProgress":
                raise Refused("Turn does not match the delegation")
            continue
        if (
            found
            or len(inputs) != 1
            or any(i["type"] == "userMessage" for i in t["items"])
        ):
            raise Refused("Shared or repeated delegation. Inspect this turn manually.")
        answers = [
            i["text"]
            for i in t["items"][hits[0] + 1 :]
            if i["type"] == "agentMessage"
            and i.get("phase") != "commentary"
            and i.get("text", "").strip()
        ]
        if t["status"] == "inProgress":
            raise Pending
        if t["status"] != "completed" or len(answers) != 1:
            raise Refused("No single completed answer for this delegation")
        found = {"turn": t["id"], "reply": answers[0]}
        if turn_id:
            break
    if not found:
        raise Pending
    return found


def show(turn, terminal):
    visible = []
    for item in turn["items"]:
        kind = item["type"]
        if terminal:
            if kind == "commandExecution":
                visible.append(
                    {
                        k: item.get(k)
                        for k in (
                            "id",
                            "command",
                            "status",
                            "exitCode",
                            "aggregatedOutput",
                        )
                    }
                )
        elif kind == "userMessage":
            visible.append(
                {
                    "user": "\n".join(
                        c["text"]
                        for c in item.get("content", [])
                        if c.get("type") == "text"
                    )
                }
            )
        elif kind == "agentMessage":
            visible.append({"agent": item.get("text", ""), "phase": item.get("phase")})
        elif pair := delegation(item):
            visible.append({"source": pair[0], "delegation": pair[1]})
    return {"turn": turn["id"], "status": turn["status"], "items": visible}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("hosts", "list", "read", "terminal", "reply", "digest")
    )
    parser.add_argument("thread", nargs="?")
    parser.add_argument("--host", default="local")
    parser.add_argument("--search")
    parser.add_argument("--attached-to", help="Parent thread ID for a side chat")
    parser.add_argument("--archived", action="store_true")
    parser.add_argument(
        "--desktop",
        action="store_true",
        help="List configured Desktop host IDs for native actions",
    )
    parser.add_argument("--source", default=os.getenv("CODEX_THREAD_ID"))
    parser.add_argument("--turn")
    parser.add_argument("--digest")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.desktop and args.action != "hosts":
        parser.error("--desktop applies only to hosts")
    if args.attached_to is not None:
        if args.action in ("hosts", "digest"):
            parser.error("--attached-to requires a chat action")
        valid(args.attached_to)
    if args.action == "hosts":
        return desktop_ids() if args.desktop else ["local", *peers()]
    if args.action == "digest":
        return digest(sys.stdin.read())
    limit = args.limit
    if limit is None:
        limit = 80 if args.action == "reply" else 10
    if not 1 <= limit <= 400:
        parser.error("--limit must be 1..400")
    if args.action != "list" and not args.thread:
        parser.error("Provide a thread ID")
    if args.action == "reply" and not args.source:
        parser.error("Provide --source or CODEX_THREAD_ID")
    config = host_config()
    label = config.get("desktopSelf") if args.host == "local" else args.host
    destination = desktop_ids(config).get(label)
    with connect(args.host, config=config) as r:
        if args.action == "list":
            data = []
            seen = set()
            relation = {}
            if args.attached_to:
                relation["attachedToThreadId"] = args.attached_to
            elif args.search and args.search.strip():
                relation["includeAttachedThreads"] = True
            for t in r.pages(
                "thread/list",
                archived=args.archived,
                searchTerm=args.search,
                sortKey="updated_at",
                sortDirection="desc",
                **relation,
            ):
                if args.attached_to and t.get("attachedToThreadId") != args.attached_to:
                    continue
                # The server may return several rollouts per thread. Keep the
                # most recent entry and apply the requested limit to IDs.
                if t["id"] in seen:
                    continue
                seen.add(t["id"])
                data.append(
                    {
                        k: t.get(k)
                        for k in (
                            "id",
                            "name",
                            "updatedAt",
                            "status",
                            "attachedToThreadId",
                        )
                    }
                    | {"desktopLink": desktop_link(t["id"], destination)}
                )
                if len(data) >= limit:
                    break
            return data
        tid = valid(args.thread)
        r.include(tid, args.attached_to)
        turns = r.turns(tid, limit)
        if args.action == "reply":
            answer = reply(turns, args.source, args.turn, args.digest)
            r.include(tid, args.attached_to)
            return answer
        terminal = args.action == "terminal"
        view = {
            "thread": tid,
            "desktopLink": desktop_link(tid, destination),
            "turns": [],
        }
        if terminal:
            loaded = tid in set(r.pages("thread/loaded/list"))
            view["loaded"] = loaded
            if loaded:
                view["background"] = [
                    {k: x.get(k) for k in ("itemId", "processId", "command", "cwd")}
                    for x in r.pages("thread/backgroundTerminals/list", threadId=tid)
                ]
        for t in turns:
            if not args.turn or t["id"] == args.turn:
                view["turns"].append(show(t, terminal))
                if args.turn:
                    break
        if args.turn and not view["turns"]:
            raise Refused("Turn outside requested history window")
        view["turns"].reverse()
        r.include(tid, args.attached_to)
        return view


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except Pending:
        sys.exit(75)
    except Refused as e:
        print(str(e), file=sys.stderr)
        sys.exit(2)
    except (OSError, ValueError, TypeError, KeyError, WebSocketException) as e:
        print("History unavailable:", type(e).__name__, file=sys.stderr)
        sys.exit(2)
