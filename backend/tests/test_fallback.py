"""Stage 4: the next model takes over a failed edit, and edits outside a layer need two votes."""

import asyncio
import json
import sqlite3
from unittest.mock import patch

from ai_hub import agents
from ai_hub.agents import Stop
from ai_hub.gitwork import RepoError
from ai_hub.providers import Outcome

from .base import new_id
from .test_workflow import FAILED, PLAN, TaskCase, audit, files, finding

YES = '{"vote":"yes","reason":"needed"}'
NO = '{"vote":"no","reason":"not needed"}'
REFUSED = '{"refused":"Cannot make this edit."}'


def crossing(reason="the chart reads it", **named):
    return json.dumps(json.loads(files(**named)) | {"crossing": reason})


BOTH = crossing(model__py="V = 7\n", frontend_S_chart__js="7\n")


class Case(TaskCase):
    async def run_to(self, *wanted, name="Digits"):
        """Approve the plan of a new project and wait."""
        self.asked.clear()
        self.turns.clear()
        _, task_id = await self.project(name)
        await self.do(await self.until(task_id, "awaiting_approval"), "approve")
        return await self.until(task_id, *wanted)

    def tries(self, doc, *steps):
        return [(s["step"], s["model"], s["status"], (s["error"] or {}).get("code"))
                for s in doc["steps"] if s["step"] in (steps or ("compute", "visual", "vote"))]  # fmt: skip

    def callers(self, *steps):
        return [m for m, s, _ in self.asked if s in (steps or ("compute", "visual", "vote"))]

    def logged(self, kind):
        rows = self.hub.store.db.execute("SELECT data FROM task_log WHERE kind = ?", (kind,))
        return [json.loads(r[0]) for r in rows]

    def payloads(self):
        return self.hub.store.db.execute("SELECT count(*) FROM payloads").fetchone()[0]


