import asyncio
import json
import os
import sqlite3
import subprocess
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from ai_hub import agents, workflow
from ai_hub.agents import Stop
from ai_hub.providers import Outcome
from ai_hub.runner import agy_limit
from ai_hub.store import Store
from ai_hub.tasks import TERMINAL

from .base import new_id
from .test_projects import ProjectCase, request

PASSED = {"status": "passed", "exit_code": 0, "output": "ok", "truncated": False, "reason": None}
FAILED = PASSED | {"status": "failed", "exit_code": 1, "reason": "test_failed"}
PLAN = {"summary": "s", "api": None, "compute": "c", "visual": "v", "risks": []}


def files(**named):
    """files(model__py="x") -> a writer's reply"""
    items = [{"path": k.replace("__", ".").replace("_S_", "/"), "text": v} for k, v in named.items()]
    return json.dumps({"files": items})


def finding(severity="blocking", layer="compute", path=None):
    return {"severity": severity, "layer": layer, "path": path, "message": "m", "fix": None}


def audit(*findings):
    block = any(f["severity"] == "blocking" for f in findings)
    return json.dumps({"verdict": "block" if block else "pass", "findings": findings})


class LongAuditTest(unittest.TestCase):
    DIFF = (
        "diff --git a/old.py b/old.py\nindex 1..2 100644\n--- a/old.py\n+++ b/old.py\n@@ -1 +1 @@\n-A = 1\n+A = 2\n"
        "diff --git a/new.py b/new.py\nnew file mode 100644\nindex 0..3\n--- /dev/null\n+++ b/new.py\n"
        "@@ -0,0 +1,2 @@\n+diff --git a/x b/x\n+NEW = 1\n"
        "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-G = 1\n"
    )  # fmt: skip

    def prompt(self, source):
        doc = {"type": "build", "text": "t", "automatic": False, "plan": PLAN, "diff": self.DIFF, "tests": PASSED}
        project = {"goal": "g", "metric": "m", "direction": "higher", "margin": 1}
        return agents.instruction("audit", doc, project, source, "env")

    def test_a_new_file_is_sent_once_when_the_audit_would_be_too_long(self):
        self.assertIn(self.DIFF, self.prompt("short"))
        long = self.prompt("x" * agents.MAX_GEMINI)
        self.assertNotIn("NEW = 1", long)
        for kept in ("+A = 2", "-G = 1", "b/new.py\nnew file mode 100644\n(new file, complete"):
            self.assertIn(kept, long)
        self.assertIn("Audit the whole diff", long)


class TaskCase(ProjectCase):
    works = True
    real_box = False

    async def asyncSetUp(self):
        self.script = {}  # step -> replies in order, the last one repeats
        self.asked = []
        self.turns = Counter()  # per step, so that every scripted edit is a new one
        self.results = [PASSED]
        self.stopped = {}
        await super().asyncSetUp()

    async def boot(self):
        await super().boot()
        flow = self.flow = self.hub.workflow
        if not self.real_box:
            async def run(folder):
                self.exported = sorted(
                    str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file()
                )
                return self.results.pop(0) if len(self.results) > 1 else self.results[0]

            flow.box.run = run
        self.hub.runner.agent = self.agent

    async def agent(self, model, step, prompt, system=""):
        self.asked.append((model, step, prompt))
        self.turns[step] += 1
        n = self.turns[step]
        default = {
            "plan": json.dumps(PLAN), "critique": "fine",
            "compute": files(model__py=f"V = {n}\n"),
            "visual": files(frontend_S_index__html=f"<p>{n}</p>\n"), "audit": audit(),
            "vote": '{"vote":"yes","reason":"needed"}',
        }  # fmt: skip
        replies = self.script.get((model, step)) or self.script.get(step) or [default[step]]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if callable(reply):
            reply = await reply()
        return reply if isinstance(reply, Outcome) else Outcome(text=reply, worked=True)

    async def project(self, name="Digits"):
        project = await self.made(name)
        return project["project_id"], project["current_task"]["task_id"]

    async def task(self, task_id):
        status, doc = await self.get(f"/api/tasks/{task_id}")
        self.assertEqual(status, 200, doc)
        return doc

    async def until(self, task_id, *wanted):
        for _ in range(1500):
            doc = await self.task(task_id)
            if doc["status"] in wanted or doc["step"] in wanted:
                return doc
            if doc["status"] in TERMINAL:
                break
            await asyncio.sleep(0.01)
        self.fail(f"{doc['status']} {doc['step']} {doc['error']}, not {wanted}")

    async def act(self, doc, action, action_id=None, version=None):
        body = {
            "action_id": action_id or new_id(), "version": version or doc["version"],
            "action": action,
        }  # fmt: skip
        return await self.call("POST", f"/api/tasks/{doc['task_id']}/actions", json=body)

    async def do(self, doc, action):
        status, receipt = await self.act(doc, action)
        self.assertEqual((status, receipt), (202, {"task_id": doc["task_id"],
                                                   "version": doc["version"] + 1}))  # fmt: skip

    async def to_review(self, task_id):
        await self.do(await self.until(task_id, "awaiting_approval"), "approve")
        return await self.until(task_id, "awaiting_review")

    async def merged(self, task_id):
        await self.do(await self.to_review(task_id), "merge")
        return await self.until(task_id, "merged")

    async def modify(self, project_id, prompt="change it", task_id=None):
        body = {"task_id": task_id or new_id(), "prompt": prompt}
        return await self.call("POST", f"/api/projects/{project_id}/tasks", json=body)

    def rev(self, ref, name="Digits"):
        return self.git(name, "rev-parse", "--verify", "-q", ref, check=False).stdout.strip()

    def refs(self, name="Digits"):
        return self.git(name, "for-each-ref", "--format=%(refname)").stdout.split()

    def assertTidy(self, name="Digits"):
        self.assertEqual(self.git(name, "status", "--porcelain", "--ignored").stdout, "")
        self.git(name, "fsck", "--strict")
        self.assertEqual(list(self.config.data.glob("scratch-*")), [])


