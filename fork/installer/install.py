"""Install the read-only chat CLI and the independent operation watcher."""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
DEST = HOME / ".local/share/codex-fork"
PY = DEST / "runtime/bin/python"
SETTINGS = HOME / ".config/codex-fork"
SKILL = HOME / ".agents/skills/codex-history"
BACKUP = DEST / "snapshots" / str(time.time_ns())


def write(p, data, mode=0o600):
    if p.is_symlink() or p.parent.resolve() != p.parent:
        raise ValueError(f"Unexpected symlink {p}")
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if p.exists():
        if p.read_bytes() == data and (p.stat().st_mode & 0o777) == mode:
            return
        BACKUP.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(p, BACKUP / p.name)
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as t:
        t.write(data)
        os.fchmod(t.fileno(), mode)
        t.flush()
        os.fsync(t.fileno())
    os.replace(t.name, p)


def run(*a, **kwargs):
    subprocess.run(a, check=True, **kwargs)


def main():
    os.umask(0o077)
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--config", type=Path, help="Local list of direct SSH read destinations"
    )
    ap.add_argument("--provider", type=Path)
    ap.add_argument("--previous-python", type=Path)
    ap.add_argument("--skip-wait", action="store_true")
    args = ap.parse_args()
    for path in (
        DEST,
        DEST / "runtime",
        DEST / "history",
        SETTINGS,
        SKILL,
        HOME / ".local/bin",
    ):
        if path.resolve() != path:
            raise ValueError("Unexpected install symlink")
    DEST.mkdir(mode=0o700, parents=True, exist_ok=True)
    if DEST.stat().st_uid != os.getuid() or DEST.stat().st_mode & 0o077:
        raise ValueError("Private install directory required")
    if not PY.exists():
        run(sys.executable, "-m", "venv", DEST / "runtime")
        run(PY, "-I", "-m", "pip", "install", "-r", ROOT / "history/requirements.txt")
    run(PY, "-I", "-B", "-c", "from websockets.sync.client import unix_connect")
    run(PY, "-B", "-m", "unittest", "discover", "-s", ROOT / "history", "-q")
    if args.config:
        data = args.config.read_bytes()
        run(
            PY,
            "-E",
            "-s",
            "-B",
            "-c",
            "import json,sys,reader; d=json.load(sys.stdin); reader.peers(d); reader.desktop_ids(d)",
            input=data,
            cwd=ROOT / "history",
        )
        write(SETTINGS / "hosts.json", data)
    if args.provider:
        settings = json.loads(args.provider.read_bytes())
        if not settings["endpoint"].startswith("wss://") or not settings["client"]:
            raise ValueError("Invalid provider")
        write(SETTINGS / "provider.json", args.provider.read_bytes())
    script = DEST / "history/reader.py"
    entry = HOME / ".local/bin/codex-history"
    if entry.exists() and b"# codex-fork history\n" not in entry.read_bytes():
        raise ValueError("Unexpected pre-existing CLI")
    write(script, (ROOT / "history/reader.py").read_bytes())
    wrapper = f'#!/bin/sh\n# codex-fork history\nexec {shlex.quote(str(PY))} -I -B {shlex.quote(str(script))} "$@"\n'
    write(entry, wrapper.encode(), 0o700)
    run(entry, "hosts")
    write(SKILL / "SKILL.md", (ROOT / "history/SKILL.md").read_bytes())
    if not args.skip_wait:
        previous = (
            ["--previous-python", args.previous_python] if args.previous_python else []
        )
        run(PY, "-B", ROOT / "operation-wait/install.py", *previous)
    print("history installed")


if __name__ == "__main__":
    main()