class FallbackTest(Case):
    async def test_a_refusal_moves_on_from_the_clean_commit(self):
        self.script["claude", "compute"] = [REFUSED]
        doc = await self.run_to("awaiting_review")
        self.assertEqual(self.tries(doc), [
            ("compute", "claude", "failed", "refused"), ("compute", "gpt", "completed", None),
            ("visual", "gpt", "completed", None)])  # fmt: skip
        first, second = [p for _, s, p in self.asked if s == "compute"]
        self.assertEqual(first, second)  # the same request, unchanged
        failed, done = [s for s in doc["steps"] if s["step"] == "compute"]
        self.assertEqual((failed["head"], failed["error"]["message"]),
                         (doc["base"], "Cannot make this edit."))  # fmt: skip
        parent = self.git("Digits", "rev-parse", done["head"] + "^").stdout.strip()
        self.assertEqual(parent, doc["base"])
        self.assertEqual((doc["calls"], doc["call_limit"]), (6, 12))
        self.assertEqual(self.callers("audit"), ["gemini"])
        self.assertEqual(self.payloads(), 0)
        await self.do(doc, "merge")
        await self.until(doc["task_id"], "merged")
        self.assertTidy()

    async def test_every_kind_of_failed_edit_moves_on(self):
        big = json.dumps({"files": [
            {"path": f"f{i}.txt", "text": str(i) * 60_000} for i in range(2)]})  # fmt: skip
        grown = agents.MAX_SNAPSHOT
        for number, (reply, code) in enumerate((
            (Outcome(code="timeout", worked=True), "timeout"),
            (Outcome(code="model_error"), "model_error"),
            (Outcome(code="context_limit"), "context_limit"),
            (Outcome(text="", refused=True, worked=True), "refused"),
            ("prose", "invalid_output"), (files(frontend_S_a="x"), "layer_violation"),
            (files(___S_up="x"), "unsafe_path"), (big, "context_limit"),
        )):  # fmt: skip
            with self.subTest(code=code, number=number):
                self.script = {("claude", "compute"): [reply]}
                with patch.object(agents, "MAX_SNAPSHOT", 100_000 if reply is big else grown):
                    doc = await self.run_to("awaiting_review", name=f"net{number}")
                self.assertEqual(self.tries(doc, "compute"), [
                    ("compute", "claude", "failed", code), ("compute", "gpt", "completed", None)])  # fmt: skip
                await self.do(doc, "discard")
                await self.until(doc["task_id"], "discarded")

    async def test_all_three_fail(self):
        self.script["visual"] = [REFUSED, "prose", Outcome(code="timeout", worked=True)]
        doc = await self.run_to("failed")
        self.assertEqual(self.tries(doc, "visual"), [
            ("visual", "gpt", "failed", "refused"), ("visual", "claude", "failed", "invalid_output"),
            ("visual", "gemini", "failed", "timeout")])  # fmt: skip
        self.assertEqual((doc["error"]["code"], doc["error"]["model"], doc["step"]),
                         ("all_writers_failed", None, "visual"))  # fmt: skip
        self.assertEqual((doc["calls"], doc["call_limit"]), (6, 13))
        self.assertIn("+V = 1", doc["diff"])  # the accepted compute work is kept
        self.assertEqual(self.rev(f"task/{doc['task_id']}"), doc["head"])
        self.assertEqual((self.rev("main"), self.payloads()), ("", 0))

    async def test_gemini_never_audits_its_own_work(self):
        self.script |= {("claude", "compute"): [REFUSED], ("gpt", "compute"): [REFUSED],
                        "audit": [audit(finding("minor", "visual")), audit()]}  # fmt: skip
        doc = await self.run_to("awaiting_review")
        self.assertEqual(self.tries(doc, "compute")[-1], ("compute", "gemini", "completed", None))
        await self.do(doc, "fix")
        doc = await self.until(doc["task_id"], "awaiting_review")
        self.assertEqual(self.callers("audit"), ["claude", "claude"])  # later rounds too
        self.assertEqual([s["model"] for s in doc["steps"] if s["step"] == "audit"], ["claude"] * 2)

    async def test_an_audit_has_no_replacement(self):
        self.script |= {("claude", "compute"): [REFUSED], ("gpt", "compute"): [REFUSED],
                        "audit": ["prose"]}  # fmt: skip
        doc = await self.run_to("failed")
        self.assertEqual((doc["error"]["code"], doc["error"]["model"]), ("invalid_output", "claude"))

    async def test_a_fix_round_starts_with_the_owner_again(self):
        self.results = [FAILED]
        self.script |= {("claude", "compute"): [REFUSED, files(model__py="V = 5\n")],
                        "audit": [audit(finding())]}  # fmt: skip
        doc = await self.run_to("awaiting_review")
        await self.do(doc, "fix")
        await self.until(doc["task_id"], "awaiting_review")
        self.assertEqual(self.callers("compute"), ["claude", "gpt", "claude"])

    async def test_a_limit_pauses_and_never_hands_over(self):
        self.script |= {("claude", "compute"): [REFUSED],
                        ("gpt", "compute"): [Outcome(code="sign_in_required"), files(m__py="1\n")]}  # fmt: skip
        doc = await self.run_to("sign_in_required")
        self.assertEqual((doc["error"]["model"], doc["call_limit"], doc["calls"]), ("gpt", 12, 3))
        await self.do(doc, "resume")
        doc = await self.until(doc["task_id"], "awaiting_review")
        self.assertEqual(self.callers("compute"), ["claude", "gpt", "gpt"])
        self.assertEqual((doc["call_limit"], doc["calls"]), (12, 6))
        texts = {p for _, s, p in self.asked if s == "compute"}
        self.assertEqual(len(texts), 1)

    async def test_changes_by_hand_stop_the_handover(self):
        async def edited():
            (self.networks / "Digits/mine.txt").write_text("keep")
            return REFUSED

        self.script["claude", "compute"] = [edited]
        doc = await self.run_to("failed")
        self.assertEqual(doc["error"]["code"], "repo_changed")
        self.assertEqual(self.tries(doc)[0], ("compute", "claude", "failed", "refused"))
        self.assertEqual(self.callers("compute"), ["claude"])
        self.assertEqual((self.networks / "Digits/mine.txt").read_text(), "keep")

    async def test_a_broken_sandbox_is_nobodys_failure(self):
        self.script["compute"] = [Outcome(code="sandbox_error")]
        doc = await self.run_to("failed")
        self.assertEqual((doc["error"]["code"], doc["error"]["model"]), ("sandbox_error", None))
        self.assertEqual(self.callers("compute"), ["claude"])