class FlowTest(TaskCase):
    async def test_build_then_modify_through_merge(self):
        project_id, build = await self.project()
        doc = await self.until(build, "awaiting_approval")
        self.assertEqual((doc["plan"], doc["critique"], doc["calls"]), (PLAN, "fine", 2))
        self.assertEqual(doc["actions"], ["approve", "reject"])
        self.assertEqual(self.rev("main"), "")  # nothing is on main before a merge
        doc = await self.to_review(build)
        self.assertEqual(doc["actions"], ["merge", "discard"])
        self.assertEqual(self.rev("main"), "")
        self.assertIn("+V = 1", doc["diff"])
        self.assertEqual(doc["tests"], PASSED | {"head": doc["head"]})
        self.assertEqual(doc["audit"], {"verdict": "pass", "findings": [], "head": doc["head"]})
        await self.do(doc, "merge")
        done = await self.until(build, "merged")
        self.assertEqual((done["tag"], done["calls"], done["actions"]), (f"merge/{build}", 5, []))
        self.assertEqual([s["step"] for s in done["steps"]], [
            "plan", "critique", "approve", "compute", "visual", "tests", "audit", "review",
            "merge"])  # fmt: skip
        self.assertEqual({s["status"] for s in done["steps"]}, {"completed"})
        self.assertEqual(self.refs(), ["refs/heads/main", f"refs/tags/merge/{build}"])
        self.assertEqual(self.rev("main"), done["head"])
        self.assertEqual((self.networks / "Digits/model.py").read_text(), "V = 1\n")
        self.assertTidy()
        self.assertEqual(self.git("Digits", "log", "-1", "--format=%an <%ae>", "main").stdout,
                         "AI-Hub <ai-hub@localhost>\n")  # fmt: skip

        change = new_id()
        reply = await self.modify(project_id, " make it 2\n", change)
        self.assertEqual(reply, (202, {"task_id": change, "version": 1}))
        doc = await self.merged(change)
        self.assertEqual((doc["type"], doc["text"], doc["base"]),
                         ("modify", " make it 2\n", done["head"]))  # fmt: skip
        self.assertEqual((self.networks / "Digits/model.py").read_text(), "V = 2\n")
        self.assertEqual(self.git("Digits", "merge-base", "--is-ancestor", done["head"], "main")
                         .returncode, 0)  # fmt: skip
        self.assertTidy()
        _, project = await self.get(f"/api/projects/{project_id}")
        self.assertEqual(project["current_task"], doc)
        self.assertEqual(set(doc), {
            "task_id", "project_id", "type", "text", "created_at", "updated_at", "version",
            "status", "step", "round", "calls", "call_limit", "steps", "waiting_on", "actions", "plan",
            "critique", "base", "head", "diff", "tests", "audit", "tag", "error",
            "cycle_id", "automatic"})  # fmt: skip
        self.assertEqual([(m, s) for m, s, _ in self.asked[:5]], [
            ("gpt", "plan"), ("gemini", "critique"), ("claude", "compute"), ("gpt", "visual"),
            ("gemini", "audit")])  # fmt: skip
        self.assertIn("make it 2", self.asked[5][2])
        self.assertIn("V = 1", self.asked[5][2])

    async def test_edits_outside_the_layer_are_rejected(self):
        for number, (step, reply, code, who) in enumerate((
            ("visual", files(model__py="hacked"), "layer_violation", "GPT"),
            ("visual", files(frontend_S_a="x", tests_S_test_a__py="x"), "layer_violation", "GPT"),
            ("compute", files(frontend_S_index__html="x"), "layer_violation", "Claude"),
            ("compute", files(ok="x", __git_S_hooks_S_post_commit="x"), "unsafe_path", "Claude"),
            ("compute", files(ok="x", ___S_up="x"), "unsafe_path", "Claude"),
            ("compute", "I would rather explain.", "invalid_output", "Claude"),
            ("compute", '{"refused":"no"}', "refused", "Claude"),
        )):  # fmt: skip
            with self.subTest(code=code, number=number):
                self.script = {step: [reply]}
                name = f"net{number}"
                project_id, task_id = await self.project(name)
                await self.do(await self.until(task_id, "awaiting_approval"), "approve")
                doc = await self.until(task_id, "failed")
                self.assertEqual((doc["error"]["code"], doc["error"]["model"]),
                                 ("all_writers_failed", None))  # fmt: skip
                tries = [s for s in doc["steps"] if s["step"] == step]
                self.assertEqual({t["error"]["code"] for t in tries}, {code})
                self.assertEqual(len(tries), 3)
                self.assertIn("no" if code == "refused" else who, tries[0]["error"]["message"])
                # The whole turn is refused. Only the earlier, accepted commit remains.
                self.assertNotIn("hacked", doc["diff"])
                self.assertEqual(self.rev(f"task/{task_id}", name), doc["head"])
                self.assertEqual(doc["head"] == doc["base"], step == "compute")
                self.assertEqual(self.rev("main", name), "")
                self.assertEqual(self.entries()[0].count(name), 1)
                self.assertTidy(name)
                self.assertEqual((await self.modify(project_id))[0], 202)  # the project goes on
                await self.do(await self.until((await self.latest(project_id)), "awaiting_approval"),
                              "reject")  # fmt: skip
                await self.until(await self.latest(project_id), "rejected")

    async def latest(self, project_id):
        return (await self.get(f"/api/projects/{project_id}"))[1]["current_task"]["task_id"]

    async def test_reject_and_discard_leave_main_alone(self):
        project_id, build = await self.project()
        await self.do(await self.until(build, "awaiting_approval"), "reject")
        doc = await self.until(build, "rejected")
        self.assertEqual((self.refs(), doc["actions"]), ([], []))
        self.assertTidy()
        await self.modify(project_id, task_id=(first := new_id()))
        await self.merged(first)
        main = self.rev("main")
        await self.modify(project_id, task_id=(second := new_id()))
        await self.do(await self.to_review(second), "discard")
        await self.until(second, "discarded")
        self.assertEqual(self.rev("main"), main)
        self.assertEqual(self.refs(), ["refs/heads/main", f"refs/tags/merge/{first}"])
        self.assertTidy()

    async def test_two_fix_rounds_and_the_call_limit(self):
        both = audit(finding(), finding(layer="visual", path="frontend/index.html"))
        self.script["audit"] = [both]
        self.results = [FAILED]
        _, task_id = await self.project()
        doc = await self.to_review(task_id)
        self.assertEqual((doc["calls"], doc["actions"]), (5, ["fix", "discard"]))
        for number, calls, actions in ((1, 8, ["fix", "discard"]), (2, 11, ["discard"])):
            await self.do(doc, "fix")
            doc = await self.task(task_id)
            self.assertEqual((doc["round"], doc["tests"], doc["audit"]), (number, None, None))
            doc = await self.until(task_id, "awaiting_review")
            self.assertEqual((doc["round"], doc["calls"], doc["actions"]), (number, calls, actions))
        prompt = next(p for _, s, p in reversed(self.asked) if s == "compute")
        self.assertIn("fix round 2", prompt)
        self.assertIn('"layer": "compute"', prompt)
        self.assertNotIn('"layer": "visual"', prompt)
        self.assertEqual((await self.act(doc, "merge"))[1]["error"]["code"], "action_not_allowed")

    async def test_a_fix_skips_the_owner_without_findings(self):
        self.script["audit"] = [audit(finding(layer="visual")), audit(finding("minor"))]
        _, task_id = await self.project()
        await self.do(await self.to_review(task_id), "fix")
        doc = await self.until(task_id, "awaiting_review")
        fixes = [(s["step"], s["status"]) for s in doc["steps"] if s["round"] == 1]
        self.assertEqual(fixes[:2], [("compute", "skipped"), ("visual", "completed")])
        self.assertEqual((doc["calls"], doc["actions"]), (7, ["fix", "merge", "discard"]))

    async def test_tests_and_audit_must_both_pass(self):
        self.results = [FAILED]
        self.script["audit"] = [audit()]  # calls failed tests a pass
        _, task_id = await self.project()
        await self.do(await self.until(task_id, "awaiting_approval"), "approve")
        self.assertEqual((await self.until(task_id, "failed"))["error"]["code"], "invalid_output")

    async def test_a_planned_layer_can_be_skipped(self):
        self.script["plan"] = [json.dumps(PLAN | {"visual": None})]
        _, task_id = await self.project()
        doc = await self.merged(task_id)
        self.assertEqual(doc["calls"], 4)
        self.assertEqual([s["status"] for s in doc["steps"] if s["step"] == "visual"], ["skipped"])

    async def test_binary_files_and_modes_are_kept(self):
        project_id, task_id = await self.project()
        await self.merged(task_id)
        repo = self.networks / "Digits"
        (repo / "data.bin").write_bytes(b"\0\xff\n")
        (repo / "model.py").chmod(0o755)
        self.git("Digits", "add", ".")
        self.git("Digits", "-c", "user.name=J", "-c", "user.email=j@x", "commit", "-qm", "mine")
        await self.modify(project_id, task_id=(change := new_id()))
        await self.merged(change)
        self.assertEqual((repo / "data.bin").read_bytes(), b"\0\xff\n")
        self.assertTrue(os.access(repo / "model.py", os.X_OK))
        self.assertIn('{"path": "data.bin", "bytes": 3}', self.asked[-1][2])

    async def test_changes_made_by_hand_stop_the_task(self):
        project_id, task_id = await self.project()
        await self.merged(task_id)
        repo = self.networks / "Digits"

        (repo / "mine.txt").write_text("keep")
        await self.modify(project_id, task_id=(a := new_id()))
        self.assertEqual((await self.until(a, "failed"))["error"]["code"], "repo_changed")
        (repo / "mine.txt").unlink()

        for how in ("untracked", "commit"):
            with self.subTest(how):
                await self.modify(project_id, task_id=(b := new_id()))
                doc = await self.to_review(b)
                main = self.rev("main")
                (repo / "mine.txt").write_text("keep")
                if how == "commit":
                    self.git("Digits", "add", ".")
                    self.git("Digits", "-c", "user.name=J", "-c", "user.email=j@x", "commit",
                             "-qm", "mine")  # fmt: skip
                    main = self.rev("main")
                await self.do(doc, "merge")
                doc = await self.until(b, "failed")
                self.assertEqual(doc["error"]["code"], "repo_changed")
                self.assertEqual((self.rev("main"), (repo / "mine.txt").read_text()), (main, "keep"))
                if how == "untracked":
                    (repo / "mine.txt").unlink()

        self.git("Digits", "switch", "-qc", "elsewhere")
        await self.modify(project_id, task_id=(c := new_id()))
        self.assertEqual((await self.until(c, "failed"))["error"]["code"], "repo_changed")

    async def test_a_path_the_hub_cannot_use_costs_no_call(self):
        project_id, build = await self.project()
        await self.merged(build)
        self.asked.clear()
        (self.networks / "Digits/back\\slash").write_text("x")
        self.git("Digits", "add", "-A")
        self.git("Digits", "-c", "user.name=me", "-c", "user.email=me@localhost",
                 "commit", "-qm", "mine")  # fmt: skip
        await self.modify(project_id, task_id=(change := new_id()))
        doc = await self.until(change, "failed")
        self.assertEqual((doc["error"]["code"], doc["calls"]), ("unsafe_path", 0))
        self.assertEqual(self.asked, [])

    async def test_hooks_and_attributes_of_the_project_do_nothing(self):
        project_id, task_id = await self.project()
        hook = self.networks / "Digits/.git/hooks"
        hook.mkdir(exist_ok=True)
        for name in ("post-merge", "reference-transaction", "post-checkout"):
            (hook / name).write_text(f"#!/bin/sh\ntouch {self.home}/hooked\n")
            (hook / name).chmod(0o755)
        self.script["compute"] = [json.dumps({"files": [
            {"path": ".gitattributes", "text": "* -diff eol=crlf\n"},
            {"path": "model.py", "text": "V = 1\n"}]})]  # fmt: skip
        doc = await self.merged(task_id)
        self.assertIn("+V = 1", doc["diff"])
        self.assertEqual((self.networks / "Digits/model.py").read_bytes(), b"V = 1\n")
        self.assertFalse((self.home / "hooked").exists())


