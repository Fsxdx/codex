#!/usr/bin/env python3
"""Read-only, bounded waits. stdout contains one compact result, never provider logs."""

import argparse
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path
from uuid import UUID

OK, FAILED, PENDING, DEADLINE, BROKEN = 0, 1, 75, 124, 125
RESTORABLE = frozenset({"nirvana", "yql", "yt", "ci", "file"})
LABEL = {
    OK: "ready",
    FAILED: "failed",
    PENDING: "pending",
    DEADLINE: "review",
    BROKEN: "check_error",
}


class Temporary(Exception):
    pass


def mcp(server, tool, args, timeout):
    settings = json.loads(
        (Path.home() / ".config/codex-fork/provider.json").read_text()
    )
    ya = Path(settings["client"]).expanduser()
    if not ya.is_absolute() or not settings["endpoint"].startswith("wss://"):
        raise ValueError("Invalid MCP provider configuration")
    cmd = [str(ya), "tool", "mcp", "cli", "--no-browser", "--raw", "--tool", tool]
    for k, v in args.items():
        cmd.extend(["--arg", k + ":" + (v if isinstance(v, str) else json.dumps(v))])
    cmd.append(settings["endpoint"] + server)
    p = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
    )
    if p.returncode:
        raise Temporary("MCP exit " + str(p.returncode))
    r = json.loads(p.stdout)["result"]
    if r.get("isError") or len(r["content"]) != 1:
        raise ValueError
    return r["content"][0]["text"]


def phase(item):
    status = item["status"].lower()
    result = (item.get("result") or "undefined").lower()
    if {status, result} & {
        "failure",
        "failed",
        "error",
        "cancel",
        "canceled",
        "cancelled",
        "skipped",
        "aborted",
    }:
        return FAILED
    if status in ("completed", "finished", "success"):
        return OK if result == "success" else BROKEN
    if status in (
        "running",
        "waiting",
        "pending",
        "queued",
        "new",
        "created",
        "initializing",
        "starting",
        "draft",
        "idle",
        "not_started",
        "notstarted",
        "ready",
        "paused",
        "stopping",
        "executing",
    ) and result in ("undefined", "unknown", "none"):
        return PENDING
    return BROKEN


def nirvana(a, timeout):
    args = {"workflow_instance_id": a.id}
    if a.blocks:
        args["blocks"] = a.blocks
    graph = json.loads(mcp("nirvana", "get_execution_state", args, timeout))
    if graph["workflowInstanceId"] != a.id:
        raise ValueError
    state = phase(graph)
    if state in (FAILED, BROKEN) or not a.blocks:
        return state
    states = []
    for name in a.blocks:
        matches = [
            b
            for b in graph["blocks"]
            if name in (b.get("blockCode"), b.get("blockGuid"))
        ]
        if len(matches) != 1:
            return BROKEN
        b = matches[0]
        # Nirvana returns undefined/undefined before upstream dependencies finish.
        if state == PENDING and b.get("status") == b.get("result") == "undefined":
            states.append(PENDING)
        else:
            states.append(phase(b))
    if FAILED in states:
        return FAILED
    if BROKEN in states or (state == OK and PENDING in states):
        return BROKEN
    return PENDING if PENDING in states else OK


def yql(a, timeout):
    text = mcp("yql", "check_status", {"operation_id": a.id}, timeout)
    if re.findall(r"(?m)^Operation ID: (\S+)$", text) != [a.id]:
        raise ValueError
    (status,) = re.findall(r"(?m)^Status: (\S+)$", text)
    if status in ("PENDING", "RUNNING", "IDLE", "ABORTING"):
        return PENDING
    if status in ("ERROR", "ABORTED"):
        return FAILED
    return OK if status == "COMPLETED" else BROKEN