class CrossingTest(Case):
    async def test_two_yes_votes_allow_that_edit(self):
        self.script |= {"compute": [BOTH], "visual": ['{"files":[]}']}
        doc = await self.run_to("awaiting_review")
        self.assertEqual(self.tries(doc), [
            ("compute", "claude", "completed", None), ("vote", "gpt", "completed", None),
            ("vote", "gemini", "completed", None), ("visual", "gpt", "completed", None)])  # fmt: skip
        writer = next(s for s in doc["steps"] if s["step"] == "compute")
        self.assertEqual(writer["crossing"], {
            "reason": "the chart reads it", "paths": ["frontend/chart.js"], "head": doc["base"],
            "status": "approved"})  # fmt: skip
        index = doc["steps"].index(writer)
        for vote in (s for s in doc["steps"] if s["step"] == "vote"):
            self.assertEqual((vote["proposal"], vote["head"]), (index, doc["base"]))
            self.assertEqual(vote["vote"], {"vote": "yes", "reason": "needed"})
        self.assertEqual(writer["head"], doc["head"])  # the empty visual reply made no commit
        self.assertIn("+++ b/frontend/chart.js", doc["diff"])
        self.assertEqual((doc["calls"], doc["call_limit"]), (7, 13))
        one, two = [p for _, s, p in self.asked if s == "vote"]
        self.assertEqual(one, two)
        for part in ("the chart reads it", "frontend/chart.js", "V = 7", PLAN["compute"], "fine"):
            self.assertIn(part, one)
        (entry,) = self.logged("crossing")
        self.assertEqual((entry["status"], entry["writer"], entry["layer"], entry["round"]),
                         ("approved", "claude", "compute", 0))  # fmt: skip
        self.assertEqual([(v["model"], v["called"]) for v in entry["votes"]],
                         [("gpt", True), ("gemini", True)])  # fmt: skip
        await self.do(doc, "merge")
        await self.until(doc["task_id"], "merged")
        self.assertTidy()

    async def test_a_no_ends_the_vote_and_the_edit(self):
        for number, (reply, code) in enumerate((
            (NO, None), ("sure", "invalid_output"), (REFUSED, "refused"),
            ('{"vote":"yes","reason":""}', "invalid_output"),
            (json.dumps({"vote": "yes", "reason": "a" * 1001}), "invalid_output"),
            (Outcome(code="timeout", worked=True), "timeout"),
        )):  # fmt: skip
            with self.subTest(number=number):
                self.script = {("claude", "compute"): [BOTH], "vote": [reply]}
                doc = await self.run_to("awaiting_review", name=f"net{number}")
                voted = "failed" if code else "completed"
                self.assertEqual(self.tries(doc, "compute", "vote"), [
                    ("compute", "claude", "failed", "crossing_denied"), ("vote", "gpt", voted, code),
                    ("compute", "gpt", "completed", None)])  # fmt: skip
                self.assertEqual((doc["calls"], doc["call_limit"]), (7, 13))
                self.assertNotIn("chart.js", doc["diff"])
                self.assertNotIn("V = 7", doc["diff"])  # not even the part inside the layer
                entry = self.logged("crossing")[-1]
                self.assertEqual((entry["status"], [v["called"] for v in entry["votes"]]),
                                 ("denied", [True, False]))  # fmt: skip
                await self.do(doc, "discard")
                await self.until(doc["task_id"], "discarded")

    async def test_the_second_no_counts_too(self):
        self.script |= {("claude", "compute"): [BOTH], "vote": [YES, NO]}
        doc = await self.run_to("awaiting_review")
        self.assertEqual(self.tries(doc, "compute")[0][2:], ("failed", "crossing_denied"))
        self.assertEqual((doc["calls"], doc["call_limit"]), (8, 14))

    async def test_one_request_per_step(self):
        self.script |= {"compute": [BOTH, BOTH, files(model__py="V = 2\n")], "vote": [NO]}
        doc = await self.run_to("awaiting_review")
        self.assertEqual([t[3] for t in self.tries(doc, "compute")],
                         ["crossing_denied", "layer_violation", None])  # fmt: skip
        self.assertEqual(self.callers("vote"), ["gpt"])
        second = [s for s in doc["steps"] if s["step"] == "compute"][1]
        self.assertIsNone(second["crossing"])
        self.assertEqual(self.callers("audit"), ["claude"])  # gemini wrote the third try

    async def test_an_unusable_request_does_not_spend_the_vote(self):
        same = crossing(model__py="V = 7\n", frontend_S_chart__js="7\n")
        self.script |= {("claude", "compute"): [crossing(reason=" ", frontend_S_a="1")],
                        ("gpt", "compute"): [same]}  # fmt: skip
        doc = await self.run_to("awaiting_review")
        self.assertEqual([t[3] for t in self.tries(doc, "compute")], ["invalid_output", None])
        self.assertEqual(self.callers("vote"), ["claude", "gemini"])

        real = agents.ballot
        def big(*args):
            real(*args)
            raise Stop("context_limit")

        self.script = {("claude", "compute"): [BOTH]}
        await self.do(doc, "discard")
        with patch.object(agents, "ballot", big):
            doc = await self.run_to("awaiting_review", name="Other")
        self.assertEqual([t[3] for t in self.tries(doc, "compute")], ["context_limit", None])
        self.assertEqual((self.callers("vote"), doc["call_limit"]), ([], 12))

    async def test_an_empty_visual_reply_needs_an_earlier_crossing(self):
        self.script["gpt", "visual"] = ['{"files":[]}']
        doc = await self.run_to("awaiting_review")
        self.assertEqual([t[1:] for t in self.tries(doc, "visual")],
                         [("gpt", "failed", "invalid_output"), ("claude", "completed", None)])  # fmt: skip

    async def test_a_paused_voter_keeps_its_place(self):
        self.script |= {"compute": [BOTH], ("gpt", "vote"): [YES],
                        ("gemini", "vote"): [Outcome(code="limit_reached"), YES]}  # fmt: skip
        doc = await self.run_to("limit_reached")
        self.assertEqual((doc["step"], doc["error"]["model"]), ("vote", "gemini"))
        writer = next(s for s in doc["steps"] if s["step"] == "compute")
        self.assertEqual((writer["status"], writer["error"]), ("waiting", None))
        await self.shut()
        await self.boot()

        async def free(model):
            return False, None

        self.hub.runner.usage = free
        await self.do(doc, "wait")
        doc = self.hub.store.tasks.load(doc["task_id"])
        doc["_next_check"] = "2020-01-01T00:00:00Z"
        self.hub.store.tasks.save(doc, "2026-01-01T00:00:00Z", visible=False)
        self.flow.wake()
        doc = await self.until(doc["task_id"], "awaiting_review")
        self.assertEqual(self.callers("vote"), ["gpt", "gemini", "gemini"])
        self.assertEqual(self.tries(doc, "compute", "vote"), [
            ("compute", "claude", "completed", None), ("vote", "gpt", "completed", None),
            ("vote", "gemini", "interrupted", None),
            ("vote", "gemini", "completed", None)])  # fmt: skip

    async def test_cancel_and_failure_while_voting(self):
        async def hang():
            await asyncio.sleep(60)

        self.script |= {"compute": [BOTH], "vote": [hang]}
        doc = await self.run_to("vote")
        while not self.callers("vote"):
            await asyncio.sleep(0.01)
        await self.do(await self.task(doc["task_id"]), "cancel")
        doc = await self.until(doc["task_id"], "cancelled")
        self.assertEqual([t[2:] for t in self.tries(doc)], [("cancelled", None)] * 2)
        writer = next(s for s in doc["steps"] if s["step"] == "compute")
        self.assertEqual(writer["crossing"]["status"], "cancelled")
        self.assertEqual((self.refs(), self.payloads()), ([], 0))
        self.assertEqual(self.logged("crossing")[-1]["status"], "cancelled")

        async def edited():  # found before the second voter is asked
            (self.networks / "Other/mine.txt").write_text("keep")
            return YES

        self.script["vote"] = [edited]
        doc = await self.run_to("failed", name="Other")
        self.assertEqual(self.tries(doc), [
            ("compute", "claude", "cancelled", None), ("vote", "gpt", "completed", None),
            ("vote", None, "failed", "repo_changed")])  # fmt: skip
        self.assertEqual(self.callers("vote"), ["gpt"])

    async def test_a_change_by_hand_during_a_pause_is_not_the_models_fault(self):
        away = Outcome(code="sign_in_required")
        for number, (script, before) in enumerate((
            ({"compute": [away]}, []),
            ({"compute": [BOTH], "vote": [away]}, [("compute", "claude", "cancelled", None)]),
        )):  # fmt: skip
            for restart in (False, True):
                with self.subTest(number=number, restart=restart):
                    name = f"net{number}{restart}"
                    self.script = dict(script)
                    doc = await self.run_to("sign_in_required", name=name)
                    if restart:
                        await self.shut()
                        await self.boot()
                    (self.networks / name / "mine.txt").write_text("keep")
                    await self.do(doc, "resume")
                    doc = await self.until(doc["task_id"], "failed")
                    step, model = ("vote", "gpt") if before else ("compute", "claude")
                    self.assertEqual(self.tries(doc), [
                        *before, (step, model, "interrupted", None),
                        (step, None, "failed", "repo_changed")])  # fmt: skip

    async def test_a_voter_that_fails_the_task_is_logged(self):
        self.script |= {"compute": [BOTH], "vote": [Outcome(code="sandbox_error")]}
        doc = await self.run_to("failed")
        self.assertEqual(self.tries(doc), [
            ("compute", "claude", "cancelled", None), ("vote", "gpt", "failed", "sandbox_error")])  # fmt: skip
        (entry,) = self.logged("crossing")
        self.assertEqual(entry["status"], "cancelled")
        self.assertEqual([(v["model"], v["called"]) for v in entry["votes"]],
                         [("gpt", True), ("gemini", False)])  # fmt: skip
        self.assertEqual(entry["votes"][0]["error"]["code"], "sandbox_error")

    async def test_a_change_by_hand_after_approval(self):
        async def edited():
            (self.networks / "Digits/mine.txt").write_text("keep")
            return YES

        self.script |= {"compute": [BOTH], ("gemini", "vote"): [edited]}
        doc = await self.run_to("failed")
        writer = next(s for s in doc["steps"] if s["step"] == "compute")
        self.assertEqual((writer["status"], writer["error"]["code"], writer["crossing"]["status"]),
                         ("failed", "repo_changed", "approved"))  # fmt: skip
        self.assertEqual((doc["head"], doc["diff"]), (doc["base"], ""))
        self.assertEqual(self.rev(f"task/{doc['task_id']}"), doc["base"])

    async def test_a_failed_cleanup_leaves_the_cancelled_attempts_alone(self):
        async def hang():
            await asyncio.sleep(60)

        def broken(*_):
            raise RepoError

        self.script |= {"compute": [BOTH], "vote": [hang]}
        doc = await self.run_to("vote")
        while not self.callers("vote"):
            await asyncio.sleep(0.01)
        with patch.object(self.flow.git, "drop_branch", broken):
            await self.do(await self.task(doc["task_id"]), "cancel")
            doc = await self.until(doc["task_id"], "failed")
        self.assertEqual(self.tries(doc), [
            ("compute", "claude", "cancelled", None), ("vote", "gpt", "cancelled", None),
            ("vote", None, "failed", "repo_error")])  # fmt: skip

    async def test_voters_see_the_findings_of_a_fix(self):
        self.results = [FAILED | {"output": "TEST SAID SO"}]
        self.script |= {("claude", "compute"): [files(model__py="V = 1\n"), BOTH],
                        "audit": [audit(finding() | {"message": "FOUND IT"})]}  # fmt: skip
        doc = await self.run_to("awaiting_review")
        await self.do(doc, "fix")
        await self.until(doc["task_id"], "awaiting_review")
        ballot = next(p for _, s, p in self.asked if s == "vote")
        self.assertIn("FOUND IT", ballot)
        self.assertIn("TEST SAID SO", ballot)

    async def test_the_highest_possible_number_of_calls(self):
        both = audit(finding(), finding(layer="visual"))
        self.results = [FAILED]
        self.script |= {"audit": [both], "vote": [YES, NO]}
        for layer, inside in (("compute", "model__py"), ("visual", "frontend_S_a")):
            other = "frontend_S_b" if layer == "compute" else "b__py"
            replies = []
            for n in range(3):
                replies += [crossing(**{inside: f"{n}", other: f"{n}"}), REFUSED,
                            files(**{inside: f"done {n}"})]  # fmt: skip
            self.script[layer] = replies
        self.script["vote"] = [YES, NO] * 6
        doc = await self.run_to("awaiting_review")
        for _ in range(2):
            self.assertIn("fix", doc["actions"])
            await self.do(doc, "fix")
            doc = await self.until(doc["task_id"], "awaiting_review")
        self.assertEqual((doc["call_limit"], doc["calls"]), (35, 35))
        self.assertEqual(doc["actions"], ["discard"])