class PauseTest(TaskCase):
    async def test_limit_wait_probe_and_resume(self):
        reset = "2099-01-01T00:00:00Z"
        turned_away = Outcome(code="limit_reached", reset_at=reset)
        self.script["plan"] = [turned_away, turned_away, json.dumps(PLAN)]
        usage = [(True, reset), (False, None), (False, None)]

        async def ask(model):
            return usage.pop(0)

        self.hub.runner.usage = ask
        _, task_id = await self.project()
        doc = await self.until(task_id, "limit_reached")
        self.assertEqual((doc["calls"], doc["actions"]), (0, ["wait", "cancel"]))
        self.assertEqual((doc["error"]["reset_at"], doc["steps"][-1]["status"]), (reset, "waiting"))
        await self.do(doc, "wait")
        doc = await self.until(task_id, "waiting_reset")
        self.assertEqual((doc["error"]["code"], len(self.asked)), ("limit_reached", 1))

        self.due(task_id)  # still used up, so it asks nothing of the model
        for _ in range(200):
            if len(usage) == 2:
                break
            await asyncio.sleep(0.01)
        self.assertEqual((await self.task(task_id))["status"], "waiting_reset")
        self.assertEqual(len(self.asked), 1)

        self.due(task_id)  # free, but the call is turned away again: keep waiting unasked
        for _ in range(200):
            if len(self.asked) == 2:
                break
            await asyncio.sleep(0.01)
        doc = await self.until(task_id, "waiting_reset")
        self.assertEqual(doc["calls"], 0)
        await self.shut()  # the wait survives a restart
        await self.boot()
        self.hub.runner.usage = ask
        self.assertEqual((await self.task(task_id))["status"], "waiting_reset")
        self.due(task_id)
        doc = await self.until(task_id, "awaiting_approval")
        self.assertEqual((doc["calls"], doc["error"]), (2, None))
        self.assertEqual([s["status"] for s in doc["steps"]],
                         ["interrupted", "interrupted", "completed", "completed", "waiting"])  # fmt: skip

    def due(self, task_id):
        doc = self.hub.store.tasks.load(task_id)
        doc["_next_check"] = "2020-01-01T00:00:00Z"
        self.hub.store.tasks.save(doc, "2026-01-01T00:00:00Z", visible=False)
        self.flow.wake()

    async def test_sign_in_waits_for_resume(self):
        self.script["critique"] = [Outcome(code="sign_in_required"), "fine"]
        _, task_id = await self.project()
        doc = await self.until(task_id, "sign_in_required")
        self.assertEqual((doc["calls"], doc["actions"]), (1, ["resume", "cancel"]))
        await self.do(doc, "resume")
        self.assertEqual((await self.until(task_id, "awaiting_approval"))["calls"], 2)

    async def test_a_limit_after_work_began_is_charged(self):
        self.script["plan"] = [Outcome(code="limit_reached", worked=True)]
        _, task_id = await self.project()
        self.assertEqual((await self.until(task_id, "limit_reached"))["calls"], 1)

    async def test_the_last_call(self):
        self.script["audit"] = [Outcome(code="limit_reached", worked=True)]
        _, task_id = await self.project()
        doc = await self.until(task_id, "awaiting_approval")
        inner = self.hub.store.tasks.load(task_id)
        inner["calls"] = 8
        self.hub.store.tasks.save(inner, "2026-01-01T00:00:00Z", visible=False)
        await self.do(doc, "approve")
        doc = await self.until(task_id, "failed")  # no pointless wait is offered
        self.assertEqual((doc["error"]["code"], doc["calls"]), ("call_limit", 11))

        self.script["audit"] = [Outcome(code="limit_reached"), audit()]
        _, task_id = await self.project("Other")
        doc = await self.until(task_id, "awaiting_approval")
        inner = self.hub.store.tasks.load(task_id)
        inner["calls"] = 8
        self.hub.store.tasks.save(inner, "2026-01-01T00:00:00Z", visible=False)
        await self.do(doc, "approve")
        doc = await self.until(task_id, "limit_reached")  # turned away, so one is left
        self.assertEqual(doc["calls"], 10)

    async def test_other_failures_stop_the_task_without_a_retry(self):
        for code in ("timeout", "model_error", "context_limit"):
            self.asked.clear()
            self.script["plan"] = [Outcome(code=code, worked=True)]
            _, task_id = await self.project(f"n-{code}".replace("_", "-"))
            doc = await self.until(task_id, "failed")
            self.assertEqual((doc["error"]["code"], doc["calls"], len(self.asked)), (code, 1, 1))

    async def test_cancel_just_as_a_queued_task_is_picked(self):
        real, versions = self.flow._turn, []

        async def turn(task_id):
            doc = await self.task(task_id)
            if doc["status"] == "queued":
                await self.do(doc, "cancel")
                versions.append((await self.task(task_id))["version"])
            await real(task_id)

        self.flow._turn = turn
        _, task_id = await self.project()
        for _ in range(500):
            if versions:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        doc = await self.task(task_id)
        self.assertEqual((doc["status"], doc["version"]), ("cancelled", versions[0]))
        self.assertEqual((self.refs(), self.asked), ([], []))
        self.assertIsNone(self.hub.store.tasks.load(task_id).get("_journal"))

    async def test_cancelling_a_pause_clears_its_error(self):
        self.script["plan"] = [Outcome(code="limit_reached")]
        _, task_id = await self.project()
        await self.do(await self.until(task_id, "limit_reached"), "cancel")
        self.assertIsNone((await self.until(task_id, "cancelled"))["error"])

    async def test_a_refusal_without_text(self):
        self.script["plan"] = [Outcome(code="model_error", refused=True, worked=True)]
        _, task_id = await self.project()
        doc = await self.until(task_id, "failed")
        self.assertEqual((doc["error"]["code"], doc["error"]["model"]), ("refused", "gpt"))

    async def test_cancel_while_a_model_a_probe_or_tests_run(self):
        ended = []

        async def hang(*_):
            try:
                await asyncio.sleep(60)
            finally:
                ended.append(1)

        self.script["compute"] = [hang]
        project_id, task_id = await self.project()
        await self.do(await self.until(task_id, "awaiting_approval"), "approve")
        for _ in range(200):
            if any(s == "compute" for _, s, _ in self.asked):
                break
            await asyncio.sleep(0.01)
        await self.do(await self.task(task_id), "cancel")
        doc = await self.until(task_id, "cancelled")
        self.assertEqual((ended, self.refs(), doc["steps"][-1]["status"]), ([1], [], "cancelled"))

        self.script = {"plan": [Outcome(code="limit_reached")]}
        self.hub.runner.usage = hang
        await self.modify(project_id, task_id=(second := new_id()))
        await self.do(await self.until(second, "limit_reached"), "wait")
        await self.until(second, "waiting_reset")
        self.due(second)
        await asyncio.sleep(0.05)
        await self.do(await self.task(second), "cancel")
        await self.until(second, "cancelled")
        self.assertEqual(ended, [1, 1])

        self.script = {}
        self.flow.box.run = hang
        await self.modify(project_id, task_id=(third := new_id()))
        await self.do(await self.until(third, "awaiting_approval"), "approve")
        await self.until(third, "tests")
        await asyncio.sleep(0.1)  # until the job itself has begun
        await self.do(await self.task(third), "cancel")
        await self.until(third, "cancelled")
        self.assertEqual(self.refs(), [])
        self.assertTidy()


