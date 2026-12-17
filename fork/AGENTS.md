# Working on the fork

Read [DESIGN.md](DESIGN.md), the latest entry in [CHANGELOG.md](CHANGELOG.md) and the [operator guide](README.md) before changing behavior. Confirm the current branch and working tree. Verify deployment claims against running processes and rollout receipts.

For changes to behavior, update the design and record the verification and open limitations in the change log. Keep private operational details outside Git. Test transport only in disposable chats. Use Desktop's own codex_app for explicit delegations. Preserve native attribution, approvals, the live terminal, user steering and the original thread ID. Never mirror a delegation through a second transport. Background waits must stay out of the user queue and must not send periodic messages.

Keep history access read-only and scoped to the current account. Use the existing managed daemon. Never resume a thread for observation. Keep release activation blocked during any live turn, queued input or running terminal. Keep the existing installation and a rollback package available until health checks pass.