class SavedStepTest(Case):
    """The hub dies right after each new saved step, and nothing is asked twice."""

    async def test_restart_after_every_save(self):
        self.script |= {("claude", "compute"): [REFUSED], ("gpt", "compute"): [BOTH],
                        "visual": ['{"files":[]}']}  # fmt: skip
        doc = await self.run_to("awaiting_review", name="reference")
        wanted, calls = self.tries(doc), self.callers()
        self.assertEqual((doc["calls"], doc["call_limit"]), (8, 14))
        await self.do(doc, "discard")
        await self.until(doc["task_id"], "discarded")

        saves = await self.count_saves()
        self.assertGreaterEqual(saves, 9)
        for number in range(1, saves + 1):
            with self.subTest(save=number):
                doc = await self.killed_after(number, f"net{number}")
                self.assertEqual((self.tries(doc), self.callers()), (wanted, calls))
                self.assertEqual((doc["calls"], doc["call_limit"]), (8, 14))
                self.assertEqual(self.payloads(), 0)
                await self.do(doc, "discard")
                await self.until(doc["task_id"], "discarded")

    def after_saves(self, act):
        """Run act(number) after each save of a step that does not leave a call running."""
        tasks, count = self.hub.store.tasks, [0]

        def wrap(real):
            def saving(doc, *args, **kwargs):
                real(doc, *args, **kwargs)
                running = doc["steps"] and doc["steps"][-1]["status"] == "running"
                kept = kwargs.get("reply")
                if doc["step"] in ("compute", "visual", "vote") and doc["status"] == "running" and (
                    kept or not running or doc.get("_journal")
                ):
                    count[0] += 1
                    act(count[0])
            return saving

        tasks.save = wrap(tasks.save)
        self.flow._save = wrap(self.flow._save)
        return count

    async def count_saves(self):
        count = self.after_saves(lambda number: None)
        doc = await self.run_to("awaiting_review", name="counted")
        await self.do(doc, "discard")
        await self.until(doc["task_id"], "discarded")
        await self.shut()
        await self.boot()
        return count[0]

    async def killed_after(self, wanted, name):
        reached = asyncio.Event()

        def kill(number):
            if number == wanted:
                reached.set()
                self.flow.job.cancel()  # nothing after this save happens
                self.flow.worker.cancel()

        self.after_saves(kill)
        self.asked.clear()
        self.turns.clear()
        _, task_id = await self.project(name)
        await self.do(await self.until(task_id, "awaiting_approval"), "approve")
        await asyncio.wait_for(reached.wait(), 10)
        await self.shut()
        await self.boot()
        return await self.until(task_id, "awaiting_review")

    async def test_a_stage_3_task_goes_on(self):
        await self.stage_3_task("Digits")
        self.script = {("claude", "compute"): [REFUSED]}
        await self.go_on(await self.until(self.old, "limit_reached"))
        await self.until(self.old, "awaiting_review")
        self.assertEqual(self.callers("compute"), ["claude", "claude", "gpt"])

    async def test_a_stage_3_task_whose_repo_is_gone(self):
        await self.stage_3_task("Digits")
        (self.networks / "Digits").rename(self.networks / "away")
        await self.go_on(await self.until(self.old, "limit_reached"))
        doc = await self.until(self.old, "failed")
        self.assertEqual(self.tries(doc), [
            ("compute", "claude", "interrupted", None), ("compute", None, "failed", "repo_changed")])  # fmt: skip

    async def go_on(self, doc):
        async def free(model):
            return False, None

        self.hub.runner.usage = free
        self.assertEqual((doc["call_limit"], doc["steps"][0]["vote"]), (11, None))
        await self.do(doc, "wait")
        saved = self.hub.store.tasks.load(doc["task_id"])
        saved["_next_check"] = "2020-01-01T00:00:00Z"
        self.hub.store.tasks.save(saved, "2026-01-01T00:00:00Z", visible=False)
        self.flow.wake()

    async def stage_3_task(self, name):
        """A paused task as the Stage 3 hub would have saved it."""
        self.script["claude", "compute"] = [Outcome(code="limit_reached")]
        self.old = (await self.run_to("limit_reached", name=name))["task_id"]
        await self.shut()
        db = sqlite3.connect(self.hub.config.data / "hub.db")
        old = json.loads(db.execute("SELECT data FROM tasks").fetchone()[0])
        for key in ("call_limit", "_work"):
            old.pop(key)
        for step in old["steps"]:
            for key in ("crossing", "proposal", "vote"):
                step.pop(key)
        with db:
            db.execute("DROP TABLE payloads")
            db.execute("UPDATE tasks SET data = ?", (json.dumps(old),))
        db.close()
        await self.boot()