def external(a, timeout):
    if a.kind == "yt":
        text = mcp(
            "yt",
            "common_client_get_operation",
            {
                "method": "get_operation",
                "cluster": a.cluster,
                "operation_id": a.id,
                "attributes": ["id", "state"],
            },
            timeout,
        )
        r = json.loads(text)
        # YT MCP may wrap the serialized operation in a JSON string.
        if isinstance(r, str):
            r = json.loads(r)
        if (
            not isinstance(r, dict)
            or r.get("id") != a.id
            or not isinstance(r.get("state"), str)
        ):
            return BROKEN
        state = r["state"].lower()
        if state == "completed":
            return OK
        if state in ("aborted", "failed", "lost"):
            return FAILED
        if state in (
            "starting",
            "initializing",
            "preparing",
            "materializing",
            "pending",
            "running",
            "completing",
            "aborting",
            "failing",
            "reviving",
            "revive_initializing",
            "orphaned",
        ):
            return PENDING
        return BROKEN
    server, tool = (
        ("ci", "get_action_launch")
        if a.process == "action"
        else ("cd", "get_release_launch")
    )
    r = json.loads(mcp(server, tool, {"flow_launch_id": a.id}, timeout))
    if r.get("flow_launch_id") != a.id:
        return BROKEN
    version = r.get("state_version")
    a.ci_interval = (
        min(180, getattr(a, "ci_interval", 60) + 60)
        if getattr(a, "seen", False) and getattr(a, "version", None) == version
        else 60
    )
    a.version, a.seen = version, True
    state = r["status"].upper()
    if state == "FINISHED":
        return OK
    if state in ("FAILURE", "START_ERROR", "CANCELED", "CANCELLED"):
        return FAILED
    if state in ("IDLE", "WAITING_FOR_MANUAL_TRIGGER", "RUNNING_WITH_ERRORS"):
        return DEADLINE
    if state in (
        "STARTING",
        "RUNNING",
        "CANCELLING",
        "CLEANING",
        "WAITING_FOR_STAGE",
        "WAITING_FOR_SCHEDULE",
    ):
        return PENDING
    return BROKEN


def file_ready(a, timeout):
    path = Path(a.path)
    if not path.parent.is_dir() or not os.access(path.parent, os.X_OK):
        return BROKEN
    try:
        info = path.stat()
    except FileNotFoundError:
        return BROKEN if path.is_symlink() else PENDING
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.R_OK):
        return BROKEN
    return OK if info.st_size else PENDING


