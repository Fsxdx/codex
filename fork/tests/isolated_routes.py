"""Check all six directions over SSH with candidate daemons and private relays."""

import json
import re
import shlex
import shutil
import subprocess
import sys
import threading
import uuid
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "operation-wait"), str(ROOT / "fleet")]
import test_restart as fixture


def respond(calls):
    words = re.findall(r"Reply only with ([0-9a-f]{8})", str(calls[-1]["input"]))
    text = words[-1] if words else "missing"
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


def peer(nonce, package, host, peers):
    if not re.fullmatch("[a-f0-9]{32}", nonce):
        raise ValueError("Invalid probe ID")
    base = Path.home() / ".local/share/codex-fork"
    pkg = (Path.home() / package).resolve(strict=True)
    if not pkg.is_relative_to(base):
        raise ValueError("Unexpected candidate")
    fixture.BINARY = pkg / "bin/codex"
    d = Path("/tmp") / ("fleet-" + nonce)
    d.mkdir(mode=0o700)
    try:
        with fixture.isolated(respond) as (home, _, _, _):
            (d / "home").symlink_to(home)
            for name in ("peer.py", "link.py"):
                shutil.copyfile(ROOT / "fleet" / name, d / name)
            (d / "name").write_text(host)
            (d / "peers.json").write_text(peers)
            print(home, flush=True)
            sys.stdin.readline()
    finally:
        shutil.rmtree(d)


def main(path):
    import fleet

    config = Path.home() / ".local/share/codex-fleet/hosts.json"
    fleet.HOSTS, fleet.PEERS = fleet.destinations(json.loads(config.read_text()))
    # Use the configured controller allowlist, with the candidate's Python code.
    import hub
    import routes

    release = json.loads(Path(path).read_text())
    peers = release["order"][1:]
    if len(set(peers)) != 2 or not set(peers) <= fleet.PEERS:
        raise ValueError("Choose two configured peers")
    packages = release["packages"]
    nonce = uuid.uuid4().hex
    d = "/tmp/fleet-" + nonce
    package = Path(packages["local"]).resolve(strict=True)
    if not package.is_relative_to(Path.home() / ".local/share/codex-fork"):
        raise ValueError("Unexpected candidate")
    fixture.BINARY = package / "bin/codex"
    with fixture.isolated(respond) as (home, _, _, _), ExitStack() as stack:
        fleet.SOCK = home / ".codex/app-server-control/app-server-control.sock"
        hub.DB = home / "test.sqlite"
        hub.REMOTE = "exec /usr/bin/python3 -I -B " + d + "/link.py"
        fleet.PROXY = f"export HOME={d}/home CODEX_HOME={d}/home/.codex; " + fleet.PROXY
        fleet.SETTINGS["roots"] = {"local": [str(home)]}
        for h in peers:
            args = [
                "python3",
                "-B",
                "fork/tests/isolated_routes.py",
                "--peer",
                nonce,
                packages[h],
                h,
                json.dumps(["mac", *peers]),
            ]
            cmd = "cd ~/.local/share/codex-fork/control && " + shlex.join(args)
            ssh = [*fleet.SSH, fleet.HOSTS[h]]
            p = subprocess.Popen(
                [*ssh, cmd], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
            )
            stack.callback(p.wait, 50)
            stack.callback(p.stdout.close)
            stack.callback(p.stdin.close)
            root = p.stdout.readline().strip()
            if not root.startswith("/"):
                raise RuntimeError("Probe unavailable")
            fleet.SETTINGS["roots"][h] = [root]
            threading.Thread(target=hub.main, args=(h,), daemon=True).start()
            subprocess.run(
                [
                    *ssh,
                    f"for i in $(seq 1 50); do test -S {d}/routing.sock && exit 0; sleep 0.4; done; exit 1",
                ],
                check=True,
                timeout=40,
            )
        routes.run(peers, peer_dir=d)


if __name__ == "__main__":
    if sys.argv[1] == "--peer":
        peer(*sys.argv[2:])
    else:
        main(sys.argv[1])