class RequestTest(TaskCase):
    async def test_queue_order_holder_and_busy(self):
        first, one = await self.project("One")
        await self.until(one, "awaiting_approval")
        second, two = await self.project("Two")
        third, three = await self.project("Three")
        doc = await self.task(two)
        self.assertEqual((doc["status"], doc["step"], doc["actions"]), ("queued", None, ["cancel"]))
        self.assertEqual(doc["waiting_on"],
                         {"project_id": first, "name": "One", "status": "awaiting_approval"})  # fmt: skip
        self.assertError(await self.modify(second), 409, "project_busy")
        self.assertError(await self.archive(second), 409, "project_busy")
        await self.do(await self.task(one), "reject")
        await self.until(one, "rejected")
        doc = await self.until(two, "awaiting_approval")
        self.assertIsNone(doc["waiting_on"])
        waiting = await self.task(three)
        self.assertEqual(waiting["waiting_on"]["project_id"], second)
        self.assertGreater(waiting["version"], 1)
        await self.do(waiting, "cancel")
        self.assertEqual((await self.task(three))["status"], "cancelled")
        self.assertEqual((await self.archive(third))[0], 200)
        self.assertError(await self.get(f"/api/tasks/{three}"), 404, "task_not_found")
        self.assertError(await self.act(waiting, "cancel"), 404, "task_not_found")
        self.assertEqual((await self.archive(third))[0], 200)

    async def test_create_replay_returns_the_original(self):
        body = request("Digits")
        _, original = await self.create(body)
        await self.merged(original["current_task"]["task_id"])
        self.assertEqual(await self.create(body), (201, original))
        self.assertEqual(original["current_task"]["status"], "queued")

    async def test_modify_replay_conflict_and_validation(self):
        project_id, build = await self.project()
        await self.do(await self.until(build, "awaiting_approval"), "reject")
        await self.until(build, "rejected")
        task_id = new_id()
        replies = await asyncio.gather(*(self.modify(project_id, "x", task_id) for _ in range(6)))
        self.assertEqual(sorted(r[0] for r in replies), [200] * 5 + [202])
        self.assertEqual(len({json.dumps(r[1]) for r in replies}), 1)
        self.assertError(await self.modify(project_id, "y", task_id), 409, "task_id_conflict")
        self.assertError(await self.modify(new_id(), "x", task_id), 409, "task_id_conflict")
        self.assertError(await self.modify(project_id, "Read digits", build), 409,
                         "task_id_conflict")  # fmt: skip
        self.assertError(await self.modify(new_id()), 404, "project_not_found")
        path = f"/api/projects/{project_id}/tasks"
        ok = {"task_id": new_id(), "prompt": "x"}
        for bad in ({"extra": 1}, {"prompt": " "}, {"prompt": 1}, {"task_id": "x"}):
            self.assertError(await self.call("POST", path, json=ok | bad), 400, "invalid_request")
        long = ok | {"prompt": "a" * 16_001}
        self.assertError(await self.call("POST", path, json=long), 413, "prompt_too_long")
        self.assertError(await self.call("POST", "/api/projects/x/tasks", json=long), 400,
                         "invalid_request")  # fmt: skip
        self.assertError(await self.get(path), 404, "not_found")
        await self.do(await self.until(task_id, "awaiting_approval"), "reject")
        await self.until(task_id, "rejected")
        await self.archive(project_id)
        self.assertEqual(await self.modify(project_id, "x", task_id),
                         (200, {"task_id": task_id, "version": 1}))  # fmt: skip
        self.assertError(await self.modify(project_id), 404, "project_not_found")

    async def test_decisions_happen_once(self):
        _, task_id = await self.project()
        doc = await self.until(task_id, "awaiting_approval")
        same = new_id()
        replies = await asyncio.gather(
            *(self.act(doc, "approve", same) for _ in range(5)), self.act(doc, "reject")
        )
        self.assertEqual(sorted(r[0] for r in replies), [200] * 4 + [202, 409])
        self.assertEqual(replies[5][1]["error"]["code"], "stale_task")
        self.assertError(await self.act(doc, "reject", same), 409, "action_id_conflict")
        review = await self.until(task_id, "awaiting_review")
        self.assertEqual(sum(s == "compute" for _, s, _ in self.asked), 1)
        self.assertEqual((await self.act(doc, "approve", same))[0], 200)
        self.assertError(await self.act(review, "approve"), 409, "action_not_allowed")
        self.assertError(await self.act(review, "merge", version=999), 409, "stale_task")
        path = f"/api/tasks/{task_id}/actions"
        ok = {"action_id": new_id(), "version": review["version"], "action": "merge"}
        for bad in ({"extra": 1}, {"version": 0}, {"version": True}, {"version": 1.0},
                    {"version": "1"}, {"action": "delete"}, {"action": None},
                    {"action_id": "x"}):  # fmt: skip
            with self.subTest(bad):
                self.assertError(await self.call("POST", path, json=ok | bad), 400, "invalid_request")
        self.assertError(await self.act({**review, "task_id": new_id()}, "merge"), 404,
                         "task_not_found")  # fmt: skip
        self.assertError(await self.get("/api/tasks/x"), 400, "invalid_request")
        self.assertError(await self.call("DELETE", path), 404, "not_found")


