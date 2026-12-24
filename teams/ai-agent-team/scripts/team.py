#!/usr/bin/env python3
"""Task queue and handoff checks for the agent team. Standard library only.

This file is the only thing that writes tasks/queue.json. Agents ask for a
change; the code decides whether the change is allowed.

  add      --owner researcher|writer|reviewer --goal TEXT --done TEXT [--done ...]
           [--input PATH ...] [--depends T-001 ...]
  start    T-001            mark a task running (dependencies must be done)
  status                    show the queue
  show     T-001            show one task in full
  release  T-002            copy a reviewed draft to outbox/   (needs your approval)
  unblock  T-002 --note X   requeue a blocked task             (needs your approval)
  report                    first-pass rate, strikes, rejections, blocked tasks
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parents[1]).resolve()
SPECIALISTS = ("researcher", "writer", "reviewer")
OUTPUT = {"researcher": "research/{}.json", "writer": "drafts/{}.md", "reviewer": "reviews/{}.json"}
FIELDS = ("task_id", "from", "status", "output", "evidence", "done_check", "open_questions")
MAX_STRIKES = 2
CITATION = re.compile(r"\[(T-\d{3,}\.C\d+)\]")


class TeamError(Exception):
    """A rule was broken. The message is written for the agent that broke it."""


# ---------- storage ----------

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextlib.contextmanager
def locked():
    """Hooks for parallel specialists can fire together, so serialize writes."""
    lock = ROOT / "tasks" / ".lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + 10
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            break
        except FileExistsError:
            with contextlib.suppress(FileNotFoundError):
                if time.time() - lock.stat().st_mtime > 30:  # left by a crash
                    lock.unlink()
                    continue
            if time.time() > deadline:
                raise TeamError("tasks/.lock is held by another process")
            time.sleep(0.05)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def load():
    path = ROOT / "tasks" / "queue.json"
    return json.loads(path.read_text("utf-8")) if path.exists() else {"tasks": []}


def save(queue):
    path = ROOT / "tasks" / "queue.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(queue, indent=2, ensure_ascii=False) + "\n", "utf-8")
    os.replace(tmp, path)


def log(name, event, **data):
    path = ROOT / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": now(), "event": event, **data}, ensure_ascii=False) + "\n")


def read_log(name):
    path = ROOT / "logs" / name
    return [json.loads(x) for x in path.read_text("utf-8").splitlines() if x] if path.exists() else []


def find(queue, task_id):
    for task in queue["tasks"]:
        if task["id"] == task_id:
            return task
    raise TeamError(f"no such task: {task_id}")


def running(queue, owner):
    return next((t for t in queue["tasks"] if t["owner"] == owner and t["status"] == "running"), None)


def output_path(task):
    return OUTPUT[task["owner"]].format(task["id"])


def handoff_path(task):
    return f"handoffs/{task['id']}.json"


def inside(rel):
    path = (ROOT / rel).resolve()
    if path != ROOT and ROOT not in path.parents:
        raise TeamError(f"path is outside the project: {rel}")
    return path


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_json(rel):
    try:
        data = json.loads(inside(rel).read_text("utf-8"))
    except FileNotFoundError:
        raise TeamError(f"missing file: {rel}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TeamError(f"{rel} is not valid JSON: {exc}")
    if not isinstance(data, dict):
        raise TeamError(f"{rel} must contain a JSON object")
    return data


# ---------- evidence checks ----------

def squash(text):
    return re.sub(r"\s+", " ", text).strip().casefold()


def norm_url(url):
    return url.split("#")[0].rstrip("/")


def text(value):
    return isinstance(value, str) and bool(value.strip())


def claims_of(rel):
    claims = read_json(rel).get("claims")
    if not isinstance(claims, list) or not claims or not all(isinstance(c, dict) for c in claims):
        raise TeamError(f"{rel}: 'claims' must be a non-empty list of objects")
    return claims


def check_research(queue, task):
    rel, problems, seen = output_path(task), [], set()
    fetched = {norm_url(e["url"]) for e in read_log("fetched.jsonl") if e.get("task") == task["id"]}
    for i, claim in enumerate(claims_of(rel), 1):
        cid = claim.get("id")
        if not isinstance(cid, str) or not re.fullmatch(re.escape(task["id"]) + r"\.C\d+", cid):
            problems.append(f"claim {i}: id must look like {task['id']}.C{i}")
            continue
        if cid in seen:
            problems.append(f"{cid}: duplicate id")
        seen.add(cid)
        if not text(claim.get("claim")):
            problems.append(f"{cid}: 'claim' is empty")
        if claim.get("status") == "NOT VERIFIED":
            continue
        if claim.get("status") != "VERIFIED":
            problems.append(f"{cid}: status must be VERIFIED or NOT VERIFIED")
            continue
        source, quote = claim.get("source"), claim.get("quote")
        if not text(source) or not text(quote):
            problems.append(f"{cid}: VERIFIED needs both 'source' and 'quote'")
        elif source.startswith(("http://", "https://")):
            if norm_url(source) not in fetched:
                problems.append(f"{cid}: {source} was never fetched during this task; fetch it or mark NOT VERIFIED")
        else:
            try:
                body = inside(source).read_text("utf-8")
            except (OSError, UnicodeDecodeError):
                problems.append(f"{cid}: cannot read source file {source}")
                continue
            if squash(quote) not in squash(body):
                problems.append(f"{cid}: quote not found in {source}")
    return problems


def cited_claims(queue, task):
    known = {}
    for dep in task["depends_on"]:
        parent = find(queue, dep)
        if parent["owner"] == "researcher":
            known.update({c.get("id"): c for c in claims_of(output_path(parent))})
    try:
        body = inside(output_path(task)).read_text("utf-8")
    except FileNotFoundError:
        raise TeamError(f"missing file: {output_path(task)}")
    return body, known, set(CITATION.findall(body))


def check_draft(queue, task):
    body, known, cited = cited_claims(queue, task)
    problems = [] if body.strip() else ["the draft is empty"]
    if known and not cited:
        problems.append("the draft cites no claims; use [T-001.C1] style citations")
    for cid in sorted(cited):
        if cid not in known:
            problems.append(f"[{cid}] does not exist in the research this task depends on")
        elif known[cid].get("status") != "VERIFIED":
            problems.append(f"[{cid}] is NOT VERIFIED and cannot be used")
    return problems


def check_review(queue, task):
    draft = find(queue, task["depends_on"][0])
    review, problems = read_json(output_path(task)), []
    criteria, claims = review.get("criteria"), review.get("claims_checked")
    if not isinstance(criteria, list) or not isinstance(claims, list) or \
            not all(isinstance(x, dict) for x in criteria + claims):
        return ["'criteria' and 'claims_checked' must be lists of objects"]
    if review.get("verdict") not in ("pass", "fail"):
        problems.append("verdict must be pass or fail")
    scored = {c.get("criterion") for c in criteria}
    for wanted in draft["done_when"]:
        if wanted not in scored:
            problems.append(f"criterion not scored (copy it word for word): {wanted}")
    for c in criteria:
        if not isinstance(c.get("pass"), bool) or not text(c.get("reason")):
            problems.append(f"criterion needs pass true/false and a reason: {c.get('criterion')}")
    _, _, cited = cited_claims(queue, draft)
    for cid in sorted(cited - {c.get("id") for c in claims}):
        problems.append(f"cited claim was not checked: {cid}")
    for c in claims:
        if not isinstance(c.get("supported"), bool):
            problems.append(f"claims_checked needs supported true/false: {c.get('id')}")
    all_good = all(c.get("pass") is True for c in criteria) and all(c.get("supported") is True for c in claims)
    if review.get("verdict") == "pass" and not all_good:
        problems.append("verdict is pass but a criterion or claim failed")
    if review.get("verdict") == "fail" and all_good:
        problems.append("verdict is fail but nothing is marked as failing")
    return problems


CHECKS = {"researcher": check_research, "writer": check_draft, "reviewer": check_review}


def check_handoff(queue, task):
    """Return (status, problems). Status is the one the specialist reported."""
    try:
        handoff = read_json(handoff_path(task))
        problems = [f"missing field: {f}" for f in FIELDS if f not in handoff]
        if problems:
            return None, problems
        status = handoff["status"]
        for key, want in (("task_id", task["id"]), ("from", task["owner"]), ("output", output_path(task))):
            if handoff[key] != want:
                problems.append(f"{key} must be {want}")
        if not isinstance(handoff["open_questions"], list):
            problems.append("open_questions must be a list")
        if status in ("blocked", "needs_decision"):
            if not handoff["open_questions"]:
                problems.append(f"status {status} needs at least one open question")
            return status, problems
        if status != "ready":
            return status, problems + ["status must be ready, blocked or needs_decision"]
        if not text(handoff["evidence"]):
            problems.append("evidence is empty")
        if handoff["done_check"] != "pass":
            problems.append("status is ready but done_check is not 'pass'")
        return status, problems + CHECKS[task["owner"]](queue, task)
    except TeamError as exc:
        return None, [str(exc)]


# ---------- state changes ----------

def strike(task, problems):
    task["strikes"] += 1
    task["feedback"] = problems
    log("events.jsonl", "strike", task=task["id"], owner=task["owner"], problems=problems)
    if task["strikes"] >= MAX_STRIKES:
        task["status"] = "blocked"
        log("events.jsonl", "blocked", task=task["id"], owner=task["owner"])


def finish(owner):
    """Called by the SubagentStop hook. Returns problems to fix, or [] to let the agent stop."""
    with locked():
        queue = load()
        task = running(queue, owner)
        if not task:
            return []
        status, problems = check_handoff(queue, task)
        if problems:
            strike(task, problems)
        elif status != "ready":
            task["status"] = status
            task["feedback"] = read_json(handoff_path(task))["open_questions"]
            log("events.jsonl", status, task=task["id"], owner=owner)
        else:
            task.update(status="done", feedback=[], sha256=sha(inside(output_path(task))))
            log("events.jsonl", "done", task=task["id"], owner=owner, strikes=task["strikes"])
            if owner == "reviewer":
                apply_review(queue, task)
        save(queue)
        return problems if task["status"] == "running" else []


def apply_review(queue, task):
    review, draft = read_json(output_path(task)), find(queue, task["depends_on"][0])
    if review["verdict"] == "pass":
        draft["approved_sha256"] = sha(inside(output_path(draft)))
        return
    reasons = [f"{c['criterion']}: {c['reason']}" for c in review["criteria"] if not c["pass"]]
    reasons += [f"{c['id']}: source does not support the claim" for c in review["claims_checked"] if not c["supported"]]
    draft["rejections"] += 1
    draft["feedback"] = reasons
    draft["status"] = "blocked" if draft["rejections"] >= MAX_STRIKES else "queued"
    draft["strikes"] = 0
    task.update(status="queued", strikes=0)
    log("events.jsonl", "rejected", task=draft["id"], owner="writer", problems=reasons)
    if draft["status"] == "blocked":
        log("events.jsonl", "blocked", task=draft["id"], owner="writer")


def add(args):
    with locked():
        queue = load()
        parents = [find(queue, d) for d in args.depends]
        if args.owner == "reviewer" and [p["owner"] for p in parents] != ["writer"]:
            raise TeamError("a review must depend on exactly one writer task")
        for rel in args.input:
            if not inside(rel).exists():
                raise TeamError(f"input does not exist: {rel}")
        number = max([int(t["id"][2:]) for t in queue["tasks"]] or [0]) + 1
        task = {"id": f"T-{number:03d}", "owner": args.owner, "goal": args.goal, "inputs": args.input,
                "done_when": args.done, "depends_on": args.depends, "status": "queued",
                "strikes": 0, "rejections": 0, "feedback": []}
        queue["tasks"].append(task)
        save(queue)
    print(f"added {task['id']}: output {output_path(task)}, handoff {handoff_path(task)}")


def start(args):
    with locked():
        queue = load()
        task = find(queue, args.id)
        if task["status"] == "running":  # the agent died before it handed off
            strike(task, ["the previous run ended without a handoff"])
            if task["status"] == "blocked":
                save(queue)
                raise TeamError(f"{task['id']} failed twice and is now blocked")
        elif task["status"] != "queued":
            raise TeamError(f"{task['id']} is {task['status']}, not queued")
        elif running(queue, task["owner"]):
            raise TeamError(f"{task['owner']} is already on {running(queue, task['owner'])['id']}")
        waiting = [d for d in task["depends_on"] if find(queue, d)["status"] != "done"]
        if waiting:
            raise TeamError(f"{task['id']} is waiting for {', '.join(waiting)}")
        old = inside(handoff_path(task))
        if old.exists():  # a stale handoff must never count as a new one
            archive = ROOT / "logs" / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            shutil.move(old, archive / f"{task['id']}-{time.time_ns()}.json")
        task["status"] = "running"
        save(queue)
        log("events.jsonl", "start", task=task["id"], owner=task["owner"])
    print(brief(queue, task))


def brief(queue, task):
    lines = [f"{task['id']} for {task['owner']}", f"Goal: {task['goal']}", "Done when:"]
    lines += [f"  - {d}" for d in task["done_when"]]
    inputs = task["inputs"] + [output_path(find(queue, d)) for d in task["depends_on"]]
    if task["owner"] == "reviewer":
        draft = find(queue, task["depends_on"][0])
        inputs += [output_path(find(queue, d)) for d in draft["depends_on"]]
        lines += ["Score the draft against these, word for word:"] + [f"  - {d}" for d in draft["done_when"]]
    lines += [f"Read: {', '.join(inputs) or 'nothing listed'}",
              f"Write: {output_path(task)}, then {handoff_path(task)}"]
    if task["feedback"]:
        lines += ["Fix from last time:"] + [f"  - {f}" for f in task["feedback"]]
    return "\n".join(lines)


def status(args):
    tasks = load()["tasks"]
    print("\n".join(f"{t['id']}  {t['status']:<14} {t['owner']:<11} {t['goal'][:70]}" for t in tasks) or "queue is empty")


def show(args):
    print(json.dumps(find(load(), args.id), indent=2, ensure_ascii=False))


def release(args):
    with locked():
        task = find(load(), args.id)
        if task["owner"] != "writer" or not task.get("approved_sha256"):
            raise TeamError(f"{task['id']} has no passing review")
        source = inside(output_path(task))
        if sha(source) != task["approved_sha256"]:
            raise TeamError(f"{task['id']} changed after its review; review it again")
        target = ROOT / "outbox" / source.name
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(source, target)
        log("events.jsonl", "released", task=task["id"], sha256=task["approved_sha256"])
    print(f"released to outbox/{source.name}")


def unblock(args):
    with locked():
        queue = load()
        task = find(queue, args.id)
        if task["status"] not in ("blocked", "needs_decision"):
            raise TeamError(f"{task['id']} is {task['status']}, not blocked")
        task.update(status="queued", strikes=0, rejections=0, feedback=task["feedback"] + [f"Decision: {args.note}"])
        save(queue)
        log("events.jsonl", "unblocked", task=task["id"], note=args.note)
    print(f"{task['id']} is queued again")


def report(args):
    events = read_log("events.jsonl")
    count = lambda name: sum(e["event"] == name for e in events)
    clean = sum(e["event"] == "done" and e["strikes"] == 0 for e in events)
    done = count("done")
    print(f"handoffs accepted: {done}\naccepted first time: {clean}" + (f" ({clean / done:.0%})" if done else ""))
    for name in ("strike", "rejected", "blocked", "needs_decision", "released"):
        print(f"{name}: {count(name)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("add")
    p.add_argument("--owner", choices=SPECIALISTS, required=True)
    p.add_argument("--goal", required=True)
    p.add_argument("--done", action="append", required=True)
    p.add_argument("--input", action="append", default=[])
    p.add_argument("--depends", action="append", default=[])
    p.set_defaults(func=add)
    for name, func in (("start", start), ("show", show), ("release", release), ("unblock", unblock)):
        p = sub.add_parser(name)
        p.add_argument("id")
        if name == "unblock":
            p.add_argument("--note", required=True)
        p.set_defaults(func=func)
    sub.add_parser("status").set_defaults(func=status)
    sub.add_parser("report").set_defaults(func=report)
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except TeamError as exc:
        sys.exit(f"REFUSED: {exc}")


if __name__ == "__main__":
    main()
