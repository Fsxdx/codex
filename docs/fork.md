# macOS and Linux app-server fork

This patch series starts at `rust-v0.178.0`. It keeps the upstream RPC schema and version number. Use the Git SHA and executable checksum to identify a local build.

## Background commands

In an interactive root session, the model can call `exec_command` with an optional boolean.

```json
{"cmd":"sleep 10 && printf 'job finished\\n'","run_in_background":true}
```

The normal sandbox, approval and process limits apply. The call yields early. If it returns a session ID, the model may finish its turn. After the process exits, Codex delivers its ID, exit code and up to 4096 trailing bytes as tool output in the same thread. That can trigger another model request and incur usage. The script can decide when to exit. There is no model polling loop.

An inline result has no second delivery. The default stays off. Terminating the terminal or collecting it before the watcher delivers can suppress the notification. Interrupting the session suppresses wake while interrupted. Automatic turns remain subject to normal admission rules. A watch exists in memory and will not survive daemon shutdown or an explicit thread unload. One-shot invocations and child agents are unsupported.

## Recovery for operation waits

The optional fork/operation-wait module works with the existing binary. It needs Python 3.11+, websockets 16 in the dedicated codex-fork/runtime environment, the default Codex home, and a running managed app-server. The adapters for external services also need the configured local MCP client. Follow the [installation guide](../fork/README.md) as the desktop or daemon user to install the skill and the per-user launchd or systemd timer. Review the site-specific adapters before deployment.

Use wait.py --once first. For pending operations start wait.py --durable with run_in_background. The command needs write access to ~/.local/state/codex-operation-wait. A per-watch file lock prevents races between the original process and recovery. The recovery timer rechecks typed operation IDs until the original deadline, then submits retained tool output to the original thread through the local socket. Delivery waits for a free writer, an empty submission queue and a thread visible to the current account. A completed inline command already has a paired response and does not trigger a recovery turn. An ambiguous dispatch without a durable receipt is marked unknown for inspection instead of being repeated. A generic check is never replayed automatically. Its interruption triggers a request to verify the resource again. Ordinary shell commands have no recovery guarantee.

Run test_restart.py with the absolute package binary as its first argument. Repeat with `compressed`, `native`, `native live` and `native inline`. The tests use an isolated Codex home and a loopback model fixture. The remaining tests run via python3 -B -m unittest discover -s fork/operation-wait.

## Opening large threads

For a given thread, a full `thread/read` can serve metadata-only reads while loading history, including on cold start. Metadata can pass other queued full reads. Full reads still run one at a time. A queued mutation or resume blocks later metadata until its turn.

During the history read of an already running paginated thread, metadata-only reads can pass identical pending full resumes. A different resume or a mutation remains a barrier. Admitted metadata reads finish before the listener continues. Disconnect cancels the scoped history read. Cold resume and the listener's subscription phase remain serialized.

Full local reads page items across turns, preserving item order. Repeated turn IDs fall back to per-turn retrieval. The response still contains the entire requested history. Prefer `excludeTurns: true` and `initialTurnsPage` in clients that can page. Debug traces cover queuing, history assembly, cursor reads, listener completion and response delivery. A slow-response warning does not abort subscription.

## Build and verify

Use x86-64 GNU/Linux, Python 3.11+, Git, curl, binutils, the pinned Rust toolchain, and the upstream Linux build dependencies including pkg-config, OpenSSL, ALSA and libcap headers. Use an existing standalone package for the runtime resources and rollback probe. A default resource package is looked up under the current user's managed daemon. Use a clean checkout and keep other Cargo processes out of it during the build.

```bash
export CODEX_RESOURCE_PACKAGE=/absolute/path/to/stock-package
bash scripts/build-fork.sh "$HOME/codex-candidate"
```

The build verifies the pinned V8 release, temporarily aligns local path versions in Cargo.lock, and produces a stripped development build. It checks daemon startup and rollback in an isolated profile, then exercises the real app-server with a loopback model fixture. The tests use no provider credentials. Desktop and a live model still require a separate acceptance test.

## Port to a stable release

Run from the branch containing only the fork commits above the given base tag. Supply a new absolute destination. Replace `latest` with a stable tag to pin it.

```bash
bash scripts/port-fork.sh rust-v0.178.0 latest "$HOME/codex-next"
```

This clones the tag, applies the series with git am and builds the candidate in the new checkout. Conflicts stop the run for inspection. Pass `--prepare-only` as a fourth argument to stop after applying patches. For a scheduled run use `--if-new` and supply a parent directory. It skips the current base and successful builds of the same tag and fork revision. Inspect an incomplete directory before retrying. Update the base argument after adopting a release. No script pushes or deploys a new release.

## Manual switch and rollback

Save an independent copy of the complete original package before switching. Both commands below can restart the managed daemon and interrupt work. Run only the intended command during a maintenance window.

```bash
"$HOME/codex-candidate/bin/codex" app-server daemon update --from-cli --yes
```

To roll back to the saved package, run the same operation from its entrypoint.

```bash
"$CODEX_RESOURCE_PACKAGE/bin/codex" app-server daemon update --from-cli --yes
```

Both operations pin the selected package. Use `codex app-server daemon update` to return to the production update channel.