class RestartTest(TaskCase):
    """The hub dies just before or just after a Git operation takes effect."""

    async def die_at(self, method, when, act):
        reached, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real = getattr(self.flow.git, method)

        def dying(*args):
            if when == "after":
                real(*args)
            reached.set()
            release.wait(20)
            raise OSError("the hub is gone")

        setattr(self.flow.git, method, dying)
        await act()
        self.assertTrue(await asyncio.to_thread(reached.wait, 10), method)
        stopping = asyncio.create_task(self.shut())
        await asyncio.sleep(0.05)
        release.set()
        await stopping
        await self.boot()

    async def test_every_git_boundary_of_a_build(self):
        await self.every_boundary(True)

    async def test_every_git_boundary_of_a_change(self):
        await self.every_boundary(False)

    async def every_boundary(self, unborn):
        moves = 0
        for method, when, nth in (
            ("prepare", "after", 0), ("move_branch", "before", 0), ("move_branch", "after", 0),
            ("commit", "after", 1), ("move_branch", "before", 1), ("move_branch", "after", 1),
            ("before_merge", "after", 2), ("merge", "before", 2), ("merge", "after", 2),
            ("drop_branch", "after", 2),
        ):  # fmt: skip
            with self.subTest(method=method, when=when, stage=nth, unborn=unborn):
                moves += 1
                name = f"net{moves}"
                self.asked.clear()
                ids = []

                async def create(name=name, ids=ids):
                    ids[:] = await self.project(name)

                if unborn and nth == 0:
                    await self.die_at(method, when, create)
                    task_id = ids[1]
                else:
                    await create()
                    task_id = ids[1]
                    if not unborn:
                        await self.merged(task_id)
                        self.asked.clear()
                        task_id = new_id()

                        async def modify(ids=ids, task_id=task_id):
                            await self.modify(ids[0], task_id=task_id)

                        if nth == 0:
                            await self.die_at(method, when, modify)
                        else:
                            await modify()
                if nth == 1:
                    doc = await self.until(task_id, "awaiting_approval")
                    await self.die_at(method, when, lambda doc=doc: self.do(doc, "approve"))
                    doc = await self.until(task_id, "awaiting_review")
                else:
                    doc = await self.to_review(task_id)
                if nth == 2:
                    await self.die_at(method, when, lambda doc=doc: self.do(doc, "merge"))
                else:
                    await self.do(doc, "merge")
                done = await self.until(task_id, "merged")
                self.assertEqual(self.rev("main", name), done["head"])
                self.assertEqual(self.rev(f"merge/{task_id}", name), done["head"])
                self.assertNotIn(f"refs/heads/task/{task_id}", self.refs(name))
                self.assertTidy(name)
                self.assertEqual((len(self.asked), done["calls"]), (5, 5))
                commits = self.git(name, "rev-list", "--count",
                                   f"{done['base']}..main").stdout  # fmt: skip
                self.assertEqual(int(commits), 2)

    async def test_cancel_cleanup_after_a_restart(self):
        _, task_id = await self.project()
        doc = await self.until(task_id, "awaiting_approval")
        await self.die_at("drop_branch", "before", lambda: self.do(doc, "reject"))
        await self.until(task_id, "rejected")
        self.assertEqual(self.refs(), [])

    async def test_a_cancel_between_a_commit_and_its_record(self):
        _, task_id = await self.project()
        doc = await self.until(task_id, "awaiting_approval")
        reached, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real = self.flow.git.move_branch

        def slow(*args):
            real(*args)
            reached.set()
            release.wait(20)

        self.flow.git.move_branch = slow
        await self.do(doc, "approve")
        await asyncio.to_thread(reached.wait, 10)
        await self.do(await self.task(task_id), "cancel")
        release.set()
        await self.until(task_id, "cancelled")
        self.assertEqual(self.refs(), [])

    async def test_interrupted_model_call_is_charged_and_repeated(self):
        async def hang():
            await asyncio.sleep(60)

        self.script["plan"] = [hang, json.dumps(PLAN)]
        _, task_id = await self.project()
        for _ in range(200):
            if self.asked:
                break
            await asyncio.sleep(0.01)
        await self.shut()
        await self.boot()
        doc = await self.until(task_id, "awaiting_approval")
        self.assertEqual(doc["calls"], 3)
        self.assertEqual([(s["step"], s["status"]) for s in doc["steps"]][:2],
                         [("plan", "interrupted"), ("plan", "completed")])  # fmt: skip

    async def half_merge(self, spoil, text="V = 9\n"):
        """Stop at a merge, let spoil() leave a mess in the checkout, and start again."""
        project_id, build = await self.project()
        await self.merged(build)
        (self.networks / "Digits/tests").mkdir(exist_ok=True)
        self.script["compute"] = [json.dumps({"files": [
            {"path": "model.py", "text": text}, {"path": "new.py", "text": "N = 1\n"}]})]
        await self.modify(project_id, task_id=(change := new_id()))
        doc = await self.to_review(change)

        async def merge():
            await self.do(doc, "merge")

        async def shut_and_spoil(shut=self.shut):
            await shut()
            spoil(self.networks / "Digits", doc["head"])

        with patch.object(self, "shut", shut_and_spoil):
            await self.die_at("merge", "before", merge)
        return change, doc

    async def test_half_finished_checkout_is_completed(self):
        def spoil(repo, head):
            (repo / "model.py").write_text("V = 9\n")
            lock = repo / ".git/index.lock"
            lock.write_text("")
            os.utime(lock, (1, 1))

        change, doc = await self.half_merge(spoil)
        await self.until(change, "merged")
        self.assertEqual(self.rev("main"), doc["head"])
        self.assertEqual((self.networks / "Digits/new.py").read_text(), "N = 1\n")
        self.assertTidy()

    async def test_half_finished_deletion_is_completed(self):
        def spoil(repo, head):  # the index is already new, the files are still old
            subprocess.run(["git", "read-tree", head], cwd=repo, check=True)

        change, doc = await self.half_merge(spoil, text=None)
        await self.until(change, "merged")
        self.assertEqual(self.rev("main"), doc["head"])
        self.assertFalse((self.networks / "Digits/model.py").exists())
        self.assertTidy()

    async def test_your_conflict_is_left_alone(self):
        def spoil(repo, head):
            def git(*args, data=""):
                return subprocess.run(["git", *args], cwd=repo, check=True, input=data,
                                      capture_output=True, text=True).stdout  # fmt: skip

            blob = git("rev-parse", "main:model.py").strip()
            entries = "".join(f"100644 {blob} {n}\tmodel.py\n" for n in (1, 2))
            git("update-index", "--index-info", data=f"0 {'0' * 40}\tmodel.py\n{entries}")

        change, doc = await self.half_merge(spoil, text=None)
        self.assertEqual((await self.until(change, "failed"))["error"]["code"], "repo_changed")
        self.assertNotEqual(self.rev("main"), doc["head"])
        unmerged = self.git("Digits", "ls-files", "-u").stdout
        self.assertEqual(len(unmerged.splitlines()), 2)

    async def test_half_finished_checkout_with_your_changes_is_left_alone(self):
        def spoil(repo, head):
            (repo / "model.py").write_text("V = 9\n")
            (repo / "new.py").write_text("mine")

        change, _ = await self.half_merge(spoil)
        doc = await self.until(change, "failed")
        self.assertEqual(doc["error"]["code"], "repo_changed")
        self.assertEqual((self.networks / "Digits/new.py").read_text(), "mine")
        self.assertNotEqual(self.rev("main"), doc["head"])

    async def test_stage_2_database(self):
        await self.shut()
        path = self.config.data / "hub.db"
        for file in path.parent.glob("hub.db*"):
            file.unlink()
        project_id, task_id = new_id(), new_id()
        old = sqlite3.connect(path)
        old.executescript("""
            CREATE TABLE projects (
                project_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                color TEXT NOT NULL UNIQUE, goal TEXT NOT NULL, metric TEXT NOT NULL,
                direction TEXT NOT NULL CHECK (direction IN ('higher', 'lower')),
                margin REAL NOT NULL, status TEXT NOT NULL CHECK (status IN ('pending', 'ready')),
                archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects,
                type TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL);""")
        at = "2026-12-31T00:00:00Z"
        old.execute("INSERT INTO projects VALUES (?, 'Old', '#B42318', 'g', 'm', 'higher', 0,"
                    " 'ready', 0, ?)", (project_id, at))  # fmt: skip
        old.execute("INSERT INTO tasks VALUES (?, ?, 'build', 'g', 'not_started', ?)",
                    (task_id, project_id, at))  # fmt: skip
        old.commit()
        old.close()
        self.networks.mkdir(exist_ok=True)
        self.git_init(project_id)
        for _ in range(2):
            await self.boot()
            await asyncio.sleep(0.05)
            doc = await self.task(task_id)  # upgrading spends nothing
            self.assertEqual((doc["status"], doc["version"], doc["actions"], self.asked),
                             ("not_started", 1, ["start", "cancel"], []))  # fmt: skip
            await self.shut()
        await self.boot()
        await self.do(await self.task(task_id), "start")
        await self.merged(task_id)

    def git_init(self, project_id):
        repo = self.networks / "Old"
        subprocess.run(["git", "init", "-q", "--template=", "-b", "main", repo], check=True)
        (repo / ".git/ai-hub-project-id").write_text(project_id + "\n")


