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
    A --> T[Ephemeral fork]
    T -->|Final answer| R
    T -->|Best effort| N
    W[Wait recovery] -->|Completed operation| A
```

The [hub](fleet/hub.py) derives the peer identity from its SSH channel. The [relay](fleet/link.py) checks the connecting UID. The controller checks destination aliases and accepts named operations. The routing protocol grants no general RPC, shell or approval capability. Peer messages are untrusted data. Keep configuration, credentials, receipts, chat content and machine inventories outside Git. Peer traffic requires the controller to be online.

## Which event starts work?

| Intent | Transport | What the recipient sees | How the caller finishes |
| --- | --- | --- | --- |
| Share a changed artifact or result | Default `mode="note"` | Model context on subsequent input, no new user turn | Receipt `noted`, no reply |
| Delegate a concrete action | Explicit `mode="task"` | Passive result when the source accepts context | `wait_for_reply` by message ID |
| Create a new chat | `create_thread` | Initial visible task | Follow the returned IDs |
| Resume an operation | Native command completion or [recovery](operation-wait/recovery.py) | Tool result in the originating thread | Check the underlying result |

**Do not send progress pings.** A completed delegated task already has a reply. A note is useful when new information affects the next decision and no immediate action is required.

### Why notes are quiet

A note uses `thread/inject_items` with an `agent_message` and explicit `retention: "default"`. Omitting retention lets the root classify plaintext mail as a wake event in [CodexThread](../codex-rs/core/src/codex_thread.rs). The distinction is covered by the [restart probe](tests/passive_note.py). Notes remain in model history and are subject to context compaction. They are unsuitable for secrets or as a durable work queue.

An old peer omitting the mode gets a note at an updated hub. New peers use a separate note operation so an old hub rejects it. A Mac client with an old in-process hub needs a fresh MCP process. A conflicting writer can prevent delivery. A rejected or ambiguous note never falls back to the visible queue.

### Delegation without a visible turn

The hub validates the parent ID, resumes it when available and requests an ephemeral `thread/fork` with inherited settings. A worker checks the fork identity, starts only that fork and reads the final response for the matching thread and turn. Commentary stays out of the reply. The worker unsubscribes and sends one passive summary to the parent. There is no `thread/queue/add` fallback. A separate `create_thread` explicitly creates a visible chat.

- The fork sees a snapshot. Later changes, pending actions and open terminal handles do not move to it. File changes can still affect the same workspace. Avoid overlapping edits.
- If another application owns the parent, the worker requests a read-only snapshot. The receipt reports `snapshot_only` and `context_updated` independently. Failed context delivery never reruns a task.
- An interactive request in the worker stops its turn and returns `needs_input`. The caller must surface the decision. Fleet never grants a permission. A request targeting a different thread or turn cannot interrupt this one.
- The controller accepts four concurrent tasks per process. Excess requests are rejected before execution. A lost worker can leave an unknown result. Check effects before retrying.
- The local receipt database stores the final answer for retrieval by the originating machine. Results expire after seven days and are pruned on subsequent submissions. A cached Mac client attempting the previous visible queue path is rejected before transmission. Reload that client to use silent tasks.

### Delivery and recovery

- The hub reserves a unique message ID before submission. Only the originating machine can query that receipt. Replaying the same ID returns the receipt. A new tool invocation creates a new ID.
- Use `wait_for_reply(message_id)` for a task. The returned turn ID belongs to an ephemeral worker. Legacy receipts retain client message ID matching. Concurrent tasks cannot claim the last answer in a chat. A missing acknowledgement requires inspection before resubmission.
- A note has no turn ID. A lost acknowledgement can leave `note_unknown`. Do not automatically create another message.
- Durable waits store a local operation identity and deadline. Recovery checks the saved result and thread ownership before resuming delivery. It never reruns an arbitrary user command. A new task and a recovered result use separate paths.

## Upgrade boundaries

1. Port changes from the previous verified source to a stable upstream Rust tag. Review unresolved conflicts. Keep machine configuration out of the patch.
2. Build both platforms. Run [isolated probes](updater/probe.sh) including silent delivery, wake, recovery and rollback. A version string alone cannot identify a fork binary.
3. [Activate](updater/activate.py) an idle daemon first. Verify executable digest and RPC health. Defer busy hosts and restore the previous package if health checks fail.
4. Record the running daemon, Desktop process and installed Python tools separately. Desktop picks up the configured CLI on the next full launch. Publishing Git refs is separate from activating binaries.

The Fleet tools expose app-server features through MCP. Desktop-only UI, live PTY state, voice and signing identity remain outside this interface. See the [operator guide](README.md) for installation, limitations and rollback.

## Evidence required for changes

| Risk | Check |
| --- | --- |
| A status looks like user input or starts a model turn | One initial model request, no new visible turn, exactly one note in the next request after restart |
| A delayed response is misattributed | Unchanged history, empty queues and exact task replies on [all six routes](tests/routes.py) |
| A lost acknowledgement produces duplicate work | Repeat the same ID and confirm no second submission |
| A release interrupts work | Verify busy deferral, isolated rollback and running executable identity |

Update this page when a contract changes. Append a dated entry to the change log with the check performed and the remaining limitation. Keep deployment details in the operator's private journal.
