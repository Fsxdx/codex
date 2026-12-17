"""Install and verify a single, key-only SSH connection to this Mac for Desktop."""

import argparse
import os
import plistlib
import pwd
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ALIAS = "codex-mac"
LABEL = "local.codex-fork.loopback"
HOME = Path.home()
REL = Path(".local/share/codex-fork/loopback")
BASE = HOME / REL
SSH = HOME / ".ssh/config"
AGENT = HOME / "Library/LaunchAgents" / (LABEL + ".plist")
SERVER = BASE / "sshd_config"


def configs(home, user, port):
    if (
        not re.fullmatch(r"[a-zA-Z0-9._-]+", user)
        or not home.is_absolute()
        or not re.fullmatch(r"/[a-zA-Z0-9._/-]+", str(home))
        or not 1024 <= port <= 65535
    ):
        raise ValueError("Invalid local SSH configuration")
    base = home / REL
    path = f"{base}/gnu/bin:{home}/.codex/packages/app-server-daemon/current/bin:{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    server = f"""Port {port}
AddressFamily inet
ListenAddress 127.0.0.1
HostKey {base}/server
PidFile {base}/sshd.pid
AuthorizedKeysFile {base}/authorized
AllowUsers {user}@127.0.0.1
AuthenticationMethods publickey
PubkeyAuthentication yes
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PermitTTY no
PermitTunnel no
AllowTcpForwarding remote
PermitListen none
PermitOpen none
AllowStreamLocalForwarding remote
AllowAgentForwarding no
X11Forwarding no
GatewayPorts no
StreamLocalBindMask 0177
StreamLocalBindUnlink no
PermitUserRC no
PermitUserEnvironment no
MaxAuthTries 2
MaxStartups 6
LoginGraceTime 12
UseDNS no
LogLevel ERROR
SetEnv HOME={home} CODEX_HOME={home}/.codex ZDOTDIR={base}/shell LANG=en_US.UTF-8 PATH={path}
"""
    client = f"""Host {ALIAS}
    HostName 127.0.0.1
    Port {port}
    User {user}
    IdentityFile {base}/client
    IdentityAgent none
    IdentitiesOnly yes
    BatchMode yes
    RequestTTY no
    ClearAllForwardings no
    ForwardAgent no
    ForwardX11 no
    ProxyCommand none
    ControlMaster no
    ControlPath none
    StrictHostKeyChecking yes
    UserKnownHostsFile {base}/known_hosts
    UpdateHostKeys no
    ConnectTimeout 6

