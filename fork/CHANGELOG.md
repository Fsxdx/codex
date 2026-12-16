# Fork change log

[Design](DESIGN.md) · [Operations](README.md)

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
