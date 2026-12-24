# AI agent team for Claude Code

A lead, a researcher, a writer and an independent reviewer. The rules that matter are enforced by code, not by prompts.

## Start

You need Claude Code and Python 3.9 or later, available as `python3`.

1. Open a terminal in this folder (`teams/ai-agent-team`, not the repo root) and run `python3 -m unittest discover tests`.
2. Run `claude` and accept the workspace trust prompt. Project hooks do not run until you do.
3. Run `/hooks` once and check that `gate.py` is listed.
4. Give the lead a goal:

> Every Friday I need a one-page brief on [topic] for [audience]. It is finished when [two or three checks]. Use only [sources]. Show me the plan first.

Put your own source files and an optional `voice.md` in `workspace/`.

## What is enforced

| Rule | How |
|---|---|
| Each agent writes only its own task's files | `PreToolUse` hook |
| Specialists have no shell; the lead can run only `team.py` | `PreToolUse` hook |
| A specialist cannot finish on a bad handoff | `SubagentStop` hook |
| Quotes from project files really appear there | handoff check |
| Cited URLs were really fetched during that task | fetch log and handoff check |
| Drafts cite only verified claims | handoff check |
| Two failures block a task | `team.py` |
| Only the exact bytes that passed review can be released | SHA-256 check |
| Release, unblock and any connected app need your approval | permission prompt |

## What is not enforced

- **Whether a web page supports a claim.** Code proves the page was fetched. The reviewer reopens it and judges the rest.
- **Uncited facts in a draft.** The reviewer looks for them; a script cannot.
- **Sending.** `release` copies a file to `outbox/`. You send it.
- **Security isolation.** This is a guardrail inside Claude Code, not a sandbox.

## Check that it earns its cost

Do the same task once with the team and once in a normal Claude session. Compare errors found, your editing time and the cost. If the single session is as good, use that. `python3 scripts/team.py report` shows how often work passes first time.

## Change it

The gate stops agents from editing the kit. To edit it with Claude, start with `TEAM_MAINTENANCE=1 claude --agent claude`. That turns the gate off for that session only.

The lead and reviewer use Opus; the researcher and writer use Sonnet. Change `model:` in `.claude/agents/`.