class CliTest(TaskCase):
    """The real runner, sandbox and test job, with the fake CLI as every model."""

    real_box = True

    async def boot(self):
        self.agent = None
        await super().boot()
        del self.hub.runner.agent

    async def test_modify_from_plan_to_merge(self):
        project_id, build = await self.project()
        doc = await self.merged(build)
        self.assertEqual(doc["tests"]["status"], "passed", doc["tests"])
        self.assertIn("Ran 1 test", doc["tests"]["output"])
        self.assertEqual(doc["critique"], "Fine. See https://example.com/a")
        await self.modify(project_id, "again", change := new_id())
        doc = await self.merged(change)
        self.assertIn("Ran 2 tests", doc["tests"]["output"])
        self.assertEqual(doc["calls"], 5)
        self.assertEqual((self.networks / "Digits/model.py").read_text(), "VALUE = 2\n")
        self.assertTidy()

    async def test_each_role_gets_only_its_tools(self):
        seen = []
        real = self.hub.runner._exec

        async def spy(command, text=""):
            home = command[command.index("--bind") + 1]
            agent = f"{home}/.gemini/config/agents/hub-chat.md"
            seen.append((text.split("\n")[0], command,
                         Path(agent).read_text() if os.path.exists(agent) else ""))  # fmt: skip
            return await real(command, text)

        self.hub.runner._exec = spy
        _, task_id = await self.project()
        await self.to_review(task_id)
        steps = {step: (command, agent) for step, command, agent in seen}
        self.assertIn("tools: [search_web]", steps["Step: critique"][1])
        self.assertIn("tools: []", steps["Step: audit"][1])
        claude = steps["Step: compute"][0]
        self.assertEqual(claude[claude.index("--tools") + 1], "")
        self.assertIn("compute layer", claude[claude.index("--system-prompt") + 1])
        for command, _ in steps.values():
            self.assertNotIn(str(self.networks), " ".join(command))

    async def test_missing_login_pauses(self):
        (self.home / ".codex/auth.json").rename(self.home / "away")
        _, task_id = await self.project()
        doc = await self.until(task_id, "sign_in_required")
        self.assertEqual((doc["calls"], doc["error"]["model"]), (0, "gpt"))
        (self.home / "away").rename(self.home / ".codex/auth.json")
        await self.do(doc, "resume")
        await self.until(task_id, "awaiting_approval")

    async def test_only_git_trouble_is_called_a_repo_error(self):
        def broken(*_, **__):
            raise PermissionError

        for name, target, method, code in (
            ("git", self.flow.git, "run", "repo_error"),
            ("other", self.flow.box, "packages", "internal_error"),
        ):
            with patch.object(target, method, broken):
                _, task_id = await self.project(name)
                self.assertEqual((await self.until(task_id, "failed"))["error"]["code"], code)

    async def test_a_cli_that_cannot_start_is_a_model_error(self):
        real = self.hub.runner._exec

        async def broken(command, text=""):
            if "/opt/cli" in command:
                raise PermissionError
            return await real(command, text)

        self.hub.runner._exec = broken
        _, task_id = await self.project()
        doc = await self.until(task_id, "failed")
        self.assertEqual((doc["error"]["code"], doc["error"]["model"]), ("model_error", "gpt"))

    def test_what_counts_as_work(self):
        from ai_hub.providers import PROVIDERS

        def lines(*events):
            return "\n".join(map(json.dumps, events))

        said = {"type": "assistant", "message": {"model": "claude-x", "content": []}}
        own = {"type": "assistant", "message": {"model": "<synthetic>", "content": []}}
        refusal = {"type": "assistant", "message": {"model": "c", "stop_reason": "refusal"}}
        claude = PROVIDERS["claude"].began
        self.assertEqual(claude(lines(own)), (False, False))
        self.assertEqual(claude(lines(own, said)), (True, False))
        self.assertEqual(claude(lines(refusal)), (True, True))
        self.assertTrue(PROVIDERS["gpt"].began(lines({"type": "item.completed"}))[0])
        self.assertFalse(PROVIDERS["gpt"].began(lines({"type": "turn.failed"}))[0])
        self.assertTrue(PROVIDERS["gemini"].began(lines({"step_update": {"x": 1}}))[0])
        self.assertFalse(PROVIDERS["gemini"].began(lines({"event": "result"}))[0])


