import asyncio
import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from ai_hub import agents, app, automate, datasets, usage, workflow
from ai_hub.datasets import DataError
from ai_hub.providers import Outcome
from ai_hub.gitwork import RepoError
from ai_hub.testbox import SandboxError
from ai_hub.trainbox import CheckBox

from .base import new_id
from .test_datasets import days, table
from .test_training import CONFIG, TrainingCase
from .test_workflow import FAILED, PASSED, TaskCase, audit, files, finding

SENTINEL = "FINAL-ONLY"


def at(seconds):
    return (datetime.now(UTC) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def known(weekly=10.0, five=10.0, reset=None, status=None):
    return usage.reading({"used_percent": weekly, "reset_at": reset},
                         {"used_percent": five, "reset_at": reset}, status)  # fmt: skip


class AutoCase(TaskCase, TrainingCase):
    """Fake models, boxes and quotas. Everything between them is real."""

    trains = True
    works = True
    hour = 0.0

    async def asyncSetUp(self):
        self.quota = {m: known() for m in ("claude", "gpt", "gemini")}
        self.probes = 0
        self.scores = [0.5]  # one per scoring, the last one repeats
        self.checks = [None]
        self.checked = 0
        for name, value in (("HOUR", self.hour), ("CHECK", 0.2)):
            patched = patch.object(automate, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        await super().asyncSetUp()

    async def boot(self):
        await super().boot()
        hub, case = self.hub, self

        async def refresh(model):
            hub.store.save_usage(model, case.quota[model])

        async def probe():
            case.probes += 1
            hub.store.save_usage("claude", case.quota["claude"])
            return Outcome(text="OK", worked=True)

        async def check(project, data, settings, staging, result, card=None):
            case.checked += 1
            case.card = card
            case.check_data = {k: sorted(p.name for p in v.iterdir()) for k, v in data.items()}
            found = case.checks.pop(0) if len(case.checks) > 1 else case.checks[0]
            if isinstance(found, Exception):
                raise found
            result.code, result.output = found, "check output"

        async def score(source, data, settings, eval_start, weights, result, card=None):
            case.seen = sorted(data)
            result.score = case.scores.pop(0) if len(case.scores) > 1 else case.scores[0]

        hub.runner.refresh, hub.runner.probe = refresh, probe
        hub.runner.signed_in = lambda model: True
        hub.training.check_box.check = check
        hub.training.box.score = score

    async def trainable(self, name="Digits", config=CONFIG, direction="higher"):
        project_id, task_id = await self.project(name)
        await self.do(await self.until(task_id, "awaiting_approval"), "reject")
        await self.until(task_id, "rejected")
        self.asked.clear()
        self.turns.clear()
        self.head = self.commit(name, config)
        self.supply(project_id)
        self.hub.store.db.execute(
            "UPDATE projects SET direction = ?, margin = 0.1 WHERE project_id = ?",
            (direction, project_id),
        )
        return project_id

    async def look(self, project_id, **query):
        status, found = await self.get(f"/api/projects/{project_id}/automation", params=query)
        self.assertEqual(status, 200, found)
        return found

    async def press(self, project_id, action, version=None, action_id=None):
        if version is None:
            version = (await self.look(project_id))["setting"]["version"]
        body = {"action_id": action_id or new_id(), "version": version, "action": action}
        return await self.call("POST", f"/api/projects/{project_id}/automation", json=body)

    async def on(self, project_id):
        status, receipt = await self.press(project_id, "on")
        self.assertEqual(status, 202, receipt)
        return receipt

    async def when(self, project_id, test, why="", seconds=20):
        for _ in range(int(seconds / 0.02)):
            found = await self.look(project_id)
            if test(found):
                return found
            await asyncio.sleep(0.02)
        self.fail(f"{why} {json.dumps(found['setting'])} {json.dumps(found['current'])} "
                  f"{[(c['outcome'], c['error']) for c in found['cycles']]}")  # fmt: skip

    async def cycles(self, project_id, count):
        """Wait for this many finished cycles. Returns them, the oldest first."""
        found = await self.when(project_id, lambda f: len(f["cycles"]) >= count, f"{count} cycles")
        return found["cycles"][::-1][:count]

    async def paused(self, project_id, code):
        return await self.when(
            project_id, lambda f: [p["code"] for p in f["setting"]["pauses"]][:1] == [code], code
        )

    async def off(self, project_id):
        """Turn it off, however its version moves meanwhile."""
        for _ in range(50):
            status, receipt = await self.press(project_id, "off")
            if status == 202:
                break
        self.assertEqual(status, 202, receipt)
        return await self.when(project_id, lambda f: f["setting"]["status"] == "off", "off")

    def log(self, name="Digits"):
        return self.git(name, "log", "--format=%s", "main").stdout.splitlines()

    def prompts(self, step):
        return [text for _, s, text in self.asked if s == step]


class LoopTest(AutoCase):
    async def test_cycles_run_by_themselves_and_a_worse_score_is_undone(self):
        project_id = await self.trainable()
        self.scores = [0.5, 0.55, 0.3, 0.9]
        start = self.head
        await self.on(project_id)
        first, second, third, fourth = await self.cycles(project_id, 4)
        await self.off(project_id)
        self.assertEqual([c["outcome"] for c in (first, second, third, fourth)],
                         ["baseline", "kept", "undone", "kept"])  # fmt: skip
        self.assertEqual([c["number"] for c in (first, second, third, fourth)], [1, 2, 3, 4])
        self.assertEqual((first["base"], first["validation"], first["task_id"]), (start, 0.5, None))
        self.assertEqual((second["comparison"], second["baseline"]["validation"]), ("within_margin", 0.5))
        # The third is compared with the second, which was kept, and the fourth again with it.
        self.assertEqual((third["comparison"], third["baseline"]["validation"]), ("worse", 0.55))
        self.assertEqual((fourth["comparison"], fourth["baseline"]["run_id"]),
                         ("better", second["run_id"]))  # fmt: skip
        self.assertEqual(second["calls"], {"gpt": 2, "gemini": 2, "claude": 1})
        # Main went back by a new commit with the old content, and nothing was rewritten.
        undo = await self.task(third["undo_task_id"])
        self.assertEqual((undo["type"], undo["status"], undo["cycle_id"], undo["automatic"]),
                         ("return", "merged", third["cycle_id"], True))  # fmt: skip
        tree = "{}^{{tree}}".format
        self.assertEqual(self.rev(tree(undo["head"])), self.rev(tree(second["head"])))
        self.assertEqual(self.rev(undo["head"] + "^"), third["head"])
        self.assertEqual(self.rev(undo["tag"]), undo["head"])
        self.assertEqual(fourth["base"], undo["head"])
        self.assertEqual(self.git("Digits", "status", "--porcelain").stdout, "")
        found = await self.look(project_id)
        kinds = {v["task_id"]: v["kind"] for v in found["versions"]["items"]}
        self.assertEqual((kinds[third["undo_task_id"]], kinds[third["task_id"]]), ("undo", "merge"))
        self.assertEqual(found["versions"]["head"], self.rev("main"))
        # The next plan was told, and nobody was asked to approve anything.
        self.assertIn('"outcome": "undone"', self.prompts("plan")[2])
        status, _ = await self.call("POST", f"/api/tasks/{second['task_id']}/actions", json={
            "action_id": new_id(), "version": 1, "action": "discard"})  # fmt: skip
        self.assertEqual(status, 409)

    async def test_lower_is_better_and_exact_margins(self):
        score = {"direction": "lower", "margin": 0.1}
        for direction, before, after, wanted in (
            ("lower", 0.8, 0.9, "within_margin"), ("lower", 0.8, 0.9000001, "worse"),
            ("lower", 0.8, 0.7, "within_margin"), ("lower", 0.8, 0.6, "better"),
            ("higher", 0.8, 0.7, "within_margin"), ("higher", 0.8, 0.69, "worse"),
            ("higher", 0.3, 0.4, "within_margin"), ("higher", 0.3, 0.41, "better"),
        ):  # fmt: skip
            with self.subTest(direction=direction, after=after):
                self.assertEqual(automate.compare(score | {"direction": direction}, before, after), wanted)

    async def test_nothing_of_the_final_month_reaches_a_model_or_the_history(self):
        project_id = await self.trainable()
        folder = self.config.data / "datasets" / project_id
        (folder / "SPY.csv").write_text(table(days("2026-09-01", 121)).replace("2026-12-15,", f"2026-12-15,{SENTINEL}") )
        (folder / f"{SENTINEL}.csv").write_text(table(days("2026-12-01", 20)))
        self.quota["gpt"] = known()
        # A manual run with a final score serves as the baseline.
        run_id = new_id()
        await self.call("POST", f"/api/projects/{project_id}/runs", json={"run_id": run_id})
        for _ in range(500):
            _, run = await self.get(f"/api/runs/{run_id}")
            if run["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.02)
        self.assertEqual(run["status"], "completed", run["error"])
        self.scores = [123.456789]
        await self.call("POST", f"/api/runs/{run_id}/final", json={
            "action_id": new_id(), "version": run["version"]})  # fmt: skip
        for _ in range(500):
            _, run = await self.get(f"/api/runs/{run_id}")
            if run["final"]["status"] == "completed":
                break
            await asyncio.sleep(0.02)
        self.scores = [0.6]
        await self.on(project_id)
        await self.cycles(project_id, 2)
        found = await self.off(project_id)
        self.assertEqual(found["cycles"][-1]["baseline"]["run_id"], run_id)
        session = found["session"]
        await self.call("POST", f"/api/projects/{project_id}/automation/analysis", json={
            "action_id": new_id(), "session_id": session["session_id"], "action": "analyze"})  # fmt: skip
        await self.when(project_id, lambda f: f["session"]["analysis"]["status"] == "completed")
        everything = json.dumps([p for _, _, p in self.asked]) + json.dumps(found["cycles"])
        for secret in (SENTINEL, "123.456789", "2026-12-15", run["data_id"], "final_start", "prior_finals"):
            self.assertNotIn(secret, everything)
        self.assertEqual(self.check_data, {"train": ["SPY.csv"]})

    async def agent(self, model, step, prompt, system=""):
        if step == "report":
            self.asked.append((model, step, prompt))
            return Outcome(text="All was well.", worked=True)
        return await super().agent(model, step, prompt, system)

    async def test_no_cycle_before_the_hour_and_none_beside_your_work(self):
        project_id = await self.trainable()
        other, task_id = await self.project("Other")
        await self.until(task_id, "awaiting_approval")
        await self.on(project_id)
        found = await self.when(project_id, lambda f: f["setting"]["waiting_on"])
        self.assertEqual(found["setting"]["waiting_on"], {
            "project_id": other, "name": "Other", "kind": "task", "status": "awaiting_approval"})  # fmt: skip
        asked = len(self.asked)
        await asyncio.sleep(0.1)
        self.assertEqual((len(self.asked), self.probes, found["current"]), (asked, 0, None))
        with patch.object(automate, "HOUR", 3600):
            await self.do(await self.task(task_id), "reject")
            await self.cycles(project_id, 1)
            found = await self.look(project_id)
            left = datetime.fromisoformat(found["setting"]["next_at"]) - datetime.now(UTC)
            self.assertTrue(3500 < left.total_seconds() <= 3600)
            self.assertEqual((found["setting"]["status"], self.probes), ("waiting", 0))
            # Off and On do not get around the hour.
            await self.off(project_id)
            await self.on(project_id)
            again = await self.look(project_id)
            self.assertEqual(again["setting"]["next_at"], found["setting"]["next_at"])
            await asyncio.sleep(0.1)
            self.assertEqual(len((await self.look(project_id))["cycles"]), 1)

    async def test_new_data_gets_a_new_baseline_and_is_never_compared(self):
        project_id = await self.trainable()
        self.scores = [0.5, 0.9, 0.1, 0.1]
        await self.on(project_id)

        async def change():
            self.supply(project_id, value=2.0)  # while the second cycle is planning
            self.script["plan"] = [json.dumps({"summary": "s", "api": None, "compute": "c", "visual": None, "risks": []})]
            return self.script["plan"][0]

        self.script["plan"] = [change]
        first, second, third = await self.cycles(project_id, 3)
        self.assertEqual((second["comparison"], second["outcome"]), ("changed", "kept"))
        self.assertEqual(first["outcome"], "baseline")
        # The run of the second cycle already used the new data, so the third compares with it.
        self.assertEqual(third["baseline"]["run_id"], second["run_id"])
        self.supply(project_id, value=3.0)
        found = await self.when(
            project_id, lambda f: any(c["outcome"] == "baseline" and c["number"] > 3 for c in f["cycles"]))
        self.assertTrue(found)


class TroubleTest(AutoCase):
    async def start(self, **kwargs):
        """On, with the baseline cycle done."""
        project_id = await self.trainable(**kwargs)
        await self.on(project_id)
        await self.cycles(project_id, 1)
        return project_id

    async def test_a_version_that_cannot_start_training_is_fixed_before_the_merge(self):
        self.checks = ["training_failed", None]
        self.script["audit"] = [audit(finding()), audit()]
        project_id = await self.trainable()
        await self.on(project_id)
        _, cycle = await self.cycles(project_id, 2)
        await self.off(project_id)
        task = await self.task(cycle["task_id"])
        self.assertEqual((cycle["outcome"], task["round"], task["calls"]), ("kept", 1, 7))
        self.assertIn("check output", self.prompts("audit")[0])

    async def test_only_blocking_findings_are_fixed_and_minor_ones_are_carried(self):
        minor = finding("minor", "visual") | {"message": "Small thing."}
        self.script["audit"] = [audit(finding(), minor), audit(minor), audit()]
        project_id = await self.trainable()
        await self.on(project_id)
        _, second, third = await self.cycles(project_id, 3)
        await self.off(project_id)
        # Round 1 asked Claude only: GPT's layer had nothing blocking.
        self.assertEqual(second["calls"], {"gpt": 2, "gemini": 3, "claude": 2})
        self.assertEqual(second["pending"], [minor])
        self.assertIn("Small thing.", self.prompts("plan")[1])
        self.assertEqual(third["pending"], [])

    async def test_blockers_that_stay_discard_the_change_and_three_failures_pause(self):
        self.script["audit"] = [audit(finding())]
        project_id = await self.trainable()
        await self.on(project_id)
        cycles = await self.cycles(project_id, 4)
        self.assertEqual([c["outcome"] for c in cycles[1:]], ["discarded"] * 3)
        self.assertEqual((await self.task(cycles[1]["task_id"]))["round"], 2)
        found = await self.paused(project_id, "repeated_failures")
        asked = len(self.asked)
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.asked), asked)
        self.assertEqual(self.log(), ["x"])
        self.assertEqual(found["setting"]["actions"], ["resume", "off"])
        self.script["audit"] = [audit()]
        self.assertEqual((await self.press(project_id, "resume"))[0], 202)
        self.assertEqual((await self.cycles(project_id, 5))[-1]["outcome"], "kept")

    async def test_training_that_fails_after_the_merge_is_undone(self):
        project_id = await self.start()

        async def fail(result):
            result.code = "training_failed"

        self.acts["train"] = fail
        found = await self.paused(project_id, "repeated_failures")
        cycle = found["cycles"][-2]
        self.assertEqual((cycle["outcome"], cycle["error"]["code"]), ("undone", "training_failed"))
        self.assertEqual(self.rev("main^{tree}"), self.rev(self.head + "^{tree}"))
        self.assertIn("training_failed", self.prompts("plan")[-1])

    async def test_trouble_that_is_not_the_changes_fault_waits_for_resume(self):
        for i, (trouble, code) in enumerate((
            (SandboxError("x"), "sandbox_error"), (DataError("disk_full"), "disk_full"),
            ("sandbox_error", "sandbox_error"), ("disk_full", "disk_full"),
        )):  # fmt: skip
            with self.subTest(code=code, i=i):
                self.checks = [trouble, None]
                project_id = await self.trainable(f"P-{i}")
                await self.on(project_id)
                found = await self.paused(project_id, code)
                task = await self.task(found["current"]["task_id"])
                self.assertEqual((task["status"], task["step"], task["actions"]), ("paused", "tests", []))
                asked = len(self.asked)
                self.assertEqual((await self.press(project_id, "resume"))[0], 202)
                _, cycle = await self.cycles(project_id, 2)
                self.assertEqual((cycle["outcome"], cycle["error"]), ("kept", None))
                self.assertEqual(self.asked[asked][1], "audit")  # nothing was asked again
                await self.off(project_id)

    async def test_missing_data_pauses_before_any_call(self):
        project_id = await self.trainable()
        for file in (self.config.data / "datasets" / project_id).iterdir():
            file.unlink()
        await self.on(project_id)
        found = await self.paused(project_id, "data_missing")
        self.assertEqual((found["cycles"], found["current"], self.asked), ([], None, []))

    async def test_a_failed_baseline_pauses_and_a_stopped_run_too(self):
        async def fail(result):
            result.code = "training_failed"

        self.acts["train"] = fail
        project_id = await self.trainable()
        await self.on(project_id)
        found = await self.paused(project_id, "baseline_failed")
        self.assertEqual([c["outcome"] for c in found["cycles"]], ["failed"])
        begun, hold = asyncio.Event(), asyncio.Event()

        async def wait(result):
            begun.set()
            await hold.wait()

        self.acts["train"] = wait
        await self.press(project_id, "resume")
        await asyncio.wait_for(begun.wait(), 5)
        run_id = (await self.look(project_id))["current"]["run_id"]
        await self.call("POST", f"/api/runs/{run_id}/stop", json={
            "action_id": new_id(), "target": "training"})  # fmt: skip
        found = await self.paused(project_id, "run_stopped")
        self.assertEqual(found["cycles"][0]["outcome"], "stopped")

    async def test_your_own_commit_stops_an_undo_and_is_kept(self):
        project_id = await self.start()
        self.scores = [0.1]
        real = self.hub.workflow.git.restore

        def meddle(*args):
            (self.networks / "Digits/mine.txt").write_text("mine")
            return real(*args)

        self.hub.workflow.git.restore = meddle
        found = await self.paused(project_id, "repo_changed")
        self.assertEqual(found["current"]["phase"], "undo")
        self.assertEqual((self.networks / "Digits/mine.txt").read_text(), "mine")
        self.assertEqual(self.rev("main"), found["current"]["head"])
        self.hub.workflow.git.restore = real
        (self.networks / "Digits/mine.txt").unlink()
        self.assertEqual((await self.press(project_id, "resume"))[0], 202)
        self.assertEqual((await self.cycles(project_id, 2))[1]["outcome"], "undone")


class MinorTest(AutoCase):
    def offer(self, text, path="frontend/index.html", index=0):
        minor = finding("minor", "visual", "frontend/index.html")
        edit = {"finding": index, "files": [{"path": path, "text": text}]}
        return json.dumps(json.loads(audit(minor)) | {"minor_edit": edit})

    async def test_geminis_small_fix_is_tested_merged_and_reviewed_by_the_next_plan(self):
        self.script["audit"] = [self.offer("<p>better</p>\n"), audit()]
        project_id = await self.trainable()
        await self.on(project_id)
        _, second, *_ = await self.cycles(project_id, 4)
        await self.off(project_id)
        task = await self.task(second["task_id"])
        self.assertEqual((second["outcome"], second["pending"], task["calls"]), ("kept", [], 5))
        self.assertEqual(task["tests"]["head"], task["head"])
        self.assertEqual(self.git("Digits", "show", f"{task['head']}:frontend/index.html").stdout,
                         "<p>better</p>\n")  # fmt: skip
        plans = self.prompts("plan")
        self.assertIn("+<p>better</p>", plans[1])
        self.assertNotIn("+<p>better</p>", plans[2])

    async def test_a_small_fix_that_makes_the_project_too_large_is_dropped(self):
        self.script["audit"] = [self.offer("x" * 50_000), audit()]
        project_id = await self.trainable()
        with patch.object(agents, "MAX_SNAPSHOT", 40_000):
            await self.on(project_id)
            _, second = await self.cycles(project_id, 2)
            await self.off(project_id)
        task = await self.task(second["task_id"])
        self.assertEqual((second["outcome"], task["steps"][-3]["error"]["code"]), ("kept", "context_limit"))

    async def test_off_during_the_audit_leaves_the_small_fix_out(self):
        project_id = await self.trainable()

        async def turn_off():
            self.script.pop("audit")
            await self.press(project_id, "off")
            return self.offer("<p>better</p>\n")

        self.script["audit"] = [turn_off]
        await self.on(project_id)
        found = await self.when(project_id, lambda f: f["setting"]["status"] == "off" and f["cycles"])
        task = await self.task(found["cycles"][0]["task_id"])
        self.assertEqual((found["cycles"][0]["outcome"], task["automatic"]), ("handed_off", False))
        checked = self.checked
        await self.do(task, "resume")
        task = await self.until(task["task_id"], "awaiting_review")
        self.assertEqual((task["head"], self.checked), (task["audit"]["head"], checked))
        self.assertNotIn("better", self.git("Digits", "show", f"{task['head']}:frontend/index.html").stdout)

    async def test_a_small_fix_that_fails_is_dropped(self):
        for name, reply, results in (
            ("tests", self.offer("<p>bad</p>\n"), [PASSED, FAILED, PASSED]),
            ("path", self.offer("x\n", "frontend/new.html"), [PASSED]),
            ("layer", self.offer("x\n", "model.py"), [PASSED]),
            ("index", self.offer("x\n", index=7), [PASSED]),
            ("shape", json.dumps(json.loads(audit()) | {"minor_edit": "do it"}), [PASSED]),
        ):  # fmt: skip
            with self.subTest(name=name):
                self.results, self.script["audit"] = results, [reply, audit()]
                project_id = await self.trainable(f"M-{name}")
                await self.on(project_id)
                _, cycle = await self.cycles(project_id, 2)
                await self.off(project_id)
                task = await self.task(cycle["task_id"])
                self.assertEqual((cycle["outcome"], task["tests"]["status"]), ("kept", "passed"))
                self.assertEqual(task["audit"]["head"], task["head"])
                self.assertEqual(len(cycle["pending"]), 0 if name == "shape" else 1)


class QuotaTest(AutoCase):
    async def test_the_cap_pauses_the_chain_until_the_reset(self):
        project_id = await self.trainable()
        await self.on(project_id)
        await self.cycles(project_id, 1)
        reset = at(1.5)

        async def spend():
            self.quota["gemini"] = known(weekly=80.0, reset=reset)
            self.script.pop("critique")
            return "fine"

        self.script["critique"] = [spend]
        found = await self.paused(project_id, "weekly_cap")
        pause = found["setting"]["pauses"][0]
        self.assertEqual((pause["model"], pause["check_at"]), ("gemini", reset))
        self.assertEqual((found["setting"]["status"], found["setting"]["actions"]), ("paused", ["off"]))
        task = await self.task(found["current"]["task_id"])
        self.assertEqual((task["status"], task["step"], task["actions"]), ("paused", "compute", []))
        asked = len(self.asked)
        # The slot is free: your own task goes on above the cap.
        other, task_id = await self.project("Other")
        await self.do(await self.until(task_id, "awaiting_approval"), "reject")
        mine = len(self.asked)
        self.assertGreater(mine, asked)
        self.assertEqual((await self.press(project_id, "resume"))[1]["error"]["code"], "action_not_allowed")
        self.quota["gemini"] = known(weekly=0.0)
        self.assertEqual((await self.look(project_id))["setting"]["status"], "paused")
        _, cycle = await self.cycles(project_id, 2)
        self.assertGreaterEqual(datetime.now(UTC), datetime.fromisoformat(reset))
        self.assertEqual(cycle["outcome"], "kept")
        self.assertEqual(self.asked[mine][1], "compute")  # plan and critique were not repeated

    async def test_a_used_up_limit_resumes_the_same_step_without_another_model(self):
        project_id = await self.trainable()
        await self.on(project_id)
        await self.cycles(project_id, 1)
        reset = at(1)
        self.script[("claude", "compute")] = [
            Outcome(code="limit_reached", reset_at=reset), files(model__py="V = 9\n")]  # fmt: skip
        found = await self.paused(project_id, "limit_reached")
        self.assertEqual(found["setting"]["pauses"][0]["check_at"], reset)
        _, cycle = await self.cycles(project_id, 2)
        self.assertEqual((cycle["outcome"], cycle["calls"]["claude"]), ("kept", 1))
        writers = [m for m, s, _ in self.asked if s == "compute"][:2]
        self.assertEqual(writers, ["claude", "claude"])

    async def test_unknown_usage_overage_and_sign_in(self):
        self.quota["gpt"] = usage.reading(None, None)
        project_id = await self.trainable()
        await self.on(project_id)
        await self.paused(project_id, "usage_unknown")
        self.assertEqual((self.asked, self.probes), ([], 0))  # Claude is not asked in vain
        self.quota["gpt"] = known()
        self.quota["claude"] = known(status="overage")
        found = await self.paused(project_id, "overage")
        self.assertEqual((self.asked, found["setting"]["actions"]), ([], ["resume", "off"]))
        probes = self.probes
        await asyncio.sleep(0.4)
        self.assertEqual(self.probes, probes)
        self.quota["claude"] = known()
        self.quota["gemini"] = usage.reading(None, None, "sign_in_required")
        await self.press(project_id, "resume")
        await self.paused(project_id, "sign_in_required")
        self.quota["gemini"] = known()
        await self.press(project_id, "resume")
        self.assertEqual((await self.cycles(project_id, 2))[1]["outcome"], "kept")
        self.assertEqual((await self.off(project_id))["session"]["probes"], self.probes)

    async def test_a_window_that_was_not_renewed_at_its_reset_still_counts(self):
        self.quota["gemini"] = known(weekly=85.0, reset=at(-5))
        project_id = await self.trainable()
        await self.on(project_id)
        await self.paused(project_id, "weekly_cap")
        await asyncio.sleep(0.5)  # over two more checks
        await self.paused(project_id, "weekly_cap")
        self.assertEqual((self.asked, self.probes), ([], 0))
        self.quota["gemini"] = known()
        self.assertEqual((await self.cycles(project_id, 2))[1]["outcome"], "kept")

    async def test_claude_is_not_asked_when_its_saved_reading_forbids_it(self):
        project_id = await self.trainable()
        save = self.hub.store.save_usage
        save("claude", known(weekly=85.0, reset=at(3600)))
        await self.on(project_id)
        await self.paused(project_id, "weekly_cap")
        await self.off(project_id)
        save("claude", known(status="overage"))
        for _ in range(2):  # Off does not clear it
            await self.on(project_id)
            await self.paused(project_id, "overage")
            save("claude", usage.reading(None, None))  # a call without figures proves nothing
            await self.off(project_id)
        self.assertEqual((self.asked, self.probes), ([], 0))
        await self.on(project_id)
        await self.paused(project_id, "overage")
        await self.press(project_id, "resume")
        self.assertEqual((await self.cycles(project_id, 2))[-1]["outcome"], "kept")
        self.assertGreaterEqual(self.probes, 1)

    async def test_a_limit_is_looked_at_again_right_at_its_reset(self):
        project_id = await self.trainable()
        full = usage.reading({"used_percent": 20.0, "reset_at": at(3600)},
                             {"used_percent": 100.0, "reset_at": (reset := at(1))})  # fmt: skip
        with patch.object(automate, "CHECK", 1800):
            self.hub.store.save_usage("claude", full)
            await self.on(project_id)
            found = await self.paused(project_id, "limit_reached")
            self.assertEqual(found["setting"]["pauses"][0]["check_at"], reset)
            self.assertEqual((await self.cycles(project_id, 2))[1]["outcome"], "kept")
            await self.off(project_id)
            # Turned away without any figures, but with a time.
            self.hub.store.db.execute("DELETE FROM usage")
            self.hub.store.save_usage("claude", usage.reading(None, None, "limit_reached"))
            self.assertEqual(self.hub.automate._limits("claude", reset), [("limit_reached", "claude", reset)])

    def test_readings(self):
        codex = usage.codex({
            "primary": {"usedPercent": 32, "windowDurationMins": 300, "resetsAt": 1798747824},
            "secondary": {"usedPercent": 12, "windowDurationMins": 10080, "resetsAt": 1799250236}})  # fmt: skip
        self.assertEqual((codex["weekly"]["used_percent"], codex["five_hour"]["used_percent"]), (12, 32))
        bucket = {"id": "gemini-weekly", "remaining_fraction": 0.75, "reset_time": "2027-01-06T16:27:28Z"}
        found = usage.agy({"command": {"data": {"groups": [{"buckets": [bucket]}]}}})
        self.assertEqual(found["weekly"], {"used_percent": 25.0, "reset_at": "2027-01-06T16:27:28Z"})
        info = {"status": "allowed", "overageStatus": "allowed", "isUsingOverage": False,
                "unifiedWindows": {"five_hour": {"utilization": 0.27, "resetsAt": 1798746000},
                                   "seven_day": {"utilization": 0.14, "resetsAt": 1798819200}}}  # fmt: skip
        event = {"type": "rate_limit_event", "rate_limit_info": info}
        self.assertEqual(usage.claude([event])["status"], "known")
        self.assertAlmostEqual(usage.claude([event])["weekly"]["used_percent"], 14)
        self.assertIsNone(usage.claude([{"type": "result"}]))
        for change, status in (({"isUsingOverage": True}, "overage"), ({"status": "rejected"}, "limit_reached"),
                               ({"unifiedWindows": None}, "unknown")):  # fmt: skip
            self.assertEqual(usage.claude([event | {"rate_limit_info": info | change}])["status"], status)
        for bad in (None, "12", True, float("nan"), -1):
            self.assertIsNone(usage.window(bad, None))


class OffTest(AutoCase):
    async def test_off_during_a_step_leaves_the_task_to_you(self):
        begun, go = asyncio.Event(), asyncio.Event()

        async def slow():
            begun.set()
            await go.wait()
            return files(model__py="V = 5\n")

        project_id = await self.trainable()
        self.script["compute"] = [slow]
        await self.on(project_id)
        await asyncio.wait_for(begun.wait(), 10)
        status, _ = await self.press(project_id, "off")
        self.assertEqual(status, 202)
        self.assertEqual((await self.look(project_id))["setting"]["status"], "stopping")
        go.set()
        found = await self.when(project_id, lambda f: f["setting"]["status"] == "off")
        cycle = found["cycles"][0]
        self.assertEqual(cycle["outcome"], "handed_off")
        task = await self.task(cycle["task_id"])
        # The answer that was under way was committed, and nothing after it was asked.
        self.assertEqual((task["status"], task["step"], task["automatic"], task["actions"]),
                         ("paused", "visual", False, ["resume", "cancel"]))  # fmt: skip
        self.assertEqual(self.asked[-1][1], "compute")
        await self.do(task, "resume")
        task = await self.until(cycle["task_id"], "awaiting_review")
        self.assertIn("merge", task["actions"])
        await self.do(task, "merge")
        await self.until(cycle["task_id"], "merged")
        self.assertEqual(found["session"]["analysis"]["actions"], ["analyze", "decline"])

    async def test_cancelling_a_handed_over_task_cleans_up(self):
        project_id = await self.trainable()
        await self.on(project_id)
        await self.cycles(project_id, 1)
        self.checks = [SandboxError("x")]
        found = await self.paused(project_id, "sandbox_error")
        found = await self.off(project_id)
        task = await self.task(found["cycles"][0]["task_id"])
        self.assertEqual((task["status"], task["actions"]), ("paused", ["resume", "cancel"]))
        # Another project waits for you in the slot, which must not hold up the cleanup.
        _, other = await self.project("Other")
        await self.until(other, "awaiting_approval")
        await self.do(task, "resume")
        await self.do(await self.task(task["task_id"]), "cancel")
        await self.until(task["task_id"], "cancelled")
        self.assertEqual(self.rev(f"refs/heads/task/{task['task_id']}"), "")
        self.assertEqual(self.rev("main"), self.head)

    async def test_off_during_training_keeps_the_run_and_does_not_undo(self):
        begun, go = asyncio.Event(), asyncio.Event()
        project_id = await self.trainable()
        self.scores = [0.5, 0.1]
        await self.on(project_id)
        await self.cycles(project_id, 1)

        async def wait(result):
            begun.set()
            await go.wait()

        self.acts["train"] = wait
        await asyncio.wait_for(begun.wait(), 10)
        await self.press(project_id, "off")
        go.set()
        found = await self.when(project_id, lambda f: f["setting"]["status"] == "off")
        cycle = found["cycles"][0]
        self.assertEqual((cycle["outcome"], cycle["validation"], cycle["undo_task_id"]), ("stopped", 0.1, None))
        self.assertEqual(self.rev("main"), cycle["head"])

    async def test_off_at_once_and_replays(self):
        project_id = await self.trainable()
        _, other = await self.project("Other")
        await self.until(other, "awaiting_approval")
        version, first = (await self.look(project_id))["setting"]["version"], new_id()
        status, receipt = await self.press(project_id, "on", version, first)
        self.assertEqual(status, 202)
        self.assertEqual(await self.press(project_id, "on", version, first), (200, receipt))
        status, body = await self.press(project_id, "off", version, first)
        self.assertEqual((status, body["error"]["code"]), (409, "action_id_conflict"))
        found = await self.off(project_id)
        self.assertEqual((found["session"]["cycles"], found["session"]["analysis"]["status"]), (0, "offered"))
        self.assertIsInstance(found["session"]["elapsed_seconds"], int)

    async def test_the_report(self):
        project_id = await self.trainable()
        await self.on(project_id)
        await self.cycles(project_id, 2)
        found = await self.off(project_id)
        session_id = found["session"]["session_id"]

        async def ask(action, action_id=None):
            return await self.call("POST", f"/api/projects/{project_id}/automation/analysis", json={
                "action_id": action_id or new_id(), "session_id": session_id, "action": action})  # fmt: skip

        self.script["report"] = ["It went well."]
        self.assertEqual((await ask("decline"))[0], 202)
        self.assertEqual((await self.look(project_id))["session"]["analysis"]["actions"], ["analyze"])
        action = new_id()
        self.assertEqual((await ask("analyze", action))[0], 202)
        self.assertEqual((await ask("analyze", action))[0], 200)
        found = await self.when(project_id, lambda f: f["session"]["analysis"]["status"] == "completed")
        self.assertEqual(found["session"]["analysis"]["text"], "It went well.")
        self.assertEqual(len(self.prompts("report")), 1)
        self.assertEqual((await ask("analyze"))[1]["error"]["code"], "action_not_allowed")


class RestartTest(AutoCase):
    async def test_a_restart_in_every_phase_goes_on_with_the_same_ids(self):
        project_id = await self.trainable()
        self.scores = [0.5, 0.1, 0.5]
        begun, hold = asyncio.Event(), asyncio.Event()

        async def hang(*_):
            begun.set()
            await hold.wait()

        async def again():
            await self.shut()
            await self.boot()

        self.acts["train"] = hang
        await self.on(project_id)
        await asyncio.wait_for(begun.wait(), 10)
        before = (await self.look(project_id))["current"]
        self.acts = {}
        await again()  # during the baseline run
        first, = await self.cycles(project_id, 1)
        self.assertEqual((first["cycle_id"], first["run_id"], first["outcome"]),
                         (before["cycle_id"], before["run_id"], "baseline"))  # fmt: skip
        begun.clear()
        self.script["compute"] = [hang, files(model__py="V = 7\n")]
        await asyncio.wait_for(begun.wait(), 10)
        before = (await self.look(project_id))["current"]
        await again()  # during a model call
        begun.clear()
        real = automate.Automate._undo

        def undo(auto, cycle):
            real(auto, cycle)
            begun.set()

        with patch.object(automate.Automate, "_undo", undo):
            await asyncio.wait_for(begun.wait(), 15)
        await again()  # with the undo just saved
        _, second = await self.cycles(project_id, 2)
        self.assertEqual((second["cycle_id"], second["task_id"], second["outcome"]),
                         (before["cycle_id"], before["task_id"], "undone"))  # fmt: skip
        self.assertEqual(self.log()[0], f"Undo merge/{second['task_id']}")
        self.assertEqual(self.log().count(f"Undo merge/{second['task_id']}"), 1)
        steps = [s["step"] for s in (await self.task(second["task_id"]))["steps"]]
        self.assertEqual((steps.count("plan"), steps.count("critique")), (1, 1))
        self.assertEqual(second["calls"]["claude"], 2)  # the call cut off counts too
        await self.off(project_id)

    async def test_a_restart_keeps_the_setting_the_pause_and_closes_a_report(self):
        project_id = await self.trainable()
        await self.on(project_id)
        await self.cycles(project_id, 1)
        reset = at(3600)
        self.quota["claude"] = known(weekly=81.0, reset=reset)
        await self.when(project_id, lambda f: f["setting"]["status"] == "running" or f["setting"]["pauses"])
        self.hub.store.db.execute("DELETE FROM usage WHERE model = 'claude'")
        found = await self.paused(project_id, "weekly_cap")
        await self.shut()
        await self.boot()
        again = await self.look(project_id)
        self.assertEqual(again["setting"]["pauses"], found["setting"]["pauses"])
        self.assertEqual(again["setting"]["status"], "paused")
        await self.off(project_id)
        begun = asyncio.Event()

        async def hang():
            begun.set()
            await asyncio.sleep(60)

        self.script["report"] = [hang]
        session_id = again["session"]["session_id"]
        await self.call("POST", f"/api/projects/{project_id}/automation/analysis", json={
            "action_id": new_id(), "session_id": session_id, "action": "analyze"})  # fmt: skip
        await asyncio.wait_for(begun.wait(), 5)
        await self.shut()
        await self.boot()
        analysis = (await self.look(project_id))["session"]["analysis"]
        self.assertEqual((analysis["status"], analysis["error"]["code"]), ("failed", "interrupted"))


class ReturnTest(AutoCase):
    async def go(self, project_id, head, task_id, action_id=None):
        return await self.call("POST", f"/api/projects/{project_id}/return", json={
            "action_id": action_id or new_id(), "head": head, "task_id": task_id})  # fmt: skip

    async def test_return_to_an_earlier_version(self):
        project_id, first = await self.project()
        old = await self.merged(first)
        _, receipt = await self.modify(project_id)
        new = await self.merged(receipt["task_id"])
        # Someone else's waiting task does not hold it up.
        _, other = await self.project("Other")
        await self.until(other, "awaiting_approval")
        for head, task, code in (
            (old["head"], first, "stale_head"), (new["head"], new_id(), "version_not_found"),
            (new["head"], receipt["task_id"], "no_change"),
        ):  # fmt: skip
            status, body = await self.go(project_id, head, task)
            self.assertEqual(body["error"]["code"], code)
        action = new_id()
        status, back = await self.go(project_id, new["head"], first, action)
        self.assertEqual(status, 202, back)
        done = await self.until(back["task_id"], "merged")
        self.assertEqual(await self.go(project_id, new["head"], first, action), (200, back))
        self.assertEqual((done["type"], done["calls"], done["actions"]), ("return", 0, []))
        self.assertEqual(self.rev("main^{tree}"), self.rev(old["head"] + "^{tree}"))
        self.assertEqual(self.rev("main^"), new["head"])
        found = await self.look(project_id)
        self.assertEqual([v["kind"] for v in found["versions"]["items"]], ["return", "merge", "merge"])
        (self.networks / "Digits/mine.txt").write_text("mine")
        _, body = await self.go(project_id, done["head"], receipt["task_id"])
        self.assertEqual(body["error"]["code"], "repo_changed")

    async def test_reservation_and_request_errors(self):
        project_id = await self.trainable()
        other = await self.trainable("Other")
        with patch.object(automate, "HOUR", 3600):
            await self.on(project_id)
            await self.cycles(project_id, 1)
        run_id = (await self.look(project_id))["cycles"][0]["run_id"]
        _, run = await self.get(f"/api/runs/{run_id}")
        path = f"/api/projects/{project_id}"
        for where, body, code in (
            (f"{path}/tasks", {"task_id": new_id(), "prompt": "x"}, "project_busy"),
            (f"{path}/archive", {}, "project_busy"),
            (f"{path}/runs", {"run_id": new_id()}, "automation_busy"),
            (f"/api/runs/{run_id}/final", {"action_id": new_id(), "version": run["version"]}, "automation_busy"),
            (f"{path}/return", {"action_id": new_id(), "head": "a" * 40, "task_id": new_id()}, "version_not_found"),
        ):  # fmt: skip
            status, found = await self.call("POST", where, json=body)
            self.assertEqual(found["error"]["code"], code, where)
        version = (await self.look(project_id))["setting"]["version"]
        for target, change, code in (
            (project_id, {"version": version + 1}, "stale_automation"), (project_id, {"action": "resume"}, "action_not_allowed"),
            (other, {}, "automation_busy"), (new_id(), {}, "project_not_found"), (project_id, {"version": 0}, "invalid_request"),
            (project_id, {"action": "toggle"}, "invalid_request"), (project_id, {"version": True}, "invalid_request"),
        ):  # fmt: skip
            body = {"action_id": new_id(), "version": version, "action": "off"} | change
            status, found = await self.call("POST", f"/api/projects/{target}/automation", json=body)
            self.assertEqual(found["error"]["code"], code, change)
        seen = (await self.look(other))["setting"]
        self.assertEqual((seen["owner"]["name"], seen["actions"], seen["reason"]["code"]),
                         ("Digits", [], "automation_busy"))  # fmt: skip
        status, found = await self.get(f"{path}/automation", params={"before": new_id()})
        self.assertEqual(found["error"]["code"], "cycle_not_found")

    async def test_return_waits_for_that_projects_own_work_while_another_is_automated(self):
        project_id = await self.trainable()
        other, first = await self.project("Other")
        merged = await self.merged(first)
        _, change = await self.modify(other)
        await self.until(change["task_id"], "awaiting_approval")
        await self.on(project_id)
        _, body = await self.go(other, merged["head"], first)
        self.assertEqual(body["error"]["code"], "project_busy")
        await self.off(project_id)

    async def test_only_a_return_that_happened_forgets_open_findings(self):
        project_id, first = await self.project()
        await self.merged(first)
        _, receipt = await self.modify(project_id)
        new = await self.merged(receipt["task_id"])
        cycles = self.hub.store.cycles
        with self.hub.store.db:
            cycles.save_memory(project_id, cycles.memory(project_id) | {"pending": ["open"]})
        with patch.object(self.hub.workflow.git, "restore", side_effect=RepoError()):
            _, back = await self.go(project_id, new["head"], first)
            await self.until(back["task_id"], "failed")
        self.assertEqual(cycles.memory(project_id)["pending"], ["open"])
        _, back = await self.go(project_id, new["head"], first)
        await self.until(back["task_id"], "merged")
        self.assertEqual(cycles.memory(project_id)["pending"], [])

    async def test_no_worker_starts_before_old_jobs_are_gone(self):
        await self.shut()
        real, tries = CheckBox.sweep, []

        def sweep(box):
            tries.append(1)
            if len(tries) == 1:
                raise SandboxError("systemd does not answer")
            real(box)

        with patch.object(CheckBox, "sweep", sweep), patch.object(app, "RETRY", 0.5):
            await self.boot()
            await asyncio.sleep(0.3)
            self.assertEqual((tries, self.hub.workflow.worker, self.hub.automate.workers), ([1], None, []))
            await asyncio.sleep(1)
        self.assertEqual((len(tries), len(self.hub.automate.workers)), (2, 2))

    async def test_a_project_without_training_cannot_be_automated(self):
        project_id, task_id = await self.project()
        self.assertEqual((await self.look(project_id))["setting"]["reason"]["code"], "project_busy")
        await self.merged(task_id)
        found = (await self.look(project_id))["setting"]
        self.assertEqual((found["reason"]["code"], found["actions"]), ("training_missing", []))
        self.assertEqual((await self.press(project_id, "on"))[1]["error"]["code"], "training_missing")


if __name__ == "__main__":
    unittest.main()