def check(a, timeout):
    # argv only. A check must never submit or restart a job.
    p = subprocess.run(
        a.argv,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return p.returncode if p.returncode in (OK, FAILED, PENDING) else BROKEN


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--durable",
        action="store_true",
        help="require recovery in the owning Codex thread (automatic for typed Codex waits)",
    )
    mode.add_argument(
        "--foreground",
        action="store_true",
        help="wait in this process only, without journal or recovery",
    )
    mode.add_argument(
        "--after",
        help="continue the same watch after consuming its operation-wait/UUID receipt",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="validate first response, exit 75 if pending",
    )
    p.add_argument("--interval", type=int, default=60, help="seconds between checks")
    p.add_argument(
        "--timeout", type=int, default=14400, help="seconds until review (max 18000)"
    )
    sub = p.add_subparsers(dest="kind", required=True)
    n = sub.add_parser("nirvana", help="watch graph or all named mandatory blocks")
    n.add_argument("id")
    n.add_argument("blocks", nargs="*")
    sub.add_parser("yql").add_argument("id")
    yt = sub.add_parser("yt")
    yt.add_argument(
        "cluster", choices=["hahn", "arnold", "kolmogorov", "watt", "hume", "freud"]
    )
    yt.add_argument("id")
    ci = sub.add_parser("ci")
    ci.add_argument("process", choices=["action", "release"])
    ci.add_argument("id")
    sub.add_parser(
        "file", help="nonempty readable file, published atomically"
    ).add_argument("path")
    sub.add_parser(
        "check", help="read-only command: 0 ready, 75 pending, 1 failed"
    ).add_argument("argv", nargs=argparse.REMAINDER)
    a = p.parse_args(argv)
    if a.after and a.once:
        p.error("--after requires a new wait")
    if not 1 <= a.timeout <= 18000 or a.interval < (
        1 if a.kind in ("file", "check") else 10
    ):
        p.error("invalid timeout or interval")
    if a.kind == "yt" and not re.fullmatch(
        r"[a-fA-F0-9]{1,8}(?:-[a-fA-F0-9]{1,8}){3}", a.id
    ):
        p.error("expected a YT operation ID")
    if a.kind == "ci" and (
        not re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,256}", a.id) or a.interval < 60
    ):
        p.error("expected a flow_launch_id and an interval >=60")
    if a.kind == "check" and not a.argv:
        p.error("provide a read-only command")
    if a.kind == "yql" and not re.fullmatch("[a-f0-9]{24}", a.id):
        p.error("expected a YQL operation ID")
    if a.kind == "nirvana":
        try:
            a.id = str(UUID(a.id))
        except ValueError:
            p.error("expected an instance UUID")
    deadline = time.time() + a.timeout
    automatic = (
        not a.foreground
        and a.kind in RESTORABLE
        and os.environ.get("CODEX_THREAD_ID")
        and os.environ.get("CODEX_TOOL_CALL_ID")
    )
    if not a.once and (a.durable or a.after or automatic):
        import recovery

        try:
            with recovery.track(a, deadline=deadline) as (finish, cancelled):
                return monitor(a, deadline, finish, cancelled)
        except recovery.Unconfirmed as e:
            print(str(e), file=__import__("sys").stderr)
            return BROKEN
        except (
            OSError,
            ValueError,
            RuntimeError,
            KeyError,
            recovery.sqlite3.Error,
        ) as e:
            print(
                "durable watch unavailable:",
                type(e).__name__,
                "check state directory permissions and CODEX_THREAD_ID",
                file=__import__("sys").stderr,
            )
            return BROKEN
    return monitor(a, deadline)


def monitor(a, deadline, finish=None, cancelled=None):
    probe = {
        "yt": external,
        "ci": external,
        "check": check,
        "file": file_ready,
        "nirvana": nirvana,
        "yql": yql,
    }[a.kind]
    end = time.monotonic() + a.timeout

    def remaining():
        # A monotonic clock may pause during suspend. A wall clock can move back.
        return min(deadline - time.time(), end - time.monotonic())

    def pause(seconds):
        # Recheck the deadline after wake without polling the provider more often.
        while seconds > 0:
            part = min(30, seconds, remaining())
            if part <= 0:
                return
            time.sleep(part)
            seconds -= part

    if a.kind == "ci" and not a.once:
        # A --once check already established the baseline.
        pause(a.interval)
    errors = 0
    detail = ""
    while True:
        if cancelled and cancelled():
            print("wait cancelled")
            return 0
        left = remaining()
        if left <= 0:
            rc = DEADLINE
            break
        try:
            rc = probe(a, min(60, left))
            errors = 0
            detail = ""
        except (Temporary, subprocess.TimeoutExpired) as exc:
            errors += 1
            detail = str(exc) if isinstance(exc, Temporary) else "probe_timeout"
            if remaining() <= 0:
                rc = DEADLINE
                break
            if a.once or errors >= 3:
                rc = BROKEN
                break
            rc = PENDING
        except (ValueError, TypeError, AttributeError, KeyError, OSError) as exc:
            rc, detail = BROKEN, type(exc).__name__
        if rc != PENDING or a.once:
            break
        pause(max(a.interval, getattr(a, "ci_interval", 0)))
    receipt = finish(rc) if finish else ""
    print(
        " ".join(
            s for s in (a.kind, getattr(a, "id", ""), LABEL[rc], detail, receipt) if s
        ),
        flush=True,
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
