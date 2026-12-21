# Codex fork tools

[Design](DESIGN.md) · [Change log](CHANGELOG.md) · [Rust patches and builds](../docs/fork.md)

Use one release branch and a platform-specific package on each host. Open SSH projects in the signed Desktop to get native chat actions. Only explicit delegations should appear as attributed messages. Background checks never send chat messages.

## Install the helpers

Install as the user that runs Codex. Use a managed app-server, the default Codex home and Python with venv. Reading compressed histories requires Python 3.14 with the standard zstd module or Python 3.11+ with `/usr/bin/zstd` on Linux. Use a private config based on [config.example.json](config.example.json). Only list hosts already reachable through trusted SSH. Keep private host names, credentials and provider configuration outside Git.

```bash
config="$HOME/.config/codex-fork/hosts.json"
python3 -B fork/installer/install.py --config "$config"
py="$HOME/.local/share/codex-fork/runtime/bin/python"
"$py" -B fork/installer/peers.py --config "$config" --install
```

This installs the history CLI, instructions and independent per-user recovery service. The only third-party Python runtime dependency is in [requirements.txt](history/requirements.txt). For external checks, configure the local MCP client path and secure endpoint prefix in a private provider.json under the same settings directory. The controller does not export its SSH configuration to the peers. Each peer reads itself by default. You can give a peer its own direct read destinations using its local installer.

When migrating, back up configuration, settings, the journal and the preceding package. Match live terminals to the existing journal before changing any service. Pass `--previous-python /absolute/old/python` to the local installer to migrate a recovery service with an otherwise identical specification. Retire the old MCP registrations, relays and startup files after checking outstanding deliveries. Preserve undelivered receipts for inspection. Do not copy credentials, modify Desktop's state database or dispatch old requests again.

## Use the same Mac through SSH

The installer expects a non-root macOS user with a zsh login shell, a managed Codex package and a trusted standalone GNU mv executable. A Homebrew coreutils installation supplies gmv. The installer copies that executable to a private directory on the SSH path. Reinstall after an incompatible coreutils upgrade.

```bash
python3 -B fork/installer/loopback.py --gnu-mv "$(command -v gmv)"
python3 -B fork/installer/loopback.py --check
```

The installer pins a new key pair for this purpose, adds a single Host entry to ~/.ssh/config and starts a user launch agent at login. It does not enable macOS Remote Login. The check verifies the home, binary, forwarding policy and actual SSH session. Keep the keys private. A local process with access to the private client key can run commands as this user.

