"""Smoke test a packaged Codex daemon in a disposable Linux profile."""

import argparse
import filecmp
import json
import os
from pathlib import Path
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path, help="directory with codex-package.json")
    parser.add_argument("--client", type=Path, help="additional CLI to probe the server")
    parser.add_argument("--rollback", type=Path, help="restore this package in the test home")
    args = parser.parse_args()
    package = args.package.resolve(strict=True)
    manifest = json.loads((package / "codex-package.json").read_text())
    executable = package / "bin/codex"
    with tempfile.TemporaryDirectory(prefix="codex-probe-", dir=os.getenv("CODEX_PROBE_TMP", "/var/tmp")) as temp:
        home = Path(temp).resolve() / ".codex"
        home.mkdir()
        env = dict(HOME=temp, CODEX_HOME=str(home), PATH=os.defpath)

        def daemon(binary, *command):
            return subprocess.check_output(
                [binary, "app-server", "daemon", *command],
                env=env, cwd=temp, text=True, timeout=60,
            )

        print(daemon(executable, "update", "--from-cli", "--yes"))
        try:
            started = json.loads(daemon(executable, "start"))
            pid_exe = Path("/proc") / str(started["pid"]) / "exe"
            for client in [executable] + ([args.client.resolve()] if args.client else []):
                info = json.loads(daemon(client, "version"))
                print(json.dumps(info))
                if (info["status"] != "running"
                        or info["appServerVersion"] != manifest["version"]
                        or Path(info["socketPath"]) != home / "app-server-control/app-server-control.sock"
                        or not pid_exe.samefile(info["managedCodexPath"])
                        or not Path(info["managedCodexPath"]).resolve().is_relative_to(home)):
                    raise RuntimeError("Unexpected daemon identity or version")
            if args.rollback:
                stock = args.rollback.resolve(strict=True) / "bin/codex"
                print(daemon(stock, "update", "--from-cli", "--yes"))
                print(daemon(stock, "stop"))
                restored = json.loads(daemon(stock, "start"))
                current = Path(restored["managedCodexPath"])
                running = Path("/proc") / str(restored["pid"]) / "exe"
                if not running.samefile(current) or not filecmp.cmp(current, stock, shallow=False):
                    raise RuntimeError("Rollback failed to restore the requested executable")
                print("Verified rollback to", stock)
        finally:
            print(daemon(executable, "stop"))


if __name__ == "__main__":
    main()
