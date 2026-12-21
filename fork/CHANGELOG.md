# Fork change log

[Design](DESIGN.md) · [Operations](README.md)

## 2026-12-21 · Recover typed waits by default and gate stable updates

Long typed Codex checks register automatically. A consumed deadline can be renewed once by its owner with the exact receipt. A pending or uncertain delivery prevents a second registration. Foreground and one-shot status checks remain available. Arbitrary shell commands are never replayed.

Stable release checks now support a 14-day interval, a read-only preview, a tag-specific critical exception and continuation of busy rollouts. Acceptance verifies the executable serving the control connection. The release probes now distinguish a paired result from a real background session when a loaded host takes longer than the initial yield to start a shell.

The 68 unit tests passed on macOS and two Linux hosts. Isolated checks with the installed 0.178.0 packages covered native wake, restart, duplicate suppression, account switching, side chats, writer ownership, queue contents and rollback. A source-only trial on 0.179.0 preserved both adjacent thread methods. The next release still requires its own builds and runtime probes.

## 2026-12-18 · Honor the original review time across sleep

A live macOS wait kept running past the deadline in its recovery journal after a laptop slept. The process now shares that absolute deadline with recovery and retains its monotonic limit if the wall clock moves backwards. The tests simulate suspend between checks, suspend before the first CI poll, and a backward clock adjustment. The durable case checks one final receipt under the original watch ID. Processes already running keep their previous implementation until they finish.

On each of the three machines the installed command reached a two-second deadline once in a temporary profile. The 59 unit tests and the isolated restart checks passed, including a compressed history, a side chat, account switching and a lost acknowledgement.

## 2026-12-18 · Preserve SSH routing when opening chat links

A bare link opened a disposable chat in the local Desktop process after reconnect. The intended SSH server then refused to resume the same ID while the local process held it. History results now include a host-specific link when the destination is known. The tests cover discovered and managed SSH connections, the selected side chat, malformed IDs and missing mappings. Opening a link cannot release an existing writer.

On macOS, Desktop opened an unowned copy through the generated SSH link. The managed server owned the writer, had the six native tools connected and retained the original turn with an empty queue. The earlier local writer was left untouched. The reader, installer, updater and wait test suites passed on the Mac and both Linux hosts.

## 2026-12-18 · Recheck the account before recovery and reads

Changing the login during a read or a recovery could invalidate the first visibility check. Both clients now recognize account change notifications and distinguish the initial routing notification. The reader rechecks visibility before returning content. Recovery checks the owner immediately before resume and dispatch, and shares the profile switch lock when available. It keeps an uncertain dispatch for verification without sending again.

The regression tests simulate a changed login during a queue check, resume, or read. A separate process holds the switch lock across recovery in an isolated profile. No real account is changed. Other clients that silently replace the login outside this lock remain subject to the gap between the last check and the server accepting a turn.

## 2026-12-18 · Find side chats and recover their waits

The default thread list omitted attached chats even when given their exact IDs. A named search now requests side chats as well. Use `--attached-to` with the returned parent ID when listing children, reading a side chat, inspecting its terminal or checking a reply. All queries keep the current account filter.

Recovery now verifies both IDs before waking a side chat. The isolated test restarts the server twice and simulates a lost acknowledgement. The child receives one result without a user message and the original parent turn stays unchanged. The fixture and compressed history checks passed on macOS and Linux. A side chat from another login must still wait for that login.

## 2026-12-17 · Resolve Desktop destinations by name

`codex-history hosts --desktop` lists the configured destination IDs for native requests. Use the ID from the actual Desktop connection, especially when two managed connections point to similar hosts. Recheck the mapping after replacing a connection. The command makes no network requests and leaves the direct SSH read permissions in `codex-history hosts` unchanged.

## 2026-12-17 · Verify existing chats before upgrading

The release probe opens a named conversation in a temporary profile with the previous CLI. The candidate must read that conversation and respect the existing writer. Once the original process leaves, the candidate resumes the same ID and appends exactly one turn. After reconnecting, both original turn IDs must remain in order, the queue must be empty and the test model must have received exactly two requests.

The fixture passed with the previous macOS package and both Linux versions in use. It never uses live credentials or conversations.

## 2026-12-17 · Use native Desktop actions on macOS and Linux

The managed servers use the same Rust sources and the upstream app-server protocol. Desktop supplies `codex_app` over SSH, including on a Mac connected to itself. This replaces the Fleet MCP, its relay, private message methods and hidden task delivery. Unload the previous relay and move any pending deployment of the old build out of the updater before using the new installation. Preserve old receipts for reconciliation.

