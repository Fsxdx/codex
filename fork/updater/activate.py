"""Check a pinned candidate, wait for an idle daemon, switch, and restore on failed health."""

import argparse
import fcntl
import hashlib
import json
import os
import plistlib
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "history"))
import reader

HOME = Path.home()
ROOT = HOME / ".local/share/codex-fork"
CURRENT = HOME / ".codex/packages/app-server-daemon/current"
RECEIPT = ROOT / "switch.json"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as t:
        t.write(data)
        t.flush()
        os.fsync(t.fileno())
    os.replace(t.name, path)


def busy():
    with reader.connect("local") as c:
        cursor = None
        seen = set()
        while True:
            page = c.ask("thread/loaded/list", cursor=cursor, limit=100)
            for tid in page["data"]:
                t = c.ask("thread/read", threadId=tid)["thread"]
                if t["id"] != tid:
                    return "unverified thread"
                if t["status"]["type"] != "idle":
                    return "active or unknown thread"
                if (
                    not t.get("ephemeral")
                    and c.ask("thread/queue/list", threadId=tid, limit=1)["data"]
                ):
                    return "queued submission"
                if c.ask("thread/backgroundTerminals/list", threadId=tid, limit=1)[
                    "data"
                ]:
                    return "running terminal"
            cursor = page.get("nextCursor")
            if not cursor:
                return None
            if cursor in seen:
                raise RuntimeError("Repeated cursor")
            seen.add(cursor)


def daemon(pkg, *args):
    return json.loads(
        subprocess.check_output(
            [pkg / "bin/codex", "app-server", "daemon", *args], timeout=85, text=True
        )
    )


def can_restore():
    # A user can start work after the new daemon has begun accepting requests.
    # Only a failed startup with no socket and no owner can skip the RPC check.
    try:
        return not busy()
    except reader.Refused:
        for p in (
            HOME / ".codex/app-server-control/app-server-control.sock",
            HOME / ".codex/app-server-daemon/daemon.pid",
            HOME / ".codex/app-server-daemon/app-server.pid",
        ):
            try:
                p.stat()
            except FileNotFoundError:
                continue
            except OSError:
                return False
            return False
        return True
    except Exception:  # noqa: BLE001 - a timeout or unknown state must block rollback
        return False


def serving_executable(sock):
    """Verify the owner of the actual RPC connection, independently of PID files."""
    if sys.platform == "linux":
        pid, uid, _ = struct.unpack(
            "iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if pid <= 0 or uid != os.getuid():
            raise RuntimeError("Unexpected control socket owner")
        return Path("/proc") / str(pid) / "exe"
    if sys.platform == "darwin":
        import ctypes

        # Darwin sys/un.h defines SOL_LOCAL = 0 and LOCAL_PEERPID = 2.
        pid = sock.getsockopt(0, 2)
        path = ctypes.create_string_buffer(4096)
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        if pid <= 0 or lib.proc_pidpath(pid, path, len(path)) <= 0:
            raise RuntimeError("Cannot verify control socket owner")
        return Path(os.fsdecode(path.value))
    raise RuntimeError("Unsupported daemon platform")


def healthy(version, sha):
    info = daemon(CURRENT, "version")
    if (
        info["status"] != "running"
        or info["appServerVersion"] != version
        or digest(CURRENT / "bin/codex") != sha
    ):
        raise RuntimeError("Managed version or digest mismatch")
    with reader.connect("local") as c:
        if not serving_executable(c.ws.socket).samefile(CURRENT / "bin/codex"):
            raise RuntimeError("Serving process differs from the managed package")
        c.ask("thread/list", currentAccountOnly=True, limit=1)
        c.ask("threadSection/list", limit=1)


def desktop(pkg):
    if sys.platform != "darwin":
        return
    path = HOME / "Library/LaunchAgents/local.codex-fork.cli-path.plist"
    spec = plistlib.loads(path.read_bytes())
    args = spec["ProgramArguments"]
    if args[:3] != ["/bin/launchctl", "setenv", "CODEX_CLI_PATH"] or len(args) != 4:
        raise ValueError("Unexpected launch agent")
    args[3] = str(pkg / "bin/codex")
    old = path.read_bytes()
    write(path, plistlib.dumps(spec))
    try:
        subprocess.run(["launchctl", "setenv", "CODEX_CLI_PATH", args[3]], check=True)
    except subprocess.CalledProcessError:
        write(path, old)
        raise


def switch(pkg, version, sha):
    if (
        pkg.resolve() != pkg
        or not pkg.is_relative_to(ROOT)
        or digest(pkg / "bin/codex") != sha
    ):
        raise ValueError("Invalid package identity")
    if json.loads((pkg / "codex-package.json").read_text())["version"] != version:
        raise ValueError("Wrong package version")
    if digest(CURRENT / "bin/codex") == sha:
        healthy(version, sha)
        desktop(pkg)
        return "current"
    if busy():
        return "busy"
    # Do not consume the last space needed by active work or by rollback.
    if shutil.disk_usage(ROOT).free < 3 * 1024**3:
        return "busy"
    previous = CURRENT.resolve(strict=True)
    old_sha = digest(previous / "bin/codex")
    old_version = json.loads((previous / "codex-package.json").read_text())["version"]
    backup = ROOT / ("rollback-" + old_sha[:16])
    if not backup.exists():
        with tempfile.TemporaryDirectory(dir=ROOT) as d:
            shutil.copytree(previous, Path(d) / "backup", symlinks=True)
            (Path(d) / "backup").rename(backup)
    if digest(backup / "bin/codex") != old_sha:
        raise RuntimeError("Invalid rollback binary")
    record = {
        "package": str(pkg),
        "version": version,
        "sha": sha,
        "backup": str(backup),
        "previous": old_version,
        "old_sha": old_sha,
    }

    def mark(state):
        write(
            RECEIPT,
            json.dumps(dict(record, state=state, time=int(time.time()))).encode(),
        )

    time.sleep(2)
    if busy() or CURRENT.resolve() != previous:
        return "busy"
    mark("switching")
    try:
        daemon(pkg, "update", "--from-cli", "--yes")
        daemon(pkg, "start")
        healthy(version, sha)
        time.sleep(3)
        healthy(version, sha)
        desktop(pkg)
    except Exception as error:
        if not can_restore():
            mark("rollback_blocked")
            raise RuntimeError(
                "Rollback blocked by work or uncertain daemon state. Inspect before retrying."
            ) from error
        mark("restoring")
        daemon(backup, "update", "--from-cli", "--yes")
        daemon(backup, "start")
        healthy(old_version, old_sha)
        mark("rolled_back")
        raise
    mark("verified")
    return "verified"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--package", type=Path)
    parser.add_argument("--sha")
    parser.add_argument("--version")
    a = parser.parse_args()
    os.umask(0o077)
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / "switch.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if a.check:
            print(busy() or "idle")
            return
        if not (a.package and a.sha and a.version):
            parser.error("Provide package, version and SHA256")
        state = switch(a.package, a.version, a.sha)
        print(state)
        if state == "busy":
            raise SystemExit(75)


if __name__ == "__main__":
    main()
