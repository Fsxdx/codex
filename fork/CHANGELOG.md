# Fork change log

[Design](DESIGN.md) · [Operations](README.md)

## 2026-12-16 · Optional controller chat tools, isolated branch

Verified attached chats, deletion of disposable chats and selected text previews over MCP against the bundled macOS 0.178.0-alpha.5 CLI and the fork at 0.178.0. On the fork, a separate stdio owner kept its parent chat and could open a newly released side chat. No live Desktop UI or Linux rollout was tested for this change. Native sharing and the built-in MCP trust decision remain with Desktop.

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