class RealRunnerTest(Case):
    """The real runner and sandboxes, with the fake CLI as every model."""

    real_box = True

    async def boot(self):
        self.agent = None
        await super().boot()
        del self.hub.runner.agent

    async def test_a_refusal_through_the_real_runner(self):
        project_id, build = await self.project()
        await self.merged(build)
        await self.modify(project_id, "claude:refuse", change := new_id())
        doc = await self.merged(change)
        self.assertEqual(self.tries(doc, "compute"), [
            ("compute", "claude", "failed", "refused"), ("compute", "gpt", "completed", None)])  # fmt: skip
        self.assertEqual(doc["steps"][3]["error"]["message"], "Cannot make this edit.")
        self.assertEqual((doc["calls"], doc["tests"]["status"]), (6, "passed"))
        self.assertTidy()

    async def test_gemini_never_gets_a_prompt_it_would_see_cut_off(self):
        with patch("ai_hub.runner.MAX_GEMINI", 50):
            self.assertEqual((await self.hub.runner.agent("gemini", "audit", "é" * 26)).code, "context_limit")
            self.assertEqual((await self.hub.runner.agent("gpt", "audit", "é" * 26)).code, "")

    async def test_a_missing_sandbox_stops_the_task(self):
        with patch.object(self.hub.config, "bwrap", "/usr/bin/not-there"):
            _, task_id = await self.project()
            doc = await self.until(task_id, "failed")
        self.assertEqual((doc["error"]["code"], doc["error"]["model"]), ("sandbox_error", None))
        with patch.object(self.hub.config, "bwrap", "/usr/bin/false"):
            _, task_id = await self.project("Other")
            doc = await self.until(task_id, "failed")
        self.assertEqual(doc["error"]["code"], "sandbox_error")
