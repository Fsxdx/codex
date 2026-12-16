import os
import plistlib
import subprocess
from pathlib import Path

d = Path.home() / ".local/share/codex-fleet"
domain = f"gui/{os.getuid()}"
os.umask(0o077)
import fleet

for h in sorted(fleet.PEERS):
    label = "local.codex-fleet." + h
    p = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    config = {
        "Label": label,
        "ProgramArguments": [
            str(d / ".venv/bin/python"),
            "-E",
            "-s",
            "-B",
            str(d / "hub.py"),
            h,
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 20,
        "WorkingDirectory": str(d),
        "StandardErrorPath": str(d / (h + ".log")),
        "ProcessType": "Background",
    }
    if p.exists():
        assert plistlib.loads(p.read_bytes()) == config
        subprocess.run(
            ["launchctl", "kickstart", "-k", domain + "/" + label], check=True
        )
    else:
        with p.open("xb") as file:
            plistlib.dump(config, file)
        subprocess.run(["launchctl", "bootstrap", domain, str(p)], check=True)
    print(label)
