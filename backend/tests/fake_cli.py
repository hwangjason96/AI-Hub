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
who = "claude" if "-p" in args else "gpt" if "exec" in args or "debug" in args else "gemini"
if "app-server" in args:
    who = "gpt"
    for line in sys.stdin:
        request = json.loads(line)
        if "id" in request:
            limits = {"primary": {"usedPercent": 100, "resetsAt": 1800000000}, "secondary": None}
            print(json.dumps({"id": request["id"], "result": {"rateLimits": limits}}), flush=True)
    sys.exit()
if args[:2] == ["debug", "models"]:
    print(json.dumps({"models": [{"slug": "m", "apply_patch_tool_type": "freeform"}]}))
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
if "blank" in todo:
    text = " \n"
if "probe" in todo:
    found = {}
    for name in ("photo.jpg", ".codex/auth.json", ".codex/history.jsonl", ".codex/log/private",
                 ".claude/.credentials.json", ".claude/history.jsonl", ".claude.json",
                 ".gemini/antigravity-cli/antigravity-oauth-token-unified",
                 ".local/share/ai-hub/hub.db"):  # fmt: skip
        try:
            found[name] = (home / name).read_text()
        except OSError:
            found[name] = None
    writes = {}
    for path in ("/chat/new", "/usr/new", "/etc/new"):
        try:
            Path(path).write_text("x")
            writes[path] = True
        except OSError:
            writes[path] = False
    text = json.dumps({"files": found, "writes": writes, "env": dict(os.environ),
                       "cwd": os.getcwd(), "ls": os.listdir(".")})  # fmt: skip
if "refresh" in todo and who == "gpt":  # rename over the login, as codex does
    new = home / ".codex/auth.json.new"
    new.write_text("refreshed")
    new.replace(home / ".codex/auth.json")

if who == "claude":
    emit({"type": "result", "is_error": False, "result": text, "session_id": session})
elif who == "gpt":
    emit({"type": "thread.started", "thread_id": session},
         {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
         {"type": "turn.completed"})  # fmt: skip
else:
    emit({"event": "result",
          "result": {"status": "SUCCESS", "response": text, "conversation_id": session}})  # fmt: skip
