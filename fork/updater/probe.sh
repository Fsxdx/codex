#!/bin/bash
set -eu
cd "$(dirname "$0")/../.."
pkg=${1:?absolute path to candidate}
py="$HOME/.local/share/codex-fleet/.venv/bin/python"
"$py" -B -m unittest discover -s fork/fleet -q
"$py" -B -m unittest discover -s fork/operation-wait -q
"$py" -B fork/tests/control.py "$pkg/bin/codex"
"$py" -B fork/operation-wait/test_restart.py "$pkg/bin/codex"
"$py" -B fork/operation-wait/test_restart.py "$pkg/bin/codex" native live
"$py" -B fork/operation-wait/test_restart.py "$pkg/bin/codex" native
"$py" -B scripts/check_background_wake.py "$pkg/bin/codex"
"$py" -B fork/tests/check_open.py "$PWD" "$pkg/bin/codex"
case "$(uname -s)" in
  Darwin) probe=fork/tests/check_mac_daemon.py ;;
  Linux) probe=scripts/check_daemon_package.py ;;
  *) exit 2 ;;
esac
"$py" -B "$probe" "$pkg" --rollback "$HOME/.codex/packages/app-server-daemon/current"
