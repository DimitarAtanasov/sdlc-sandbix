#!/usr/bin/env python3
"""The enforced part of the team rules. Claude Code runs this; agents cannot skip it.

PreToolUse    who may write what, which commands run, what needs your approval
PostToolUse   record every page the researcher really fetched
SubagentStop  check the handoff before a specialist is allowed to finish
"""
import json
import os
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import team  # noqa: E402

HARMLESS = {"Read", "Glob", "Grep", "WebSearch", "WebFetch", "AskUserQuestion", "ToolSearch",
            "TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"}
FREE_COMMANDS = {"add", "start", "status", "show", "report"}
APPROVAL_COMMANDS = {"release", "unblock"}
NO_PROMPT_MODES = {"bypassPermissions", "dontAsk"}


def decide(decision, reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason}}))
    sys.exit(0)


def ask(event, reason):
    # A mode that never prompts cannot give approval, so it gets a refusal.
    if event.get("permission_mode") in NO_PROMPT_MODES:
        decide("deny", f"{reason} This needs a human approval, and the current mode never prompts.")
    decide("ask", reason)


def may_write(role, path):
    try:
        rel = Path(path if os.path.isabs(path) else team.ROOT / path).resolve().relative_to(team.ROOT).as_posix()
    except ValueError:
        return False, "that path is outside the project"
    if role == "lead":
        ok = rel.startswith("workspace/") and rel.endswith(".md")
        return ok, "the lead writes only workspace/*.md"
    task = team.running(team.load(), role)
    if not task:
        return False, f"{role} has no running task"
    allowed = (team.output_path(task), team.handoff_path(task))
    return rel in allowed, f"{role} on {task['id']} writes only {' and '.join(allowed)}"


def check_command(event, command):
    help_text = "the only shell command here is: python3 scripts/team.py <command>"
    if any(ch in command for ch in "\n\r`$"):
        decide("deny", f"No newlines, backticks or $ in commands; {help_text}")
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        words = list(lexer)
    except ValueError as exc:
        decide("deny", f"Cannot parse the command ({exc}); {help_text}")
    if any(w and set(w) <= set("();<>|&") for w in words):
        decide("deny", f"No pipes, redirects or chained commands; {help_text}")
    if len(words) < 3 or words[0] not in ("python3", "python") or words[1] != "scripts/team.py":
        decide("deny", help_text)
    if Path(event.get("cwd") or team.ROOT).resolve() != team.ROOT:
        decide("deny", "Run team.py from the project root")
    if words[2] in APPROVAL_COMMANDS:
        ask(event, f"Approve: team.py {' '.join(words[2:])}")
    if words[2] in FREE_COMMANDS:
        decide("allow", "team queue command")
    decide("deny", help_text)


def pre_tool(event):
    role = event.get("agent_type") or "lead"
    tool, data = event.get("tool_name", ""), event.get("tool_input") or {}
    if role != "lead" and role not in team.SPECIALISTS:
        decide("deny", f"{role} is not part of this team")
    if tool in ("Write", "Edit"):
        ok, why = may_write(role, data.get("file_path", ""))
        decide("allow" if ok else "deny", why)
    if tool == "Bash":
        if role != "lead":
            decide("deny", "Specialists have no shell")
        check_command(event, data.get("command", ""))
    if tool in ("Agent", "Task"):
        target = data.get("subagent_type")
        if role != "lead" or target not in team.SPECIALISTS:
            decide("deny", "Only the lead delegates, and only to researcher, writer or reviewer")
        if not team.running(team.load(), target):
            decide("deny", f"Run 'python3 scripts/team.py start <id>' for a {target} task first")
        decide("allow", "task is started")
    if tool == "Read" and role == "reviewer" and "handoffs" in Path(data.get("file_path", "")).parts:
        decide("deny", "Review the draft and its sources, not the writer's account of them")
    if tool in HARMLESS:
        return  # normal permission rules apply
    if role != "lead":
        decide("deny", f"{role} may not use {tool}")
    ask(event, f"{tool} may reach outside this folder.")


def main():
    if os.environ.get("TEAM_MAINTENANCE") == "1":
        return  # you set this in your own shell to edit the kit itself
    event = json.load(sys.stdin)
    kind = event.get("hook_event_name")
    if kind == "PreToolUse":
        pre_tool(event)
    elif kind == "PostToolUse":
        role = event.get("agent_type")
        task = team.running(team.load(), role) if role in team.SPECIALISTS else None
        if task:
            team.log("fetched.jsonl", "fetch", task=task["id"], url=event["tool_input"]["url"])
    elif kind == "SubagentStop" and event.get("agent_type") in team.SPECIALISTS:
        problems = team.finish(event["agent_type"])
        if problems:
            print(json.dumps({"decision": "block", "reason": "Handoff rejected. Fix these, then finish:\n- "
                              + "\n- ".join(problems)}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # fail closed: exit 2 blocks the action
        print(f"Team gate error, action blocked: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)
