"""Install the fork's operation-wait module for this OS user, without restarting Codex."""

import argparse
import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path.home()
HERE = Path(__file__).resolve().parent
DEST = HOME / ".agents/skills/operation-wait"
PY = HOME / ".local/share/codex-fork/runtime/bin/python"
STATE = HOME / ".local/state/codex-operation-wait"
SCRIPT = DEST / "scripts/recovery.py"


def put(p, b):
    if p.is_symlink():
        raise RuntimeError("Refusing to overwrite symlink")
    if p.exists() and p.read_bytes() == b:
        return
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as t:
        t.write(b)
        t.flush()
        os.fsync(t.fileno())
    os.replace(t.name, p)


def run(*a, **kwargs):
    return subprocess.run(a, check=True, **kwargs)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--previous-python", type=Path)
    previous = parser.parse_args().previous_python
    if not __debug__:
        raise RuntimeError("Run installer without -O")
    assert sys.platform in ("darwin", "linux")
    assert DEST.resolve() == DEST and (DEST / "scripts").resolve() == DEST / "scripts"
    assert STATE.resolve() == STATE
    run(str(PY), "-I", "-B", "-c", "from websockets.sync.client import unix_connect")
    run(
        str(PY),
        "-B",
        "-m",
        "unittest",
        "-q",
        "test_wait",
        "test_recovery",
        "test_history",
        cwd=HERE,
    )
    STATE.mkdir(parents=True, exist_ok=True)
    assert STATE.stat().st_uid == os.getuid() and STATE.stat().st_mode & 0o077 == 0

    def install_scripts():
        (DEST / "scripts").mkdir(parents=True, exist_ok=True)
        backup = STATE / "before-recovery"
        if not backup.exists():
            shutil.copytree(DEST, backup, symlinks=True)
        for name in (
            "recovery.py",
            "wait.py",
            "test_recovery.py",
            "test_wait.py",
            "test_history.py",
        ):
            put(DEST / "scripts" / name, (HERE / name).read_bytes())

    # No arbitrary shell, command, credential or application permission in the timer.
    if sys.platform == "darwin":
        label = "local.codex-fork.operation-recovery"
        pl = HOME / "Library/LaunchAgents" / (label + ".plist")
        domain = f"gui/{os.getuid()}"
        spec = {
            "Label": label,
            "ProgramArguments": [str(PY), "-E", "-s", "-B", str(SCRIPT), "tick"],
            "RunAtLoad": True,
            "StartInterval": 30,
            "ProcessType": "Background",
            "EnvironmentVariables": {
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            },
            "StandardErrorPath": str(STATE / "errors.log"),
        }
        old = pl.read_bytes() if pl.exists() else None
        change = old is not None and plistlib.loads(old) != spec
        if change:
            expected = dict(
                spec, ProgramArguments=[str(previous), *spec["ProgramArguments"][1:]]
            )
            if not previous or plistlib.loads(old) != expected or pl.is_symlink():
                raise ValueError("existing job differs")
        status = subprocess.run(
            ["launchctl", "print", domain + "/" + label],
            capture_output=True,
            check=False,
        )
        if change and not status.returncode:
            if b"state = not running" not in status.stdout:
                raise RuntimeError("Wait for the current recovery check to finish")
            run("launchctl", "bootout", domain + "/" + label)
        try:
            install_scripts()
            put(pl, plistlib.dumps(spec))
            if change or status.returncode:
                run("launchctl", "bootstrap", domain, str(pl))
        except Exception:
            if change:
                put(pl, old)
                if not status.returncode:
                    run("launchctl", "bootstrap", domain, str(pl))
            raise
        run("launchctl", "print", domain + "/" + label, stdout=subprocess.DEVNULL)
    else:
        root = HOME / ".config/systemd/user"
        root.mkdir(parents=True, exist_ok=True)
        name = "codex-fork-operation-recovery"
        service = f"""[Unit]
Description=Resume interrupted Codex operation waits

[Service]
Type=oneshot
UMask=0077
TimeoutStartSec=10min
ExecStart={PY} -E -s -B {SCRIPT} tick
"""
        timer = """[Unit]
Description=Check interrupted Codex operation waits

[Timer]
OnStartupSec=10s
OnUnitInactiveSec=30s
AccuracySec=3s

[Install]
WantedBy=timers.target
"""
        for suffix, body in (("timer", timer), ("service", service)):
            p = root / (name + "." + suffix)
            allowed = {body}
            if previous and suffix == "service":
                allowed.add(body.replace(f"ExecStart={PY} ", f"ExecStart={previous} "))
            if p.is_symlink() or (p.exists() and p.read_text() not in allowed):
                raise ValueError("existing unit differs")
        install_scripts()
        for suffix, body in (("timer", timer), ("service", service)):
            put(root / (name + "." + suffix), body.encode())
        run("systemctl", "--user", "daemon-reload")
        run("systemctl", "--user", "enable", "--now", name + ".timer")
        run("systemctl", "--user", "is-active", name + ".timer")
    put(DEST / "SKILL.md", (HERE / "SKILL.md").read_bytes())
    print(
        "operation-wait installed", hashlib.sha256(SCRIPT.read_bytes()).hexdigest()[:16]
    )


if __name__ == "__main__":
    main()
