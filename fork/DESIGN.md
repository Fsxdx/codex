# Codex fork design

[Install and operate](README.md) · [Change log](CHANGELOG.md)

The fork keeps a long operation attached to its original chat. Agents can coordinate across approved machines without turning routine status into user messages. Upgrades must preserve both properties.

## Paths through the system

```mermaid
flowchart LR
    Mac[Mac agent] --> M[Controller MCP]
    Peer[Linux agent] --> P[Peer MCP]
    P -->|Local socket| L[Relay]
    L <-->|SSH opened by controller| H[Controller hub]
    M --> H
    H -->|Receipt| R[(Local SQLite)]
    H -->|Local socket or SSH proxy| A[Target app-server]
    A --> N[Passive context]
    A --> T[Original idle thread]
    T -->|Final answer| R
    W[Wait recovery] -->|Completed operation| A
```

The [hub](fleet/hub.py) derives the peer identity from its SSH channel. The [relay](fleet/link.py) checks the connecting UID. The controller checks destination aliases and accepts named operations. The routing protocol grants no general RPC, shell or approval capability. Peer messages are untrusted data. Keep configuration, credentials, receipts, chat content and machine inventories outside Git. Peer traffic requires the controller to be online.

## Which event starts work?

| Intent | Transport | What the recipient sees | How the caller finishes |
| --- | --- | --- | --- |
| Share a changed artifact or result | Default `mode="note"` | Model context on subsequent input, no new user turn | Receipt `noted`, no reply |
| Delegate a concrete action | Explicit `mode="task"` | Work continues on the original thread | `wait_for_reply` by message ID |
| Create a new chat | `create_thread` | Initial visible task | Follow the returned IDs |
| Resume an operation | Native command completion or [recovery](operation-wait/recovery.py) | Tool result in the originating thread | Check the underlying result |

**Do not send progress pings.** A completed delegated task already has a reply. A note is useful when new information affects the next decision and no immediate action is required.

### Why notes are quiet

A note uses `thread/inject_items` with an `agent_message` and explicit `retention: "default"`. Omitting retention lets the root classify plaintext mail as a wake event in [CodexThread](../codex-rs/core/src/codex_thread.rs). The distinction is covered by the [restart probe](tests/passive_note.py). Notes remain in model history and are subject to context compaction. They are unsuitable for secrets or as a durable work queue.

An old peer omitting the mode gets a note at an updated hub. New peers use a separate note operation so an old hub rejects it. A Mac client with an old in-process hub needs a fresh MCP process. A conflicting writer can prevent delivery. A rejected or ambiguous note never falls back to the visible queue.

### Continuing the original session

The [hub](fleet/hub.py) checks the selected thread ID, writer and pending user queue. It resumes an unloaded thread on its daemon only when available. On macOS, the installer creates an opt-in marker under the private Codex home. A newly launched Desktop stdio server can then expose a local Fleet socket for metadata, queue checks, passive notes and tasks. A different writer retains ownership. Fleet waits for up to 30 minutes for admission. This deadline does not limit the work once admitted.

The [thread/fleet handler](../codex-rs/app-server/src/request_processors/turn_processor.rs) validates access and reserves an idle turn atomically. It delivers agent context directly to the chosen thread. A terminal still owned by that live session remains usable. A process restart cannot restore an arbitrary PTY. Unsupported servers must be upgraded. There is no fallback to another session or a visible message.

- The [event path](../codex-rs/core/src/session/mod.rs) keeps the model context. Task text and the agent's prose stay off the visible transcript. Turn boundaries, tool activity, decisions and errors remain observable. A task may leave an empty technical turn. This is a presentation choice, not a secrecy guarantee.
- If the user steers the turn or the model opens an interactive form, ordinary messages resume and the sender receives `interrupted` without the personal reply. A decision pending in the recipient remains there. Fleet grants no new permissions.
- Only a matching message ID and turn ID can retrieve a reply. The server keeps the latest 16 replies per loaded thread. The controller stores retrieved results for seven days. A lost acknowledgement or a restart before collection can leave an unknown outcome. Inspect effects before retrying.
- The controller runs up to four tasks per process. A busy session stays on the controller's waiting list. A stale sender attempting to create a snapshot or queue a visible task is rejected before delivery. Refresh its MCP process.

