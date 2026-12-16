"""Seed a pinned updater checkout and install the per-user macOS timer."""

import argparse
import json
import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path.home() / ".local/share/codex-fork"
AUTO = ROOT / "auto"
SRC = Path(__file__).resolve().parents[2]
PY = ROOT.parent / "codex-fleet/.venv/bin/python"
LABEL = "local.codex-fork.updater"


def git(where, *args):
    return subprocess.check_output(["git", *args], cwd=where, text=True).strip()


def put(p, b):
    if p.exists():
        if p.read_bytes() != b:
            raise RuntimeError(f"Different installation exists at {p}")
        return
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as t:
        t.write(b)
    os.replace(t.name, p)


def main():
    if sys.platform != "darwin":
        raise SystemExit("Install on the macOS controller")
    parser = argparse.ArgumentParser()
    parser.add_argument("--builder", required=True)
    parser.add_argument("--secondary", required=True)
    parser.add_argument("--rollout", type=Path)
    args = parser.parse_args()
    hosts = [args.builder, args.secondary]
    conf = json.loads((PY.parents[2] / "hosts.json").read_text())
    if len(set(hosts)) != 2 or not set(hosts) <= set(conf["peers"]):
        raise ValueError("Select two distinct peer aliases")
    os.umask(0o077)
    AUTO.mkdir(parents=True, exist_ok=True)
    tag = git(SRC, "describe", "--tags", "--match", "rust-v[0-9]*", "--abbrev=0")
    branch = git(SRC, "branch", "--show-current")
    if git(SRC, "status", "--porcelain") or branch != "fork/" + tag.removeprefix(
        "rust-v"
    ):
        raise RuntimeError("Run from the clean release branch")
    dest = AUTO / "source"
    if not dest.exists():
        git(
            SRC,
            "clone",
            "--no-local",
            "--branch",
            branch,
            "--single-branch",
            str(SRC),
            str(dest),
        )
        git(dest, "remote", "remove", "origin")
        for field in ("user.name", "user.email"):
            git(dest, "config", field, git(SRC, "config", field))
    for ref in ("HEAD", tag):
        if git(dest, "rev-parse", ref) != git(SRC, "rev-parse", ref):
            raise RuntimeError("Source mismatch")
    state = AUTO / "state.json"
    if not state.exists():
        put(
            state,
            json.dumps({"source": str(dest), "tag": tag, "hosts": hosts}).encode(),
        )
    if args.rollout:
        data = json.loads(args.rollout.read_bytes())
        if (
            set(data["order"]) != set(hosts + ["local"])
            or "rust-v" + data["version"] != tag
            or data["state"] not in ("busy", "ready", "verified")
        ):
            raise ValueError("Incompatible rollout")
        put(AUTO / "rollout.json", args.rollout.read_bytes())
    spec = {
        "Label": LABEL,
        "ProgramArguments": [
            str(PY),
            "-E",
            "-s",
            "-B",
            str(dest / "fork/updater/update.py"),
        ],
        "WorkingDirectory": str(AUTO),
        "RunAtLoad": True,
        "StartInterval": 300,
        "ProcessType": "Background",
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        "StandardOutPath": str(AUTO / "update.log"),
        "StandardErrorPath": str(AUTO / "update.log"),
    }
    pl = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    put(pl, plistlib.dumps(spec))
    domain = f"gui/{os.getuid()}"
    if subprocess.run(
        ["launchctl", "print", domain + "/" + LABEL], capture_output=True, check=False
    ).returncode:
        subprocess.run(["launchctl", "bootstrap", domain, pl], check=True)
    subprocess.run(
        ["launchctl", "print", domain + "/" + LABEL],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    print("Updater loaded", tag, git(dest, "rev-parse", "HEAD"))


if __name__ == "__main__":
    main()
