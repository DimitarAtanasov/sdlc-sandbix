"""Runs the real hook and queue scripts in a temporary copy of the project."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]


class TeamTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        for part in ("scripts", ".claude"):
            shutil.copytree(KIT / part, self.dir / part)
        self.env = {k: v for k, v in os.environ.items() if k != "TEAM_MAINTENANCE"}
        self.env["CLAUDE_PROJECT_DIR"] = str(self.dir)
        self.put("workspace/data.md", "Revenue rose\n12% in March.")

    def put(self, rel, content):
        path = self.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), "utf-8")

    def team(self, *args, ok=True):
        r = subprocess.run([sys.executable, "scripts/team.py", *args], cwd=self.dir, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def raw_hook(self, stdin):
        return subprocess.run([sys.executable, ".claude/hooks/gate.py"], input=stdin, cwd=self.dir,
                              env=self.env, capture_output=True, text=True)

    def hook(self, **event):
        r = self.raw_hook(json.dumps({"cwd": str(self.dir), "permission_mode": "default", **event}))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout else {}

    def pre(self, role, tool, mode="default", **data):
        out = self.hook(hook_event_name="PreToolUse", agent_type=role, tool_name=tool, tool_input=data,
                        permission_mode=mode)
        return out.get("hookSpecificOutput", {}).get("permissionDecision")

    def stop(self, role):
        return self.hook(hook_event_name="SubagentStop", agent_type=role).get("reason")

    def task(self, tid):
        return json.loads(self.team("show", tid))

    def handoff(self, tid, role, **change):
        out = {"researcher": f"research/{tid}.json", "writer": f"drafts/{tid}.md", "reviewer": f"reviews/{tid}.json"}
        self.put(f"handoffs/{tid}.json", {"task_id": tid, "from": role, "status": "ready", "output": out[role],
                                          "evidence": "opened it", "done_check": "pass", "open_questions": [], **change})

    def claim(self, **change):
        self.put("research/T-001.json", {"claims": [{
            "id": "T-001.C1", "claim": "Revenue rose 12%", "status": "VERIFIED", "source": "workspace/data.md",
            "quote": "revenue rose 12%", **change}]})

    def plan(self):
        self.team("add", "--owner", "researcher", "--goal", "find", "--done", "one claim")
        self.team("add", "--owner", "writer", "--goal", "write", "--done", "short", "--depends", "T-001")
        self.team("add", "--owner", "reviewer", "--goal", "review", "--done", "scored", "--depends", "T-002")

    def research(self):
        self.team("start", "T-001")
        self.claim()
        self.handoff("T-001", "researcher")
        self.assertIsNone(self.stop("researcher"))

    def draft(self, body="Up 12% [T-001.C1]."):
        self.team("start", "T-002")
        self.put("drafts/T-002.md", body)
        self.handoff("T-002", "writer")
        return self.stop("writer")

    def review(self, good=True, verdict=None):
        self.team("start", "T-003")
        self.put("reviews/T-003.json", {"verdict": verdict or ("pass" if good else "fail"),
                 "criteria": [{"criterion": "short", "pass": good, "reason": "because"}],
                 "claims_checked": [{"id": "T-001.C1", "supported": True}]})
        self.handoff("T-003", "reviewer")
        return self.stop("reviewer")

    # full run

    def test_happy_path_releases_the_reviewed_bytes(self):
        self.plan(); self.research()
        self.assertIsNone(self.draft())
        self.team("release", "T-002", ok=False)
        self.assertIsNone(self.review())
        self.team("release", "T-002")
        self.assertEqual((self.dir / "outbox/T-002.md").read_text(), "Up 12% [T-001.C1].")
        self.assertIn("(100%)", self.team("report"))

    def test_edit_after_review_cannot_be_released(self):
        self.plan(); self.research(); self.draft(); self.review()
        self.put("drafts/T-002.md", "Up 99% [T-001.C1].")
        self.assertIn("changed after its review", self.team("release", "T-002", ok=False))

    def test_rejected_draft_goes_back_then_blocks(self):
        self.plan(); self.research(); self.draft(); self.review(good=False)
        self.assertEqual(self.task("T-002")["status"], "queued")
        self.assertIn("short: because", self.team("start", "T-002"))
        self.handoff("T-002", "writer"); self.stop("writer")
        self.review(good=False)
        self.assertEqual(self.task("T-002")["status"], "blocked")
        self.team("unblock", "T-002", "--note", "shorter")
        self.assertEqual(self.task("T-002")["status"], "queued")

    # evidence

    def test_invented_quote_is_bounced_then_blocked(self):
        self.plan(); self.team("start", "T-001")
        self.claim(quote="revenue doubled"); self.handoff("T-001", "researcher")
        self.assertIn("quote not found", self.stop("researcher"))
        self.assertIsNone(self.stop("researcher"))
        self.assertEqual(self.task("T-001")["status"], "blocked")

    def test_url_must_have_been_fetched_in_this_task(self):
        self.plan(); self.team("start", "T-001")
        self.claim(source="https://example.com/a"); self.handoff("T-001", "researcher")
        self.assertIn("never fetched", self.stop("researcher"))
        self.hook(hook_event_name="PostToolUse", agent_type="researcher", tool_name="WebFetch",
                  tool_input={"url": "https://example.com/a/"})
        self.assertIsNone(self.stop("researcher"))
        self.assertEqual(self.task("T-001")["status"], "done")

    def test_source_outside_project_is_refused(self):
        self.plan(); self.team("start", "T-001")
        self.claim(source="../../etc/hostname"); self.handoff("T-001", "researcher")
        self.assertIn("outside the project", self.stop("researcher"))

    def test_draft_cannot_use_unknown_or_unverified_claims(self):
        self.plan(); self.team("start", "T-001")
        self.claim(status="NOT VERIFIED"); self.handoff("T-001", "researcher")
        self.assertIsNone(self.stop("researcher"))
        reason = self.draft("A [T-001.C1] and B [T-001.C9].")
        self.assertIn("NOT VERIFIED", reason)
        self.assertIn("does not exist", reason)

    def test_review_cannot_pass_with_a_failed_criterion(self):
        self.plan(); self.research(); self.draft()
        self.assertIn("verdict is pass but", self.review(good=False, verdict="pass"))

    def test_missing_and_malformed_handoffs(self):
        self.plan(); self.team("start", "T-001")
        self.assertIn("missing file", self.stop("researcher"))
        self.team("unblock", "T-001", "--note", "x", ok=False)
        self.put("handoffs/T-001.json", "{not json")
        self.stop("researcher")
        self.assertEqual(self.task("T-001")["status"], "blocked")

    def test_question_for_the_user_needs_a_question(self):
        self.plan(); self.team("start", "T-001")
        self.handoff("T-001", "researcher", status="needs_decision")
        self.assertIn("open question", self.stop("researcher"))
        self.handoff("T-001", "researcher", status="needs_decision", open_questions=["Which year?"])
        self.assertIsNone(self.stop("researcher"))
        self.assertEqual(self.task("T-001")["status"], "needs_decision")

    # queue

    def test_order_and_crash_recovery(self):
        self.plan()
        self.assertIn("waiting for T-001", self.team("start", "T-002", ok=False))
        self.team("start", "T-001"); self.team("start", "T-001")
        self.assertIn("blocked", self.team("start", "T-001", ok=False))

    def test_parallel_adds_do_not_lose_tasks(self):
        cmd = [sys.executable, "scripts/team.py", "add", "--owner", "researcher", "--goal", "g", "--done", "d"]
        procs = [subprocess.Popen(cmd, cwd=self.dir, env=self.env, stdout=subprocess.DEVNULL) for _ in range(8)]
        self.assertEqual([p.wait() for p in procs], [0] * 8)
        self.assertEqual(len(self.team("status").splitlines()), 8)

    # gate

    def test_write_boundaries(self):
        self.plan()
        self.assertEqual(self.pre("researcher", "Write", file_path="research/T-001.json"), "deny")
        self.team("start", "T-001")
        good = str(self.dir / "research/T-001.json")
        self.assertEqual(self.pre("researcher", "Write", file_path=good), "allow")
        for path in ("drafts/T-002.md", "tasks/queue.json", "scripts/team.py", "research/../CLAUDE.md", "/etc/passwd"):
            self.assertEqual(self.pre("researcher", "Write", file_path=path), "deny", path)
        self.assertEqual(self.pre("lead", "Write", file_path="workspace/brief.md"), "allow")
        self.assertEqual(self.pre("lead", "Edit", file_path=".claude/settings.json"), "deny")

    def test_symlink_cannot_escape(self):
        (self.dir / "workspace/x.md").symlink_to("/tmp/outside.md")
        self.assertEqual(self.pre("lead", "Write", file_path="workspace/x.md"), "deny")

    def test_shell_is_limited_to_team_commands(self):
        run = lambda c, **k: self.pre("lead", "Bash", command=c, **k)
        self.assertEqual(run("python3 scripts/team.py status"), "allow")
        self.assertEqual(run('python3 scripts/team.py add --owner writer --goal "Q&A; costs" --done "a > b"'), "allow")
        for bad in ("rm -rf .", "python3 scripts/team.py status; rm x", "python3 scripts/team.py status&&ls",
                    "python3 scripts/team.py status > tasks/queue.json", "python3 scripts/team.py show $(id)",
                    "python3 scripts/team.py show `id`", "python3 scripts/team.py status\nls",
                    "python3 -c x scripts/team.py", "X=1 python3 scripts/team.py status"):
            self.assertEqual(run(bad), "deny", bad)
        self.assertEqual(self.pre("writer", "Bash", command="python3 scripts/team.py status"), "deny")

    def test_approval_actions_ask_and_never_pass_silently(self):
        cmd = "python3 scripts/team.py release T-002"
        self.assertEqual(self.pre("lead", "Bash", command=cmd), "ask")
        self.assertEqual(self.pre("lead", "Bash", mode="bypassPermissions", command=cmd), "deny")
        self.assertEqual(self.pre("lead", "mcp__mail__send"), "ask")
        self.assertEqual(self.pre("lead", "mcp__mail__send", mode="dontAsk"), "deny")
        self.assertEqual(self.pre("writer", "mcp__mail__send"), "deny")

    def test_delegation_needs_a_started_task(self):
        self.plan()
        self.assertEqual(self.pre("lead", "Agent", subagent_type="researcher"), "deny")
        self.team("start", "T-001")
        self.assertEqual(self.pre("lead", "Agent", subagent_type="researcher"), "allow")
        self.assertEqual(self.pre("lead", "Agent", subagent_type="general-purpose"), "deny")

    def test_reviewer_does_not_see_the_writers_account(self):
        self.assertEqual(self.pre("reviewer", "Read", file_path=str(self.dir / "handoffs/T-002.json")), "deny")
        self.assertIsNone(self.pre("reviewer", "Read", file_path=str(self.dir / "drafts/T-002.md")))

    def test_gate_fails_closed(self):
        self.assertEqual(self.raw_hook("not json").returncode, 2)
        self.put("tasks/queue.json", "broken")
        r = self.raw_hook(json.dumps({"hook_event_name": "PreToolUse", "agent_type": "writer", "tool_name": "Write",
                                      "tool_input": {"file_path": "drafts/T-002.md"}}))
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
