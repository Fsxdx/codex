# One engine, native Desktop connections

[Operations](README.md) · [Change log](CHANGELOG.md) · [Rust patches](../docs/fork.md)

The same Rust source builds the managed server on macOS and Linux. Desktop owns identity, the UI, SSH, the list of delegable hosts and all approval prompts. The fork adds background command completion and keeps large history reads from blocking metadata. It uses the upstream app-server protocol.

```mermaid
flowchart TD
    UI[Signed Desktop] -->|SSH to 127.0.0.1| M[Mac managed server]
    UI -->|SSH| L[Linux managed server]
    M <-->|Desktop Unix channel| A[Native codex_app]
    L <-->|Desktop Unix channel| A
    R[History CLI on Mac] -->|Local control socket| M
    R -->|Approved SSH alias and app-server proxy| L
    W[External job checker] --> J[Private per-user journal]
    J -->|On recovery only| S[Owning managed server]
```

## Interactive sessions

Open the project through its SSH connection, including on the Mac. The local Desktop transport remains separate. It may reject a third-party binary for the built-in app tools. The signed Desktop creates the authenticated SSH channel itself. It supplies the native tool set when it opens a conversation. A headless diagnostic thread may show an empty or disabled entry until then.

The Mac listener runs under the login user, bound only to IPv4 loopback. A dedicated client key, a pinned host key and a private authorization file isolate the connection. Passwords, agent forwarding, PTYs, X11, tunnels, other users and TCP listening requests are denied. Desktop needs a reverse Unix socket and, in the tested version, GNU mv with the -T option. Its path is confined to this SSH environment. The system SSH service, app bundle, global shell startup files and signing policy stay unchanged.

The connection uses the user's normal home, default Codex directory, account store, project files and history. One live writer can own a thread. Existing chats keep their IDs. Release the old writer before changing the way a chat is opened. Do not copy a live SQLite database, replace a writer lock, transfer a PTY or resume an unrelated chat to read it. Different logins can see different subsets of history. Desktop stores auto-connect preferences per account.

## One explicit message

Keep Desktop host IDs in the private configuration, separate from the direct SSH read permissions. A label helps resolve a destination. The connected Desktop decides whether that destination is available.

The history reader takes a single snapshot of the aliases and Desktop IDs. For local reads, `desktopSelf` names the corresponding SSH connection. For remote reads, the read alias is the label. The link encodes the exact host ID and the selected chat's own ID. Without a configured mapping it returns no link. Generating a link never opens a conversation. Opening one in Desktop selects a destination but cannot take ownership from another writer.

Default discovery excludes attached chats, even with an explicit ID. Named searches include them. To read a side chat, filter by the parent relationship and verify the child ID and current account. Recovery uses the same relationship from the original chat metadata and checks it after resume. Only the child can receive its own pending result.

The sender selects an exact host and thread and calls the built-in send tool once. Desktop can ask for approval. The recipient sees the normal sender attribution. Accepting a request and producing a reply are separate events. Preserve the receipt. An unknown outcome needs inspection before another send.

[reader.py](history/reader.py) only issues read methods, aside from connection setup. It has no listener, no routing database and no ability to send a turn. It filters history for the current account and pages through full turn items. The reply path matches a typed native delegation, its sender and the returned turn ID, or a hash of the exact request in a bounded window. It rejects mixed user input, multiple delegations or multiple final answers in the same turn. Inspect the history in these cases. No assumption is made that the last answer belongs to the sender.

A host can read its own managed server. Additional reads require explicitly configured, independently authenticated SSH access. The controller's keys and SSH destinations are not propagated to peers. A peer can address a different connected host through Desktop even when it cannot read that host through direct SSH. Request a single native reply addressed back to the sender when needed. There is no automatic forwarding service.

## Completion and restart

The runtime retains a finite background command in the original conversation. It returns the exit code and a bounded tail of output once. Immediate completion produces a paired tool result. A delayed result can resume the model without adding a user message. Normal commands retain their existing behavior.