"""
    return server, client


def add(data, client):
    if data.startswith(client.encode()):
        return data
    lines = [x.split(b"#", 1)[0].strip().lower().split() for x in data.splitlines()]
    directives = [x for x in lines if x]
    if (directives and directives[0][0] != b"host") or any(
        ALIAS.encode() in x[1:] for x in directives
    ):
        raise ValueError("Conflicting SSH configuration. Existing file preserved.")
    return client.encode() + data


def put(path, data, mode=0o600, expected=None):
    if path.resolve() != path or path.is_symlink():
        raise ValueError("Unsafe path")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as t:
        t.write(data)
        os.fchmod(t.fileno(), mode)
        t.flush()
        os.fsync(t.fileno())
    try:
        if path.exists():
            if path.read_bytes() == data:
                return
            if expected is None or path.read_bytes() != expected:
                raise ValueError("Unexpected existing file " + str(path))
        elif expected:
            raise ValueError("Configuration disappeared")
        os.replace(t.name, path)
    finally:
        Path(t.name).unlink(missing_ok=True)


def run(*a, check=True):
    return subprocess.run(
        a,
        capture_output=True,
        check=check,
        timeout=18,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def validate(port, config=None):
    extra = ["-F", config] if config else []
    fields = run("/usr/bin/ssh", "-G", *extra, ALIAS).stdout.splitlines()
    for entry in (
        "hostname 127.0.0.1",
        f"port {port}",
        "identitiesonly yes",
        "identityagent none",
        "forwardagent no",
        "stricthostkeychecking true",
        f"userknownhostsfile {BASE}/known_hosts",
    ):
        if entry not in fields:
            raise ValueError("Bad client setting " + entry)
    if [
        x
        for x in fields
        if x.startswith(("identityfile ", "proxycommand ", "proxyjump "))
    ] != [f"identityfile {BASE}/client"]:
        raise ValueError("Unexpected proxy or identity")
    expanded = run("/usr/sbin/sshd", "-T", "-f", SERVER).stdout.splitlines()
    if [x for x in expanded if x.startswith("listenaddress ")] != [
        f"listenaddress 127.0.0.1:{port}"
    ]:
        raise ValueError("Listener is not restricted to loopback")
    for entry in [
        "permitopen none",
        "permitlisten none",
        "allowstreamlocalforwarding remote",
        "allowagentforwarding no",
        "gatewayports no",
        "passwordauthentication no",
        "authenticationmethods publickey",
        "permittty no",
    ]:
        if entry not in expanded:
            raise ValueError("Bad server setting " + entry)


def verify(config=None):
    extra = ["-F", config] if config else []
    cmd = ["/usr/bin/ssh", "-T", *extra, "-oExitOnForwardFailure=yes"]
    task = r"""/bin/zsh -lc 'set -e; test "$CODEX_HOME" = "$HOME/.codex"; test "$(command -v codex)" = "$HOME/.codex/packages/app-server-daemon/current/bin/codex"; mv --version | head -1; codex --version; pwd'"""
    with tempfile.TemporaryDirectory(dir="/private/tmp") as tmp:
        reply = run(
            *cmd, "-R", tmp + "/test.sock:127.0.0.1:1", ALIAS, task
        ).stdout.splitlines()
        if len(reply) != 3 or "GNU coreutils" not in reply[0] or reply[-1] != str(HOME):
            raise ValueError("Unexpected SSH command environment")
    denied = run(*cmd, "-R", "127.0.0.1:0:127.0.0.1:1", ALIAS, "true", check=False)
    if denied.returncode == 0 or "forward" not in denied.stderr.lower():
        raise ValueError("TCP denial not confirmed")
    print("loopback only, Unix forwarding OK, TCP forwarding denied,", reply[1])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gnu-mv", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    account = pwd.getpwuid(os.getuid())
    if (
        sys.platform != "darwin"
        or not os.getuid()
        or str(HOME) != account.pw_dir
        or account.pw_shell != "/bin/zsh"
    ):
        raise ValueError("Run as the macOS user with a zsh login shell")
    for path in (BASE, SSH, AGENT):
        if path.resolve() != path:
            raise ValueError("Refusing symlink")
    domain = f"gui/{os.getuid()}"
    if args.check:
        run("/bin/launchctl", "print", domain + "/" + LABEL)
        validate(int((BASE / "port").read_text()))
        verify()
        return
    if not args.gnu_mv or "GNU coreutils" not in run(args.gnu_mv, "--version").stdout:
        parser.error("Provide a trusted GNU mv executable")
    BASE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if BASE.stat().st_uid != os.getuid() or BASE.stat().st_mode & 0o077:
        raise ValueError("Private directory required")
    if not (BASE / "port").exists():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            put(BASE / "port", str(sock.getsockname()[1]).encode())
    port = int((BASE / "port").read_text())
    server, client = configs(HOME, account.pw_name, port)
    original = SSH.read_bytes() if SSH.exists() else b""
    updated = add(original, client)
    if original != updated:
        put(BASE / "ssh-config.before", original)
    for name in ("server", "client"):
        key = BASE / name
        if key.is_symlink() or key.with_suffix(".pub").is_symlink():
            raise ValueError("Key symlink")
        if not key.exists():
            run(
                "/usr/bin/ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                LABEL,
                "-f",
                key,
            )
    put(
        BASE / "authorized",
        b'restrict,port-forwarding,from="127.0.0.1" '
        + (BASE / "client.pub").read_bytes(),
    )
    put(
        BASE / "known_hosts",
        f"[127.0.0.1]:{port} ".encode() + (BASE / "server.pub").read_bytes(),
    )
    put(BASE / "gnu/bin/mv", args.gnu_mv.read_bytes(), 0o700)
    path = server.split(" PATH=")[1].strip()
    put(BASE / "shell/.zshenv", f"export PATH={path}\n".encode())
    put(BASE / "shell/.zprofile", f"export PATH={path}\n".encode())
    put(SERVER, server.encode())
    put(BASE / "ssh_config", client.encode())
    run("/usr/sbin/sshd", "-t", "-f", SERVER)
    validate(port, BASE / "ssh_config")
    job = {
        "Label": LABEL,
        "ProgramArguments": ["/usr/sbin/sshd", "-D", "-e", "-f", str(SERVER)],
        "KeepAlive": True,
        "RunAtLoad": True,
        "ThrottleInterval": 15,
        "StandardErrorPath": str(BASE / "errors.log"),
        "WorkingDirectory": str(HOME),
    }
    put(AGENT, plistlib.dumps(job))
    start = (
        run("/bin/launchctl", "print", domain + "/" + LABEL, check=False).returncode
        != 0
    )
    if start:
        run("/bin/launchctl", "bootstrap", domain, AGENT)
    try:
        if start:
            time.sleep(0.6)
        verify(BASE / "ssh_config")
        put(SSH, updated, expected=original)
        validate(port)
        verify()
    except Exception:
        if original != updated and SSH.exists() and SSH.read_bytes() == updated:
            put(SSH, original, expected=updated)
        if start:
            run("/bin/launchctl", "bootout", domain + "/" + LABEL, check=False)
        raise
    print(ALIAS, "ready")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        print("Failed:", e.cmd[0], e.stderr[-460:], file=sys.stderr)
        raise SystemExit(1) from None
