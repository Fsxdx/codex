# Working on the fork

Read [DESIGN.md](DESIGN.md), the latest entry in [CHANGELOG.md](CHANGELOG.md) and the [operator guide](README.md) before changing behavior. Confirm the current branch and working tree. Verify deployment claims against running processes and rollout receipts.

For changes to behavior, update the design and record the verification and open limitations in the change log. Keep private operational details outside Git. Use disposable chats for transport tests. Do not send routine progress between sessions. Only the requested session may run a delegation. Preserve its live terminal, user steering and approvals. Keep Fleet prose out of visible messages and the user queue. Notes must not trigger turns. Never use a visible fallback.