[operation-wait](operation-wait/SKILL.md) records typed external operation IDs, deadlines and one lock per watch. The local recovery job uses the private journal independently of the history CLI. It can recover a status check and never resubmits the external job. A revived checker receives the original deadline. A lost arbitrary command cannot safely be replayed.

An interactive Codex tool call supplies both a thread ID and a tool call ID. With those IDs a long, typed status check automatically registers for recovery. A one-shot check only reads the provider. The caller still chooses whether to request a background terminal. For a foreground-only client, disable registration explicitly. Arbitrary checks require explicit registration and only retain a fingerprint.

The original chat can receive a result before the next journal scan. After verifying the resource it can present the receipt with `--after` to acknowledge that result and start another bounded wait in one transaction. The receipt must name the latest completed check for the same thread and normalized resource. A concurrent or stale receipt cannot replace an observer. Uncertain delivery blocks registration until the owner reconciles it.

The checker and the journal share one wall-clock deadline. The live checker also enforces a monotonic time budget. A machine can suspend its monotonic clock while asleep, and a manual wall-clock rollback can extend a wall-only wait. The earlier limit ends the wait. Between provider requests the checker rechecks its clocks in slices of up to 30 seconds. This does not add provider calls or chat events. An already running check can still finish with a real result. The user must verify the operation at review time.

Before delivery, recovery checks the thread ID against the rollout filename and its session metadata. A reverted history may have a second UUID. Codex may report a logical JSONL path while the file on disk has an additional zstd suffix. The checker reads either representation without materializing the history. It recognizes the output of the original wait command, a background completion with matching exit code or a retained recovery result. A log line copied into the chat cannot confirm delivery.

If the receipt is absent, recovery checks visibility to the current account, writer ownership, queue and thread state. It defers a busy or unavailable owner. An uncertain dispatch stays pending verification and eventually requires inspection. A simultaneous user turn can accept the tool result during the race between the last check and submission. No retry loop is allowed.

## Account changes

The reader checks visibility before loading a conversation and again before returning its contents. Both clients stop on `account/updated` except when the reason is `workspaceRoutingReady`, which signals routing setup for the same owner. A notification after dispatch leaves an uncertain receipt for reconciliation.

When `codex-accounts` has created its private `account-profiles/.lock`, recovery shares that lock around each resume and dispatch. The switcher needs the exclusive lock. History scans and acknowledgement waits leave the lock free. Recovery checks the account and parent relationship again before sending. Logins changed by unrelated clients do not participate in this lock, so the protocol alone cannot guarantee an atomic account check and dispatch.

## Release boundaries

The controller checks for a published stable Rust release, resolves its exact tag object and compares it with the accepted base. A newer release becomes eligible 14 calendar days after the previous deployment was verified across the hosts. An operator can name the current stable release to expedite a confirmed critical fix. The exception changes only the date gate. A partially completed rollout takes priority over a newer release and reuses the staged packages. The interval restarts only after the rollout completes.

The controller uses a clean checkout and a patch relative to the accepted tag. It first tries a contextual application to preserve independent adjacent additions. Unresolved changes fall back to a three-way merge and the existing restricted conflict review. A failed stage blocks further unattended attempts. The published upstream mirror is independent of the rollout.

Verify the Git tree, version and executable SHA-256 separately. A release must pass the isolated probes on every platform and keep the prior package for rollback. The coordinator checks loaded threads, pending input and background terminals twice before switching. An idle chat can still own a process. A server restart destroys terminal handles. Keep busy machines on the previous build until they drain. Recheck actual Desktop tool availability after reconnecting, separately from the package health checks.

Before reverting a failed release, check again for work admitted after startup. A new task or uncertain connection stops the rollout with `rollback_blocked`. Inspect the current daemon and saved package before proceeding. A failed startup without a control socket or daemon PID can roll back immediately.

Acceptance compares the executable serving the actual control socket with the managed file in addition to checking the version, SHA-256 and read RPCs. The peer PID comes from the kernel on both supported platforms. A stale PID file cannot certify a switch.
