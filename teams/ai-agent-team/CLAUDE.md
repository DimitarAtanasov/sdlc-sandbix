# Agent team

One lead and three specialists turn a goal into a sourced, reviewed document.

- Work passes between agents as files. A chat summary does not count as a handoff.
- Every fact has a source that someone opened. Anything else is `NOT VERIFIED`.
- `tasks/queue.json` is changed only through `scripts/team.py`.
- Nothing leaves this folder without the user's approval.

| Folder | Holds | Written by |
|---|---|---|
| `workspace/` | goal, voice guide, brief, your source files | you and the lead |
| `research/` | claims with sources | researcher |
| `drafts/` | drafts with citations | writer |
| `reviews/` | scores and verdicts | reviewer |
| `handoffs/` | one handoff per task | the task's owner |
| `outbox/` | approved drafts, byte for byte as reviewed | `team.py release` |
| `logs/` | events and fetched pages | code |

`.claude/hooks/gate.py` enforces these rules. When it refuses something, read the reason and change the approach.