### Delivery and recovery

- The hub reserves a unique message ID before submission. Only the originating machine can query that receipt. Replaying the same ID returns the receipt. A new tool invocation creates a new ID.
- Use `wait_for_reply(message_id)` for a task. The returned turn ID belongs to the requested thread. Legacy receipts retain client message ID matching. Concurrent tasks cannot claim the last answer in a chat. A missing acknowledgement requires inspection before resubmission.
- A note has no turn ID. A lost acknowledgement can leave `note_unknown`. Do not automatically create another message.
- Durable waits store a local operation identity and deadline. Recovery checks the saved result and thread ownership before resuming delivery. It never reruns an arbitrary user command. A new task and a recovered result use separate paths.

### Desktop ownership after a restart

For an opted-in Mac, the background daemon and the Desktop stdio server share the same history and writer locks. An unloaded thread on one server may be open on the other. The recovery service first confirms the receipt, account and path. When the daemon does not own the thread, it leaves a completed wait pending until Desktop is available. The private versioned socket only accepts a same-ID resume without overrides and a bounded operation-wait tool result in addition to the existing Fleet methods. The owner checks for queued input before delivery.

On an opted-in Mac, a task for an unloaded chat waits up to the admission deadline for Desktop. If the owner remains unavailable the task is rejected. A note for such a chat fails immediately. A thread already running on the daemon stays there. Never unlink writer locks or terminate open terminals to force a handover. During transition from the older Desktop build, stored results wait for a full Desktop relaunch. Ordinary native waits still wake their owning process directly.

## Desktop compatibility

OpenAI ships the application, windows, menus and native sharing. The fork supplies the CLI selected by Desktop. The optional [controller tools](fleet/thread_tools.py) use app-server RPCs without changing Desktop, its trust checks or the private socket. A signed app can reject an independently built CLI for the built-in MCP. Fleet exposes only a subset of those actions.

A side chat is a saved attached fork. The controller checks the parent writer, verifies the returned relationship and releases the new chat for Desktop. An existing Desktop writer retains control. A deletion preview is local to one MCP process and expires after five minutes. Recheck account, identity, metadata, children, waits and ownership before consuming the deletion request. These checks and the upstream deletion are separate RPCs. A concurrent change is still possible. Archived chats cannot be queried for queued input.

Check the bundled and candidate CLIs separately after each Desktop release. A passing daemon probe cannot establish that the GUI, signature policy or every Desktop integration still works. If incompatible, keep the affected integration off. To restore the bundled CLI, drain active Mac operations, disable the launch override and any service restoring it, quit fully and relaunch. Check the actual executable and built-in MCP. Recheck wake and delivery separately before relying on them.

## Upgrade boundaries

1. Port changes from the previous verified source to a stable upstream Rust tag. Review unresolved conflicts. Keep machine configuration out of the patch.
2. Build both platforms. Run [isolated probes](updater/probe.sh) including silent delivery, wake, recovery and rollback. A version string alone cannot identify a fork binary.
3. [Activate](updater/activate.py) an idle daemon first. Verify executable digest and RPC health. Defer busy hosts and restore the previous package if health checks fail.
4. Record the running daemon, Desktop process and installed Python tools separately. Desktop picks up the configured CLI on the next full launch. Publishing Git refs is separate from activating binaries.

The Fleet tools expose app-server features through MCP. Desktop-only UI, direct access to another session’s PTY, voice and signing identity remain outside this interface. See the [operator guide](README.md) for installation, limitations and rollback.

## Evidence required for changes

| Risk | Check |
| --- | --- |
| A status looks like user input or starts a model turn | One initial model request, no new visible turn, exactly one note in the next request after restart |
| A delayed response is misattributed | Unchanged history, empty queues and exact task replies on [all six routes](tests/routes.py) |
| A lost acknowledgement produces duplicate work | Repeat the same ID and confirm no second submission |
| A release interrupts work | Verify busy deferral, isolated rollback and running executable identity |

Update this page when a contract changes. Append a dated entry to the change log with the check performed and the remaining limitation. Keep deployment details in the operator's private journal.
