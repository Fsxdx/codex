"""Stage the same reviewed source on explicit SSH peers. Send aliases, never the controller config."""

import argparse
import concurrent.futures
import json
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "fork/fleet"))
import fleet


def stage(h, host, peers, source, install):
    if (
        h not in peers
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host)
        or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", h)
    ):
        raise ValueError("Unconfigured peer")
    target = ".local/share/codex-fork/control"
    with tempfile.TemporaryDirectory() as d:
        path = Path(d)
        (path / "peers.json").write_text(json.dumps({"peers": peers}))
        with tarfile.open(path / "files.tgz", "w:gz") as tar:
            for folder in ("fleet", "installer", "operation-wait", "tests", "updater"):
                for f in (ROOT / "fork" / folder).iterdir():
                    if (
                        f.suffix in (".py", ".sh", ".md")
                        or f.name == "requirements.txt"
                    ):
                        tar.add(f, arcname=str(f.relative_to(ROOT)), recursive=False)
            for f in ["check_daemon_package.py", "check_background_wake.py"]:
                tar.add(ROOT / "scripts" / f, arcname="scripts/" + f)
            tar.add(path / "peers.json", arcname="peers.json")
            if source:
                tar.add(source, arcname="provider.json", recursive=False)
        command = f"set -eu; umask 077; mkdir -p {target}; cd {target}; tar -xzf -; "
        if install:
            command += (
                "python3 -B fork/installer/install.py --config peers.json --peer "
                + shlex.quote(h)
            )
            if source:
                command += " --provider provider.json"
        else:
            command += "echo staged"
        with (path / "files.tgz").open("rb") as f:
            subprocess.run(
                [*fleet.SSH, host, command], stdin=f, check=True, timeout=140
            )
        print(h, "installed" if install else "staged")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--provider", type=Path)
    p.add_argument("--install", action="store_true")
    a = p.parse_args()
    conf = json.loads(a.config.read_bytes())
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        list(
            pool.map(
                lambda h: stage(
                    h, conf["addresses"][h], conf["peers"], a.provider, a.install
                ),
                conf["peers"],
            )
        )