Add [codex-mac](codex://settings/connections/ssh/add?name=codex-mac) once, then choose Connect in Desktop's SSH settings. Adding the alias again can disable auto-connect. Open the existing project path on that connection. Each account may need to enable the connection separately. The ordinary local entry uses a different transport. Old conversations remain in the same profile. A conversation that is in use must finish on its current owner first.

To retire this local connection, release SSH chats, disconnect this specific host, unload local.codex-fork.loopback in the user's GUI domain and move its plist out of LaunchAgents. Remove only the exact block recorded in ~/.local/share/codex-fork/loopback/ssh_config from ~/.ssh/config. Preserve unrelated edits. Securely retire the local key pair when rollback is no longer needed.

## Read and delegate

```bash
history_cli="$HOME/.local/bin/codex-history"
"$history_cli" hosts
"$history_cli" hosts --desktop
"$history_cli" list --host east --search "Project"
"$history_cli" list --host east --attached-to "$parent_id"
"$history_cli" read "$side_id" --host east --attached-to "$parent_id" --limit 4
"$history_cli" read "$thread_id" --host east --limit 4
"$history_cli" terminal "$thread_id" --host east --limit 4
"$history_cli" reply "$thread_id" --host east --source "$sender_id" --turn "$turn_id"
```

The optional `desktopHostIds` object in each private hosts.json maps short names to the exact SSH host IDs shown by Desktop. Record only verified IDs, including the UUID for a managed destination. Recheck them when replacing a connection. A machine that only reads local history can have an empty `peers` array and empty `addresses` object while retaining these names for native messages. The list records labels only. Network connections and permissions remain independent.

Set `desktopSelf` to this machine's name in `desktopHostIds` on each host. For example, the sample controller uses `desk` and the east server would use `east`. Keep the name of each direct read destination consistent with its Desktop label. The `list`, `read` and `terminal` results include a `desktopLink` with the exact SSH destination. Share the entire link. A null value means there is no configured destination. In that case select the host and chat in Desktop. A link with just the thread ID can open the local copy of a shared profile and block SSH access to the conversation.

The default list shows top-level chats. A nonempty search also returns matching side chats. Use the returned `attachedToThreadId` with `--attached-to` for side chat reads, terminal output and reply checks. Use the side chat ID itself as the target of an explicit message.

The CLI never sends a turn or takes a writer lock. Use Desktop's native tools to send. Keep the exact host and receipt. When only a thread ID is returned, hash the exact prompt with `printf %s "$prompt" | "$history_cli" digest` and use `--digest` in place of `--turn`. Reply lookup returns 75 if pending and 2 when it cannot safely select a result. For a shared turn inspect the conversation. Instructions for bounded waits are in [codex-history](history/SKILL.md) and [operation-wait](operation-wait/SKILL.md).

If the login changes during a read, confirm the active account and repeat only the read. The recovery service cooperates with the existing `codex-accounts` lock when available. It never switches profiles or copies credentials. A pending notification can wait until the owning account returns.

Wait timeouts include system sleep. If a timeout elapsed while the computer slept, check the operation by its ID on wake. A review result (exit 124) reports that the wait ended. It does not imply the external operation failed.

In an interactive Codex call, long Nirvana, YQL, YT, CI and file checks automatically register for recovery. Start with `--once` and inspect the operation and existing observers. For pending work without an observer, request a background terminal and omit `--once`. Use `--foreground` in clients without automatic wake-up. For a completed check still awaiting journal acknowledgement, use `--after operation-wait/UUID` only with the receipt actually received and after verifying that the same resource still needs monitoring. See [the wait protocol](operation-wait/SKILL.md).

## Release and verification

Use the stable upstream tag and a clean release branch. Both platforms need an existing standalone resource package. Keep the previously accepted package available. The release builder expects its Rust toolchain, the configured dependency cache and sufficient free space. On macOS configure the user launch agent local.codex-fork.cli-path with ProgramArguments for `/bin/launchctl setenv CODEX_CLI_PATH` followed by the accepted absolute binary path.

```bash
bash fork/updater/mac-build.sh "$HOME/.local/share/codex-fork/mac-candidate"
"$py" -B -m unittest discover -s fork/tests
"$py" -B -m unittest discover -s fork/installer
bash fork/updater/probe.sh /absolute/path/to/package
"$py" -B fork/updater/activate.py --check
"$py" -B fork/updater/update.py --check
"$py" -B fork/updater/update.py --plan
```

Use the optional updater on one Mac only. The installer for a fresh controller is `"$py" -B fork/installer/enable_updates.py --builder east --secondary west`. Stage current helper scripts on each peer before updating. Inspect state.json, rollout.json and receipts under ~/.local/share/codex-fork/auto. Stop for unexpected conflicts or failed probes. A busy host waits. An unhealthy switch attempts a rollback. A running local Desktop must be relaunched to pick up a new local CLI.

Use one scheduler. Skip timer installation if an existing job invokes the controller. In `auto/state.json`, `verified_on` is the ISO calendar date of the last verified deployment and `interval_days` defaults to 14. A new installation without an acceptance date starts its window at the first normal check. The read-only `--plan` reports the latest stable tag, eligibility date or an outstanding rollout. Run the updater without options for an eligible cycle or a pending rollout. A busy host waits for a later invocation. Inspect `auto/needs-attention` and the failure log before retrying a blocked rollout.

For a verified critical security or Desktop compatibility fix, preview with `--plan --urgent "$tag"`, then run with `--urgent "$tag"` only if the stable release matches. This retains all build, test, idle and rollback gates. A release announcement alone does not qualify.

The isolated probe uses temporary homes and a test model. It includes an [upgrade check](tests/check_upgrade.py) with the currently installed package as the old writer. To reproduce a transition from a specific local CLI, run `"$py" -B fork/tests/check_upgrade.py "$previous/bin/codex" "$candidate/bin/codex"`. The candidate must leave the active writer alone and continue the original chat after release.

For live acceptance, open one disposable chat in Desktop per host, confirm the native server identity and tool list, then send one uniquely identifiable request. Check the recipient, exactly one reply, an empty queue, the same turn after reconnect, and a single background wake. Archive only the disposable chats after they finish.
