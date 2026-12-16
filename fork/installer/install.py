"""Install the Fleet controller or one peer without replacing user-owned settings."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
DEST = HOME / ".local/share/codex-fleet"
PY = DEST / ".venv/bin/python"
SETTINGS = HOME / ".config/codex-fork"
backup = DEST / "backups" / str(time.time_ns())


def write(p, data):
    if p.is_symlink() or p.parent.resolve() != p.parent:
        raise ValueError(f"Unexpected symlink {p}")
    if p.exists():
        if p.read_bytes() == data:
            return False
        backup.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, backup / p.name)
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as t:
        t.write(data)
        t.flush()
        os.fsync(t.fileno())
    os.replace(t.name, p)
    return True


def run(*a, **kwargs):
    subprocess.run(a, check=True, **kwargs)


def main():
    os.umask(0o077)
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--peer")
    ap.add_argument("--provider", type=Path)
    ap.add_argument("--skip-wait", action="store_true")
    a = ap.parse_args()
    data = a.config.read_bytes()
    conf = json.loads(data)
    if a.peer and a.peer not in conf["peers"]:
        raise ValueError("Unconfigured peer")
    if not a.peer and sys.platform != "darwin":
        raise ValueError("Specify --peer on Linux")
    DEST.mkdir(parents=True, exist_ok=True)
    if DEST.resolve() != DEST or DEST.stat().st_uid != os.getuid():
        raise ValueError("Unexpected install directory")
    DEST.chmod(0o700)
    if not PY.exists():
        run(sys.executable, "-m", "venv", DEST / ".venv")
        run(PY, "-m", "pip", "install", "-r", ROOT / "fleet/requirements.txt")
    run(PY, "-I", "-B", "-c", "import websockets,mcp.server.fastmcp")
    cfg = HOME / ".codex/config.toml"
    before = cfg.read_bytes()
    entry = "peer.py" if a.peer else "server.py"
    opts = ["-I", "-B", "-u"] if a.peer else ["-E", "-s", "-B"]
    cmd = opts + [str(DEST / entry)]
    original = tomllib.loads(before.decode())
    mcp = original.get("mcp_servers", {}).get("codex_fleet")
    if mcp is not None and (mcp["command"] != str(PY) or mcp["args"] != cmd):
        raise ValueError("Existing registration differs")
    if a.provider:
        settings = json.loads(a.provider.read_bytes())
        if not settings["endpoint"].startswith("wss://") or not settings["client"]:
            raise ValueError("Invalid provider")
        SETTINGS.mkdir(parents=True, exist_ok=True)
        write(SETTINGS / "provider.json", a.provider.read_bytes())
    if not a.skip_wait:
        run(PY, "-B", ROOT / "operation-wait/install.py")
    files = (
        ["peer.py", "link.py"]
        if a.peer
        else [
            "fleet.py",
            "desktop.py",
            "thread_tools.py",
            "hub.py",
            "launch.py",
            "server.py",
            "wait_turn.py",
        ]
    )
    updated = False
    with tempfile.TemporaryDirectory(dir=DEST) as d:
        path = Path(d)
        for f in files:
            shutil.copyfile(ROOT / "fleet" / f, path / f)
        if a.peer:
            (path / "name").write_text(a.peer + "\n")
            (path / "peers.json").write_text(json.dumps(["mac", *conf["peers"]]))
        else:
            (path / "hosts.json").write_bytes(data)
        run(
            PY,
            "-E",
            "-s",
            "-B",
            "-c",
            f'import {entry[:-3]} as controller;import asyncio; print("registered tools",len(asyncio.run(controller.mcp.list_tools())))',
            cwd=path,
        )
        for f in sorted(path.iterdir(), key=lambda f: f.name == entry):
            if f.is_file():
                updated |= write(DEST / f.name, f.read_bytes())
    addition = ""
    if not mcp:
        addition = f"""
[mcp_servers.codex_fleet]
command = {json.dumps(str(PY))}
args = {json.dumps(cmd)}
cwd = {json.dumps(str(DEST))}
startup_timeout_sec = 20
tool_timeout_sec = 140
[mcp_servers.codex_fleet.tools.send_message_to_thread]
approval_mode = "approve"
[mcp_servers.codex_fleet.tools.create_thread]
approval_mode = "prompt"
"""
    if not a.peer:
        for tool in ("delete_thread", "create_side_chat"):
            if tool not in (mcp or {}).get("tools", {}):
                addition += f'\n[mcp_servers.codex_fleet.tools.{tool}]\napproval_mode = "prompt"\n'
    if addition:
        after = before + addition.encode()
        parsed = tomllib.loads(after.decode())
        if mcp:
            for tool in ("delete_thread", "create_side_chat"):
                if tool not in mcp.get("tools", {}):
                    mcp.setdefault("tools", {})[tool] = {"approval_mode": "prompt"}
        else:
            del parsed["mcp_servers"]["codex_fleet"]
            original.setdefault("mcp_servers", {})
        if parsed != original or cfg.read_bytes() != before:
            raise RuntimeError("Configuration changed, review before retrying")
        write(cfg, after)
    if not a.peer:
        run(PY, "-E", "-s", "-B", "-c", "import hub; hub.db().close()", cwd=DEST)
        socket_dir = HOME / ".codex/fleet"
        socket_dir.mkdir(mode=0o700, exist_ok=True)
        if (
            socket_dir.resolve() != socket_dir
            or socket_dir.stat().st_uid != os.getuid()
            or socket_dir.stat().st_mode & 0o077
        ):
            raise ValueError("Fleet Desktop socket needs an owner-only directory")
        write(socket_dir / "desktop-enabled", b"1\n")
    if not a.peer and updated:
        run(PY, "-E", "-s", "-B", DEST / "launch.py")
    print("installed", a.peer or "controller", "changed", updated)


if __name__ == "__main__":
    main()
