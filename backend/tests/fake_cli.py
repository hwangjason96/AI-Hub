#!/usr/bin/python3
"""Stands in for claude, codex and agy inside the real sandbox.

It keeps a transcript in the same place as the real CLI and obeys directives in the
prompt: "gpt:fail503" affects only GPT, "all:sleep=9" affects every model.
"""

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

args, home = sys.argv[1:], Path.home()


def look() -> dict:
    """What this process can see: seeded files by content, and its working folder."""
    seen = []
    for folder, _, names in os.walk(home):
        for name in names:
            path = Path(folder, name)
            try:
                text = path.read_text()
            except (OSError, ValueError):
                continue
            if text in ("private", "outside", "refreshed") or text.endswith("-login"):
                seen.append(str(path.relative_to(home)))
    return {"files": sorted(seen), "cwd": os.getcwd(), "ls": os.listdir("."),
            "junk": sorted(p.read_text() for p in home.glob(".*/junk"))}  # fmt: skip


who = "claude" if "-p" in args else "gpt" if "exec" in args or "debug" in args else "gemini"
if "app-server" in args:
    who = "gpt"
    for line in sys.stdin:
        request = json.loads(line)
        if "id" in request:
            limits = {"primary": {"usedPercent": 100, "resetsAt": 1800000000}, "secondary": None,
                      "look": look()}
            print(json.dumps({"id": request["id"], "result": {"rateLimits": limits}}), flush=True)
    sys.exit()
if args[:2] == ["debug", "models"]:
    print(json.dumps({"models": [{"slug": "m", "apply_patch_tool_type": "freeform",
                                  "look": look()}]}))
    sys.exit()
if args[:1] == ["usage"]:
    bucket = {"id": "gemini-5h", "remaining_fraction": 0, "reset_time": "2027-01-15T08:00:00Z"}
    print(json.dumps({"command": {"data": {"groups": [{"buckets": [bucket]}]}}}))
    sys.exit()

prompt = sys.stdin.read()
folder = home / {
    "claude": ".claude/projects",
    "gpt": ".codex/sessions",
    "gemini": ".gemini/antigravity-cli/conversations",
}[who]
folder.mkdir(parents=True, exist_ok=True)

session = None
if "--resume" in args:
    session = args[args.index("--resume") + 1]
elif "resume" in args:
    session = args[-2]
elif "--conversation" in args:
    session = args[args.index("--conversation") + 1]
log = folder / f"{session or uuid.uuid4()}.txt"
if session and not log.exists():
    sys.exit("No conversation found")
session = log.stem
with log.open("a") as f:  # like the real CLIs, record the prompt before calling the model
    f.write(json.dumps(prompt) + "\n")

current = prompt.rsplit("[Current message]\n", 1)[-1]
todo = dict(
    (m[1], m[2]) for m in re.finditer(rf"\b(?:{who}|all):([a-z0-9]+)(?:=(\S+))?", current)
)


def emit(*events):
    for e in events:
        print(json.dumps(e), flush=True)


def fail(text, **extra):
    if who == "claude":
        emit(*extra.get("events", []))
        emit({"type": "result", "is_error": True, "result": text, "session_id": session})
    elif who == "gpt":
        emit({"type": "thread.started", "thread_id": session},
             {"type": "turn.failed", "error": {"message": text}})  # fmt: skip
    else:
        emit({"event": "result", "result": {"status": "ERROR", "error": text}})
    sys.exit(1)


if "sleep" in todo:
    # A detached grandchild must die with the call too.
    subprocess.Popen(["/usr/bin/sleep", "54321"], start_new_session=True)
    time.sleep(float(todo["sleep"]))
if "fail503" in todo:
    fail("API Error: 503 Service Unavailable")
if "fail404" in todo:
    fail("API Error: 404 Not Found")
if "rate" in todo:
    fail("429 Too Many Requests, try again later")
if "slow" in todo:
    fail("504 Gateway Timeout: request timed out")
if "secret" in todo:
    fail("weird failure token=SECRET-DIAGNOSTIC")
if "auth" in todo:
    fail("Not logged in")
if "context" in todo:
    fail("Prompt is too long")
if "limit" in todo:
    info = {"status": "rejected", "resetsAt": 1800000000}
    fail("You've hit your usage limit",
         events=[{"type": "rate_limit_event", "rate_limit_info": info}])  # fmt: skip

seen = [json.loads(line) for line in log.read_text().splitlines()]
text = json.dumps({"who": who, "seen": seen})
if step := re.match(r"Step: (\w+)", prompt):  # a Barrack call, answered with a small change
    number = len(re.findall(r"def test_", prompt.split('<data name="source">')[1])) + 1
    text = {
        "plan": json.dumps({"summary": f"Change {number}", "api": None, "compute": "Add a value.",
                            "visual": "Show it.", "risks": ["None known."]}),
        "critique": "Fine. See https://example.com/a",
        "compute": json.dumps({"files": [
            {"path": "model.py", "text": f"VALUE = {number}\n"},
            {"path": f"tests/test_{number}.py", "text": "import unittest\nimport model\n\n\n"
             "class T(unittest.TestCase):\n    def test_value(self):\n"
             f"        self.assertGreaterEqual(model.VALUE, {number})\n"}]}),
        "visual": "```json\n" + json.dumps({"files": [
            {"path": "frontend/index.html", "text": f"<h1>{number}</h1>\n"}]}) + "\n```",
        "audit": json.dumps({"verdict": "pass", "findings": [
            {"severity": "minor", "layer": "visual", "path": "frontend/index.html",
             "message": "Plain page.", "fix": None}]}),
    }[step[1]]
    if "refuse" in todo:
        text = json.dumps({"refused": "Cannot make this edit."})
    if (home / "probe-barrack").exists() or "PROBE-BARRACK" in prompt:
        print(json.dumps(look()), file=sys.stderr)
if "blank" in todo:
    text = " \n"
if "probe" in todo:
    writes = {}
    for path in ("/chat/new", "/usr/new", "/etc/new"):
        try:
            Path(path).write_text("x")
            writes[path] = True
        except OSError:
            writes[path] = False
    text = json.dumps({**look(), "writes": writes, "env": dict(os.environ)})
if "junk" in todo:  # like the real CLIs, leave caches and logs beside the sessions
    for name in (".claude", ".codex", ".gemini"):
        (home / name).mkdir(exist_ok=True)
        (home / name / "junk").write_text(todo["junk"])
if "refresh" in todo and who != "gemini":
    # Both replace the login by renaming. claude also locks beside its login folder, and
    # codex first follows the link to the real file.
    if who == "claude":
        login = Path(os.environ["CLAUDE_SECURESTORAGE_CONFIG_DIR"], ".credentials.json")
        Path(f"{login.parent}.lock").mkdir()
    else:
        login = (home / ".codex/auth.json").resolve()
        (login.parent / "auth.json.lock").touch()
    new = login.with_name(login.name + ".tmp.1")
    new.write_text("refreshed")
    new.replace(login)

if who == "claude":
    emit({"type": "result", "is_error": False, "result": text, "session_id": session})
elif who == "gpt":
    emit({"type": "thread.started", "thread_id": session},
         {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
         {"type": "turn.completed"})  # fmt: skip
else:
    emit({"event": "result",
          "result": {"status": "SUCCESS", "response": text, "conversation_id": session}})  # fmt: skip
