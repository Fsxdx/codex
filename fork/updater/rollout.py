"""Stage packages and gate real daemon updates on probes and idle windows."""

import concurrent.futures
import json
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path.home() / ".local/share/codex-fleet"))
import activate
import fleet as transport

ROOT = Path.home() / ".local/share/codex-fork"
CONTROL = Path(__file__).resolve().parents[2]
REMOTE = ".local/share/codex-fork"
PY = "$HOME/.local/share/codex-fleet/.venv/bin/python"


def save(path, data):
    activate.write(path, (json.dumps(data, indent=2) + "\n").encode())


def ssh(host):
    if host not in transport.PEERS:
        raise ValueError("Unapproved peer")
    return [*transport.SSH, transport.HOSTS[host]]


def remote(host, cmd, **opts):
    return subprocess.check_output(
        [*ssh(host), "set -eu; umask 077; " + cmd],
        text=True,
        timeout=opts.pop("timeout", 300),
        **opts,
    ).strip()


def package_hash(host, path):
    sha = remote(host, "sha256sum " + shlex.quote(path + "/bin/codex")).split()[0]
    if not re.fullmatch("[a-f0-9]{64}", sha):
        raise ValueError("Invalid hash")
    return sha


def transfer(src, dst, package, out):
    with tempfile.TemporaryDirectory(dir=ROOT) as d:
        path = Path(d) / "linux.tar.gz"
        with path.open("wb") as stream:
            subprocess.run(
                [*ssh(src), "tar -C " + shlex.quote(package) + " -czf - ."],
                stdout=stream,
                check=True,
                timeout=900,
            )
        digest = activate.digest(path)
        # Reuse only a previously completed digest-and-size checked transfer.
        with path.open("rb") as stream:
            target = shlex.quote(out)
            cmd = f'''set -eu
umask 077
cd {REMOTE}
test "$(df -Pk . | awk 'END{{print $4}}')" -gt 3145728
tmp=$(mktemp -d ./incoming.XXXXXXXX)
trap 'rm -f "$tmp/pkg.tgz"; rmdir "$tmp" 2>/dev/null || true' EXIT
cat > "$tmp/pkg.tgz"
echo "{digest}  $tmp/pkg.tgz" | sha256sum -c -
mkdir "$tmp/verified"
tar -xzf "$tmp/pkg.tgz" --no-same-owner -C "$tmp/verified"
cd "$HOME"
test ! -e {target}
mv "$HOME/{REMOTE}/$tmp/verified" {target}
cd "$HOME/{REMOTE}"'''
            subprocess.run([*ssh(dst), cmd], stdin=stream, timeout=1000, check=True)


def validate(host, package, version, sha):
    if host == "local":
        manifest = json.loads((Path(package) / "codex-package.json").read_text())
        if (
            manifest["version"] != version
            or activate.digest(Path(package) / "bin/codex") != sha
        ):
            raise RuntimeError("Unexpected local package")
        subprocess.run(
            ["bash", CONTROL / "fork/updater/probe.sh", package],
            check=True,
            timeout=600,
        )
    else:
        if package_hash(host, package) != sha:
            raise RuntimeError("Unexpected peer package")
        cmd = f'cd {REMOTE}/control; bash fork/updater/probe.sh "$HOME"/{shlex.quote(package)}'
        subprocess.run([*ssh(host), cmd], check=True, timeout=660)
    print("Validated", host, version, flush=True)


def stage(path, version, mac, linux, builder, peer, sha):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not re.fullmatch(
        r"[a-f0-9]{64}", sha
    ):
        raise ValueError("Invalid release identity")
    if builder == peer or not {builder, peer} <= transport.PEERS:
        raise ValueError("Configure distinct builder and secondary hosts")
    packages = {
        builder: linux,
        peer: f"{REMOTE}/linux-{version}-{sha[:12]}",
        "local": str(Path(mac).resolve()),
    }
    if package_hash(builder, linux) != sha:
        raise RuntimeError("Builder digest mismatch")
    if (
        remote(
            peer,
            "if test -e " + shlex.quote(packages[peer]) + "; then echo present; fi",
        )
        != "present"
    ):
        transfer(builder, peer, linux, packages[peer])
    hashes = {
        builder: sha,
        peer: sha,
        "local": activate.digest(Path(mac) / "bin/codex"),
    }
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        tasks = [
            pool.submit(validate, h, p, version, hashes[h]) for h, p in packages.items()
        ]
        for t in tasks:
            t.result()
    save(
        path,
        {
            "version": version,
            "packages": packages,
            "hashes": hashes,
            "order": ["local", builder, peer],
            "done": [],
            "state": "ready",
        },
    )


def deploy(host, d):
    args = [
        "--package",
        d["packages"][host],
        "--sha",
        d["hashes"][host],
        "--version",
        d["version"],
    ]
    if host == "local":
        cmd = [sys.executable, "-B", CONTROL / "fork/updater/activate.py", *args]
    else:
        args[1] = '"$HOME"/' + shlex.quote(args[1])
        cmd = [
            *ssh(host),
            f"{PY} -B {REMOTE}/control/fork/updater/activate.py --package {args[1]} "
            + shlex.join(args[2:]),
        ]
    p = subprocess.run(cmd, text=True, capture_output=True, check=False, timeout=350)
    if p.returncode in (75, 255):
        return False
    if p.returncode or p.stdout.strip().splitlines()[-1] not in ("verified", "current"):
        raise RuntimeError(f"Switch failed on {host}: {p.stderr[-500:]}")
    return True


def advance(path):
    d = json.loads(path.read_text())
    if d["state"] not in ("ready", "busy"):
        return d["state"]
    pending = []
    for host in d["order"]:
        if host in d["done"]:
            continue
        try:
            if not deploy(host, d):
                pending.append(host)
                if host == d["order"][0]:
                    break
                continue
        except Exception as e:
            d.update(state="blocked", failed=host, error=str(e)[-550:])
            save(path, d)
            raise
        d["done"].append(host)
        save(path, d)
    if pending:
        d.update(state="busy", waiting_for=pending)
        save(path, d)
        return "busy"
    d.pop("waiting_for", None)
    d.update(state="verified")
    save(path, d)
    return d["state"]