class ReplyTest(unittest.TestCase):
    def refuses(self, code, read, *args):
        with self.assertRaises(Stop) as caught:
            read(*args)
        self.assertEqual(caught.exception.code, code, args)

    def test_plan(self):
        text = json.dumps(PLAN)
        for good in (text, f"  {text}\n", f"```json\n{text}\n```", f"```\n{text}\n```"):
            self.assertEqual(agents.read_plan(good), PLAN)
        for bad in (
            "", "hello", "[]", f"Here:\n```json\n{text}\n```", f"{text} done", text[:-1] + ',"api":1}',
            text[:-1] + ',"summary":"twice"}',
            *(json.dumps(PLAN | c) for c in (
                {"summary": " "}, {"summary": None}, {"compute": None, "visual": None},
                {"visual": ""}, {"risks": None}, {"risks": [""]}, {"extra": 1})),
            json.dumps(PLAN | {"summary": "a" * agents.MAX_REPLY}),
        ):  # fmt: skip
            with self.subTest(bad[:60]):
                self.refuses("invalid_output", agents.read_plan, bad)
        self.refuses("refused", agents.read_plan, '{"refused":"no"}')
        self.refuses("invalid_output", agents.read_plan, '{"refused":" "}')

    def test_edits(self):
        have = {"a.py": ("100644", b"old"), "d/b.py": ("100644", b"b"), "x.bin": ("100644", b"\0")}

        def read(*items, layer="compute"):
            reply = json.dumps({"files": [{"path": p, "text": t} for p, t in items]})
            return agents.read_edits(reply, layer, have, agents.OWNER[layer])[0]

        self.assertEqual(read(("a.py", None), ("c/a.py", "")), {"a.py": None, "c/a.py": ""})
        self.assertEqual(read(("a.py", None), ("a.py/x", "1"))["a.py/x"], "1")
        self.assertEqual(read(("Frontend/x", "1"), ("frontends", "1"))["frontends"], "1")
        for path in ("", "/etc/x", "a//b", "a/", "./a", "a/../b", "..", "a\\b", "a\nb", "a\x7f",
                     ".git", ".GIT/config", "d/.Git/x", "frontend", "x.bin", "a" * 256):  # fmt: skip
            with self.subTest(path):
                self.refuses("unsafe_path", read, (path, "1"))
        self.refuses("unsafe_path", read, ("x.bin", None))
        self.refuses("unsafe_path", read, ("n.py", "a\0b"))
        self.refuses("layer_violation", read, ("n.py", "1"), ("frontend/x", "1"))
        for path in ("a.py", "tests/x.py", "Frontend/x", "frontend.txt", "frontendx/y"):
            with self.assertRaises(Stop) as caught:
                read((path, "1"), layer="visual")
            self.assertEqual(caught.exception.code, "layer_violation")
        for items in (
            [("a.py", "old")], [("gone.py", None)], [("n.py", "1"), ("n.py", "2")],
            [("a.py/x", "1")], [("d", "1")], [("p", "1"), ("p/q", "1")], [],
            [("n.py", "\ud800")], [("n.py", 1)], [("n.py", "a" * (agents.MAX_FILE + 1))],
            [(f"n{i}", "a") for i in range(33)], [(f"n{i}", "a" * 60_000) for i in range(3)],
        ):  # fmt: skip
            with self.subTest(str(items)[:60]):
                self.refuses("invalid_output", read, *items)

    def test_crossing(self):
        have = {"a.py": ("100644", b"old"), "frontend/a": ("100644", b"old")}

        def read(reason, *items):
            reply = {"files": [{"path": p, "text": t} for p, t in items], "crossing": reason}
            return agents.read_edits(json.dumps(reply), "compute", have, "gpt")

        inside, outside = ("a.py", "new"), ("frontend/b", "1")
        self.assertEqual(read("é" * 1000, inside, outside)[1:], (["frontend/b"], "é" * 1000))
        self.assertEqual(read("why", ("frontend/a", None))[0], {"frontend/a": None})
        for reason, *items in (
            ("why", inside), ("why",), ("a" * 1001, outside), (" ", outside), (None, outside),
            (1, outside), ("why", inside, ("frontend/a", "old")),
        ):  # fmt: skip
            with self.subTest(str((reason, items))[:60]):
                self.refuses("invalid_output", read, reason, *items)

    def test_audit(self):
        good = [
            audit(), audit(finding("minor")), audit(finding(), finding("minor", "visual")),
            audit(finding(path="gone.py")), audit(finding(layer="visual", path="frontend/a")),
        ]  # fmt: skip
        for reply in good:
            agents.read_audit(reply, False)
        self.refuses("invalid_output", agents.read_audit, audit(finding("minor")), True)
        agents.read_audit(audit(finding()), True)
        for bad in (
            {"verdict": "pass", "findings": [finding()]},
            {"verdict": "block", "findings": []},
            {"verdict": "ok", "findings": []}, {"verdict": "pass"}, {"verdict": "pass", "findings": {}},
            {"verdict": "block", "findings": [finding(path="frontend/a")]},
            {"verdict": "block", "findings": [finding(path="../a")]},
            {"verdict": "block", "findings": [finding() | {"message": ""}]},
            {"verdict": "block", "findings": [finding() | {"layer": "all"}]},
            {"verdict": "block", "findings": ["x"]},
        ):  # fmt: skip
            with self.subTest(str(bad)):
                self.refuses("invalid_output", agents.read_audit, json.dumps(bad), False)

    def test_snapshot_never_leaves_out_text(self):
        text = agents.snapshot({"a": ("100644", b"x"), "b": ("100644", b"\xff")})
        self.assertEqual(json.loads(text), {
            "files": [{"path": "a", "text": "x"}],
            "binary_files_not_editable": [{"path": "b", "bytes": 1}]})  # fmt: skip
        self.refuses("context_limit", agents.snapshot, {"a": ("", b"x" * (agents.MAX_FILE + 1))})
        many = {str(i): ("", b"x" * 60_000) for i in range(5)}
        self.refuses("context_limit", agents.snapshot, many)

    def test_gemini_reset_times(self):
        def limit(*times):
            buckets = [{"id": "gemini-5h", "remaining_fraction": 0, "reset_time": t} for t in times]
            return agy_limit({"command": {"data": {"groups": [{"buckets": buckets}]}}})

        self.assertEqual(limit("2027-01-15T08:00:00Z"), (True, "2027-01-15T08:00:00Z"))
        self.assertEqual(limit("2027-01-15T10:00:00+02:00", "2027-01-15T07:00:00Z"),
                         (True, "2027-01-15T08:00:00Z"))  # fmt: skip
        for bad in ("2027-01-15T08:00:00", "soon", None, 5):
            self.assertEqual(limit(bad), (True, None))

    def test_reset_times(self):
        soon = workflow.later(100)
        self.assertEqual(workflow.Workflow._next(soon), soon)
        for past in (None, "2020-01-01T00:00:00Z"):
            wait = workflow.seconds_until(workflow.Workflow._next(past))
            self.assertAlmostEqual(wait, workflow.CHECK_EVERY, delta=5)
        self.assertGreater(time.time(), 0)
        Store(":memory:").close()
