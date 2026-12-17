#!/bin/bash
set -eu
cd "$(dirname "$0")/../.."
pkg=${1:?absolute path to candidate}
py="$HOME/.local/share/codex-fork/runtime/bin/python"
if [[ "$(uname -s)" == Linux ]] && [[ $(df -Pk /var/tmp | awk 'END{print $4}') -lt 3145728 ]]; then
    [[ $(df -Pk /dev/shm | awk 'END{print $4}') -gt 6291456 ]]
    [[ "$(findmnt -no OPTIONS /dev/shm)" != *noexec* ]]
    export CODEX_PROBE_TMP=/dev/shm
fi
"$py" -B -m unittest discover -s fork/history -q
"$py" -B -m unittest discover -s fork/operation-wait -q
"$py" -B fork/operation-wait/test_restart.py "$pkg/bin/codex" native inline
"$py" -B fork/operation-wait/test_restart.py "$pkg/bin/codex"
"$py" -B fork/operation-wait/test_restart.py "$pkg/bin/codex" compressed
"$py" -B fork/operation-wait/test_restart.py "$pkg/bin/codex" side
"$py" -B fork/operation-wait/test_restart.py "$pkg/bin/codex" native live
"$py" -B fork/operation-wait/test_restart.py "$pkg/bin/codex" native
"$py" -B scripts/check_background_wake.py "$pkg/bin/codex"
"$py" -B fork/tests/check_open.py "$PWD" "$pkg/bin/codex"
"$py" -B fork/tests/check_upgrade.py "$HOME/.codex/packages/app-server-daemon/current/bin/codex" "$pkg/bin/codex"
case "$(uname -s)" in
  Darwin) probe=fork/tests/check_mac_daemon.py ;;
  Linux) probe=scripts/check_daemon_package.py ;;
  *) exit 2 ;;
esac
"$py" -B "$probe" "$pkg" --rollback "$HOME/.codex/packages/app-server-daemon/current"