- Kept background command completion and the large-thread read patches. The application bundle and signing policy are unchanged. The Mac SSH installer uses a private loopback listener and the existing user profile.
- Added a read-only history command with current-account filtering, unique thread IDs, terminal output and reply lookup. A returned turn ID identifies the recipient turn. Verify a single typed delegation and its final answer before accepting a result. A busy turn may also contain input from the user.
- Decoupled operation recovery from message delivery. Check the original session metadata for normal, reverted and compressed histories. Recognize an inline completion and a retained background result without replaying either. Keep a pending result for its original account.
- Check for new work before automatic rollback. A live terminal, active turn, queued submission or uncertain daemon state blocks the switch back.
- Tested real native delegation in a three-host ring with relays stopped. On each host a finite command produced one matching return without a user message. The isolated suite covers daemon restarts, duplicate suppression, lost acknowledgements and rollback. Check the actual binary and native tools separately after a live switch.
- Desktop can request approval and shows explicit messages. A direct local UI session can lack the built-in tools. Opening an SSH project on the Mac preserves the profile and does not transfer a live writer. Cross-host reads need independent SSH access. The reader does not send an answer on behalf of another session.

The entries below describe older builds. Their Fleet commands, sockets and configuration no longer apply.

## 2026-12-16 · Read YT operation results in both provider formats

The YT provider can return an operation as a JSON string containing serialized JSON. A completed operation previously produced a check error. The initial check and recovery now accept either format and validate the operation ID and state. A malformed response or a different ID still fails the check.

- Reproduced the error on macOS and two Linux hosts. Verified the same completed operation after the fix on each host.
- Cross-checked a completed YQL operation, a running Nirvana block and a completed block against the provider. Verified a file becoming ready on each host.
- The wait skill now describes retaining existing watchers during a version change.

## 2026-12-16 · Keep the original Mac chat accessible after recovery

A completed wait during an app restart could load the chat into the background daemon. Desktop then reported another writer. With Desktop recovery enabled the result now waits for the Desktop process when the daemon has no live session. It resumes the same thread there. Existing terminal ownership is preserved.

- Verified a completed wait with Desktop closed, a single wake on launch and immediate same-ID resume over stdio. The daemon never acquired the thread.
- Ran the release probe, including rollback, and all six SSH routes on isolated profiles. The new Desktop socket requires a full relaunch.
- Reproduced a model repeating a previous turn’s answer even though the next task arrived correctly. Marked the new task boundary explicitly. Four live SSH requests to the Mac returned the exact new answer in the same thread, with no visible message or queued input. Model output still needs verification.
- The GUI can still report another writer for an independently running CLI or daemon session. No lock is stolen.

## 2026-12-16 · Continue the selected session

Tasks now use `thread/fleet` on the selected owner. The previous temporary worker could read a snapshot but could not use an open terminal. Passive notes continue to wait for the next turn.

- Verified a live terminal round trip, receipt replay, the next user message and history after restart on macOS and two Linux machines. Reproduced a visible standalone tool result and switched to agent context.
- Verified all six SSH routes on isolated servers with a loopback model. Each task ran on its addressed thread and left the ordinary message queue empty.
- On macOS, tested the stdio owner alongside a daemon. Caught a private reply reaching the sender after an interactive form. Repeated the scenario after the fix. Both manual steering and form answers stayed local.
- Verified the generated experimental export and all 377 protocol tests. The updater regenerates the archive during a port. The stable API excludes this extension.
- A running Desktop needs a fresh launch. Older servers cannot continue these tasks. A restarted process cannot restore arbitrary terminal handles. Tool activity and approval prompts remain visible. Inspect effects before retrying an interrupted task.

## 2026-12-16 · Silent delegation

The previous queue left both a task and an answer in the recipient's chat. Delegations now use temporary forks. The sender retrieves the exact reply by receipt and the recipient gets a passive summary when available.

- Verified all six directed routes with real model responses. The visible histories stayed unchanged and the queues remained empty. Archived all three disposable chats.
- Checked both supported builds on macOS and two Linux hosts using disposable profiles. Covered receipt replay, inherited context, absence from ordinary thread lists and the read-only snapshot path. Also checked busy recipients on macOS.
- Reproduced and fixed unrelated approval requests interrupting a worker and excess requests waiting past receipt freshness. A cached controller using the former queue protocol must reload before delegating.
- A temporary fork cannot interact with an existing terminal. When another application owns the chat, the sender can receive a result without updating the parent. See [the design](DESIGN.md) for receipt semantics.

## 2026-12-16 · Quiet Fleet delivery

Routine build updates were posted as user turns. An unsolicited update could start a second conversation even when the recipient had the result already.

- Changed the default for existing chats to a passive note. Only explicit tasks enter the visible queue. Removed the long permission preamble.
- Added a restart probe to the release gate. A repeated message ID must produce one model context item, no extra model invocation and no visible turn.
- Verified quiet notes and distinct task replies over all six directed routes between three hosts. Checked the current and candidate CLIs on macOS and Linux, including daemon restart. Also exercised an in-flight model request on macOS.
- Existing clients may retain their old tool schema. A fresh MCP process is required to send explicit tasks with the new interface. Messages already queued are unchanged.

## 2026-12-16 · Stable 0.178.0 port

- Ported command wake and thread read changes. Added the controller and peer MCP servers, recovery service, installers and staged update pipeline to the repository.
- Checked temporary daemon activation and rollback on both platforms. Desktop still needs a full launch to adopt a changed CLI.
- The controller implements a subset of Desktop operations. Live terminal interaction and Desktop-only controls remain outside Fleet.
