# Codex fork tools

[Design and event flow](DESIGN.md) · [Change log](CHANGELOG.md)

For an existing conversation, `send_message_to_thread` defaults to a passive note. A `noted` receipt means context was accepted. No reply is expected. For a delegation, specify `mode="task"` and call `wait_for_reply` with the message ID. The selected session continues its own work after it becomes idle. Its live terminals remain available. Fleet hides task and reply text. Tools, approvals, errors and technical turns can still be visible. A queued receipt means delivery is pending. An interrupted or uncertain task may have made changes. Inspect them before retrying. If the receipt says `needs_input`, surface the decision to the user. Never send routine status or an extra acknowledgement.

Use Python 3.11 or newer. Keep all hostnames, workspace paths, service addresses, credentials, device names, databases and receipts outside the repository. The CLI reports the upstream version. Use the commit and executable SHA-256 to distinguish packages.

## Fleet and operation-wait

Copy `config.example.json` outside this checkout, set private permissions, and edit the controller's SSH aliases, peer allowlist and workspace roots. Use preconfigured SSH keys with verified host keys. Each user needs a running Codex daemon, an existing Codex config, Python with venv and the permissions to use its own account. A peer can request visible chat text on another allowed destination via the controller. Only enroll machines trusted to do that. Keep the controller online for peer traffic.

The optional provider file has two fields. `client` is the path to the local MCP client supporting `tool mcp cli`, and `endpoint` is its WSS prefix up to the provider name. Pass `--provider /private/path/provider.json` to each installer when using these adapters. File waits and native commands work without this file.

```bash
python3 -B fork/installer/install.py --config "$HOME/.config/codex-fork/hosts.json"
py="$HOME/.local/share/codex-fleet/.venv/bin/python"
"$py" -B fork/installer/peers.py --config "$HOME/.config/codex-fork/hosts.json" --install
```

The installer keeps existing chat settings, updates the owner-only helper files and registers the recovery timer. Fresh MCP processes load the new tools. Existing clients can cache an older tool list. The hub accepts a fixed list of operations and checks the caller's receipt ownership. Only send is configured for automatic approval on a new installation. The controller exposes more management tools than its peers.

The handoff tool starts a continuation from a user-authorized summary. Use the receipt with `wait_for_turn`. Local forks preserve history. The terminal reader shows recorded commands and background metadata. Attachment methods persist server metadata and leave Git untouched. Desktop-specific presentation, UI preferences, live PTY access and voice controls are outside this interface.

If Desktop reports another app owns a chat, check for a live terminal or active turn on the other server. Wait for that owner to finish. Never remove lock files. On an opted-in Mac, interrupted waits for unloaded chats remain queued until a Desktop supporting the recovery socket starts. A full quit and relaunch picks up an updated CLI. Check the actual running process separately from the daemon.

## Release procedure

Use a clean release branch derived from the exact stable Rust tag. Both platforms need an existing standalone resource package. The Mac builder uses the Rust and CMake environments under `~/.local/share/codex-fork` and the matching verified V8 cache or the upstream Bazel toolchain. The Linux builder expects a user systemd instance supporting mount isolation, build environment `~/.local/share/codex-build/env`, Rust cache in `~/.cache/codex-release`, and `~/.local/share/codex-fork/resources`. Keep the Mac CLI path launch agent configured and SSH hosts known before enabling deployment.

```bash
bash fork/updater/mac-build.sh "$HOME/.local/share/codex-fork/mac-candidate"
CODEX_FORK_RELEASE=1 bash scripts/build-fork.sh "$HOME/.local/share/codex-fork/linux-candidate"
"$py" -B fork/updater/update.py --check
"$py" -B fork/installer/enable_updates.py --builder east --secondary west
```

Run the build command for each platform on its own host. Install the timer on macOS only. Stage peer scripts using the peers installer before the first update. Use one release scheduler per fleet. The timer checks stable upstream tags daily after 05:00 Istanbul and retries pending idle checks every five minutes. It uses a separate checkout, three-way patch application and a workspace-scoped agent for Rust source conflicts. Unresolved or out-of-scope conflicts require review. The next local release becomes the source of the following port after verification. GitHub publication is separate.

Both builds must pass before activation. A temporary daemon verifies rollback and delivery. The coordinator switches one idle daemon, checks identity and RPC health twice, and then switches each remaining idle daemon. Active turns, pending queues and background commands defer activation. An unhealthy switch restores the previous package. A failed gate stops deployment. The controller sets CODEX_CLI_PATH for subsequent Desktop launches and never force-quits Desktop. Use a normal full quit and start to adopt the selected CLI.

Inspect `~/.local/share/codex-fork/auto/` on the controller for state.json, rollout.json, receipt files and failure.log. A blocked rollout requires inspection of the failed machine's switch.json. Verify the running digest before retrying an ambiguous switch. Pause the job with `launchctl bootout gui/$(id -u)/local.codex-fork.updater`. To manually revert an idle daemon, run its saved backup's bin/codex with `app-server daemon update --from-cli --yes`. Restore the prior CLI path on the Mac as well.

## Tests

```bash
"$py" -B -m unittest discover -s fork/tests
bash fork/updater/probe.sh /absolute/path/to/package
"$py" -B fork/tests/isolated_routes.py /path/to/validated/rollout.json
"$py" -B fork/tests/routes.py --live east west
```

The probe uses temporary homes and a loopback model. The isolated routes test requires the staged control scripts on both peers. It uses SSH, the candidate daemons and temporary private relays alongside existing sessions. The explicit live test uses real model turns on three read-only chats and archives the test chats after verifying exact replies, absence of Fleet prose and empty queues.

## Check an official CLI alongside a fork worker

Run [mixed_cli.py](tests/mixed_cli.py) with the Fleet Python environment on macOS. The first path is the bundled CLI. The second must be the fork CLI with wake and Fleet support. Both use a temporary home and a local model fixture.

```bash
"$HOME/.local/share/codex-fleet/.venv/bin/python" -B fork/tests/mixed_cli.py \
  /Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex \
  "$HOME/.codex/packages/app-server-daemon/current/bin/codex"
```

The test checks the actual command schema on each side, an independent wake, and a public MCP request from a stock chat to a separate worker chat. Revisit the assumptions if the stock CLI adds either feature. This test cannot check Desktop plugin access. That requires a signed-in Desktop session and a successful read-only call to the actual built-in tool.
