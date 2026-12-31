"""Mocked Automate browser checks. Run python -m unittest test_automate."""
from copy import deepcopy
import json
from uuid import UUID, uuid4

from playwright.sync_api import expect

from test_barrack import BarrackPage, ORIGIN
import test_runs as training
import test_tasks

NOW = training.NOW
LATER = "2026-12-31T10:01:05Z"
HEAD = "a" * 40
TARGET = "b" * 40


class AutomateTests(BarrackPage):
    def setUp(self):
        super().setUp()
        self.pid = self.projects[0]["project_id"]
        self.sid = str(uuid4())
        self.task = self.projects[0]["current_task"]
        self.task.update(status="merged", actions=[])
        self.base = ORIGIN + "/api/projects/" + self.pid
        self.url = self.base + "/automation"
        self.owner = dict(project_id=self.pid, name="Alpha", session_id=self.sid)
        self.setting = dict(version=1, server_at=NOW, owner=None, status="off", actions=["on"],
                            reason=None, next_at=None, waiting_on=None, pauses=[])
        usage = {m: dict(observed_at=NOW, weekly=dict(used_percent=52.123456789, reset_at=LATER),
                         five_hour=None, status="known", message=None) for m in ("claude", "gpt", "gemini")}
        self.data = dict(setting=self.setting, usage=usage, current=None, session=None, sessions=[],
                         cycles=[], next=None, versions=dict(head=HEAD, items=[]))
        self.toggle = self.find("#automate")
        self.state = self.find("#autoState")
        self.circles = self.find("#circles button")
        self.gets = []
        self.runs = []
        self.page.route(self.url, self.snapshot)
        self.page.route(self.base + "/runs", self.listing)
        self.page.route(ORIGIN + "/api/runs/*", lambda r: training.RunTests.snapshot(self, r))

    def listing(self, route):
        rows = [training.summary(r) for r in self.runs]
        active = next((r for r in rows if "stop" in r["actions"]), None)
        route.fulfill(json=dict(ready=True, reason=None, device="cpu", base_model=None,
                                runs=rows, active=active, next=None))

    def snapshot(self, route):
        self.assertEqual(route.request.method, "GET")
        self.gets.append(route.request.url)
        route.fulfill(json=self.data)

    def show(self):
        self.circles.first.click()
        expect(self.find("#autoData")).to_be_visible()

    def refresh(self):
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

    def on(self, status="running", **changes):
        self.setting.update(owner=self.owner, status=status, actions=["off"], version=self.setting["version"]+1)
        self.setting.update(changes)

    def cycle(self, number, **changes):
        item = dict(number=number, project_id=self.pid, session_id=self.sid, cycle_id=str(uuid4()),
                    started_at=NOW, finished_at=LATER, phase="done", task_id=self.task["task_id"],
                    run_id=None, undo_task_id=None, base=TARGET, head=HEAD, tag="merge/test",
                    score=self.projects[0]["score"], baseline=dict(run_id=str(uuid4()), head=TARGET,
                    validation=.52), validation=.31, comparison="worse", outcome="undone",
                    summary=training.LITERAL, pending=[], calls=dict(gpt=2), error=None)
        item.update(changes)
        return item

    def offer(self, seconds=3661):
        analysis = dict(status="offered", actions=["analyze", "decline"], requested_at=None,
                        finished_at=None, text=None, error=None)
        session = dict(session_id=self.sid, project_id=self.pid, started_at=NOW, finished_at=LATER,
                       elapsed_seconds=seconds, cycles=3, calls=dict(gpt=4), probes=1, analysis=analysis)
        self.data.update(session=session, sessions=[session])
        return analysis

    def test_toggle_retry_switch_resume_off(self):
        def action(route):
            if route.request.method == "GET":
                return self.snapshot(route)
            self.posts.append(route.request.post_data_buffer)
            if len(self.posts) % 2:
                return route.abort()
            self.assertEqual(self.posts[-1], self.posts[-2])
            body = route.request.post_data_json
            self.assertEqual(set(body), {"action_id", "action", "version"})
            self.assertEqual(body["version"], self.setting["version"])
            self.assertEqual(UUID(body["action_id"]).version, 4)
            if body["action"] == "on":
                self.on("paused", actions=["resume", "off"], pauses=[dict(code="sign_in_required",
                        model="claude", message="Sign in again.", reset_at=None, check_at=None)])
            elif body["action"] == "resume":
                self.on(pauses=[])
            else:
                self.on("stopping", actions=[])
            route.fulfill(status=202, json=dict(project_id=self.pid, session_id=self.sid,
                                               version=self.setting["version"]))

        self.page.route(self.url, action)
        expect(self.toggle).to_be_disabled()
        self.show()
        expect(self.toggle).to_have_text("Automate · Off")
        for selector, state in [("#automate", "Paused"), ("#resumeAuto", "On"), ("#automate", "Stopping")]:
            self.find(selector).press("Enter")
            expect(self.find("#retryAuto")).to_be_visible()
            if state == "Paused":
                self.circles.last.click()
                expect(self.find("#retryAuto")).to_be_hidden()
                self.show()
            self.find("#retryAuto").click()
            expect(self.toggle).to_have_text("Automate · " + state)
            if state == "Paused":
                expect(self.state).to_contain_text("Claude · Sign in again.")
        expect(self.toggle).to_be_disabled()
        self.assertEqual([json.loads(p)["action"] for p in self.posts[::2]], ["on", "resume", "off"])
        self.assertEqual(len({json.loads(p)["action_id"] for p in self.posts}), 3)
        self.setting.update(version=5, owner=None, status="off", actions=["on"])
        self.offer()
        self.refresh()
        expect(self.find("#offers")).to_contain_text(
            "Automation ran for 1 hour and 1 minute. Do you want an analysis of the workflow?")

    def test_other_owner_and_blocker(self):
        other = self.projects[1]
        self.on("waiting", next_at=LATER, waiting_on=dict(project_id=other["project_id"], name="apple",
                                                         kind="task", status="awaiting_review"))
        foreign = deepcopy(self.data)
        foreign["setting"].update(actions=[], reason=dict(code="automation_busy", message="Already on."))
        self.page.route("**/" + other["project_id"] + "/automation", lambda r: r.fulfill(json=foreign))
        self.circles.last.click()
        expect(self.state).to_contain_text("Alpha")
        expect(self.toggle).to_be_disabled()
        expect(self.find("#archive")).to_be_enabled()
        self.find("#openOwner").click()
        expect(self.find("#projectName")).to_have_text("Alpha")
        expect(self.state).to_contain_text("apple · task · awaiting review")
        expect(self.toggle).to_be_enabled()
        expect(self.find("#openOwner")).to_be_hidden()

    def test_gpu_pauses(self):
        codes = ("gpu_unavailable", "model_missing", "invalid_model", "model_changed")
        pauses = [dict(code=code, message=code + training.LITERAL, model=None,
                       reset_at=None, check_at=None) for code in codes]
        self.on("paused", actions=["resume", "off"], pauses=pauses)
        self.show()
        for pause in pauses:
            expect(self.state).to_contain_text(pause["message"])
        expect(self.find("#resumeAuto")).to_be_enabled()

    def test_pause_countdown_usage_and_reservations(self):
        training.RunTests.add(self)
        self.on("paused", pauses=[dict(code="weekly_cap", model="gpt", message="Weekly cap reached.",
                                       reset_at=LATER, check_at=LATER)])
        self.data["usage"]["gpt"]["weekly"]["used_percent"] = 80.8
        self.data["usage"]["gemini"]["weekly"]["used_percent"] = 79.99
        self.page.clock.install()
        self.show()
        expect(self.state).to_contain_text("GPT · Weekly cap reached.")
        expect(self.find("#resumeAuto")).to_be_hidden()
        expect(self.toggle).to_be_enabled()
        expect(self.find("#countdown")).to_contain_text("1:05")
        self.page.clock.fast_forward(10000)
        expect(self.find("#countdown")).to_contain_text("0:55")
        self.assertEqual(len(self.gets), 1)
        expect(self.find("#accounts summary")).to_contain_text("Claude 52% · GPT 81% · Gemini 79%")
        self.find("#accounts summary").click()
        expect(self.find("#accounts div")).to_contain_text("Resets")
        for selector in ("#archive", "#modify textarea", "#train", "#scoreFinal"):
            expect(self.find(selector)).to_be_disabled()
        for selector in ("#archiveLock", "#modifyStatus", "#runLock"):
            expect(self.find(selector)).to_contain_text("Automate")
        self.on("waiting", next_at=LATER, pauses=[])
        self.page.clock.fast_forward(20000)
        expect(self.state).to_contain_text("Next cycle")
        self.assertEqual(len(self.gets), 2)

    def test_stale_receipt_and_old_selection(self):
        old = deepcopy(self.data)

        def start(route):
            if route.request.method == "GET":
                return self.snapshot(route)
            route.fulfill(json=dict(project_id=self.pid, session_id=self.sid, version=3))

        self.page.route(self.url, start)
        self.show()
        self.page.evaluate("""url => {
            const parse = Response.prototype.json
            window.processed = 0
            Response.prototype.json = async function() {
                const body = await parse.call(this)
                if (this.url === url && body.setting) {
                    if (window.hold) await new Promise(resolve => window.release = resolve)
                    requestAnimationFrame(() => window.processed++)
                }
                return body
            }
        }""", self.url)
        self.toggle.click()
        self.page.wait_for_function("processed === 1")
        expect(self.toggle).to_be_disabled()
        self.on(version=3)
        self.refresh()
        self.page.wait_for_function("processed === 2")
        expect(self.toggle).to_have_text("Automate · On")
        self.page.route(self.url, lambda r: r.fulfill(json=old), times=1)
        self.refresh()
        self.page.wait_for_function("processed === 3")
        expect(self.toggle).to_have_text("Automate · On")
        self.page.evaluate("window.hold = true")
        self.refresh()
        self.page.wait_for_function("!!window.release")
        self.circles.last.click()
        expect(self.find("#projectName")).to_have_text("apple")
        expect(self.find("#autoRead")).to_contain_text("unavailable")
        self.page.evaluate("release()")
        self.page.wait_for_function("processed === 4")
        expect(self.toggle).to_be_disabled()
        expect(self.state).to_be_empty()

    def test_lost_setting_and_analysis_replies(self):
        def drop(route):
            if route.request.method == "GET":
                return self.snapshot(route)
            action = route.request.post_data_json["action"]
            if action == "on":
                self.on("paused", actions=["resume", "off"])
            elif action == "resume":
                self.on("checking")
            elif action == "off":
                self.setting.update(version=4, owner=None, status="off", actions=["on"])
                self.offer()
            else:
                analysis = self.data["session"]["analysis"]
                if action == "decline":
                    analysis.update(status="declined", actions=["analyze"])
                else:
                    analysis.update(status="queued", actions=[])
            route.abort()

        self.page.route(self.url + "**", drop)
        self.show()
        self.toggle.click()
        expect(self.find("#resumeAuto")).to_be_enabled()
        self.find("#resumeAuto").click()
        expect(self.state).to_contain_text("Checking")
        self.toggle.click()
        self.find("#offers [data-action=decline]").click()
        self.find("#reports > summary").click()
        self.find("#reports details summary").click()
        self.find("#reports [data-action=analyze]").click()
        expect(self.find("#reports > summary")).to_contain_text("Queued")
        expect(self.toggle).to_be_enabled()
        expect(self.find("#retryAuto")).to_be_hidden()

    def test_lost_start_superseded_by_other_project(self):
        self.show()
        self.page.route(self.url, lambda r: r.abort(), times=1)
        self.toggle.click()
        expect(self.find("#retryAuto")).to_be_visible()
        other = self.projects[1]
        self.on("checking", owner=dict(self.owner, project_id=other["project_id"], name="apple"), actions=[])
        self.refresh()
        expect(self.state).to_contain_text("apple")
        expect(self.find("#retryAuto")).to_be_hidden()
        expect(self.find("#archive")).to_be_enabled()
        expect(self.find("#modify textarea")).to_be_enabled()

    def start_return(self, respond):
        self.data["versions"]["items"].append(dict(task_id=str(uuid4()), cycle_id=None, tag="merge/test",
                                                  head=TARGET, kind="merge", merged_at=NOW))
        self.page.route(self.base + "/return", respond)
        self.show()
        self.find("#versions > summary").click()
        self.find("#versions details summary").click()
        self.page.on("dialog", lambda d: d.accept())
        self.find("#versions button").click()

    def test_lost_return_reply(self):
        def drop(route):
            self.task.update(task_id=str(uuid4()), type="return", status="merged")
            route.abort()

        self.start_return(drop)
        expect(self.find("#currentTask")).to_contain_text("Return · Merged")
        expect(self.find("#retryAuto")).to_be_hidden()
        expect(self.toggle).to_be_enabled()
        expect(self.find("#archive")).to_be_enabled()

    def test_late_return_after_switch(self):
        self.late_return(replay=False)

    def test_return_replay_after_new_task(self):
        self.late_return(replay=True)

    def late_return(self, replay):
        held = []
        old = dict(self.task, task_id=str(uuid4()), type="return")
        reads = []
        self.page.route(ORIGIN + "/api/tasks/" + old["task_id"],
                        lambda r: (reads.append(r.request.url), r.fulfill(json=old)))
        url = self.base + "/return"
        if replay:
            def retry(route):
                self.posts.append(route.request.post_data_buffer)
                if len(self.posts) == 1:
                    return route.abort()
                self.assertEqual(*self.posts)
                held.append(route)

            self.start_return(retry)
            with self.page.expect_request(url):
                self.find("#retryAuto").click()
        else:
            with self.page.expect_request(url):
                self.start_return(held.append)
        self.circles.last.click()
        expect(self.find("#projectName")).to_have_text("apple")
        self.task.update(task_id=str(uuid4()), type="modify")
        if replay:
            self.show()
        test_tasks.TaskTests.watch_reply(self, url)
        held[0].fulfill(json=dict(task_id=old["task_id"], version=1))
        self.page.wait_for_function("window.processed")
        if not replay:
            self.show()
        expect(self.toggle).to_be_enabled()
        expect(self.find("#currentTask")).to_contain_text("Modify · Merged")
        self.assertFalse(reads)

    def test_fast_return_merge_refreshes_main(self):
        tid = str(uuid4())
        held = []
        self.page.route(ORIGIN + "/api/tasks/" + tid, held.append)

        def receipt(route):
            self.data["versions"]["head"] = "d"*40
            route.fulfill(json=dict(task_id=tid, version=1))

        with self.page.expect_request(ORIGIN + "/api/tasks/" + tid):
            self.start_return(receipt)
        expect(self.find("#versions > p")).to_contain_text("d"*40)
        self.data["versions"]["head"] = "c"*40
        held[0].fulfill(json=dict(self.task, task_id=tid, type="return", status="merged"))
        expect(self.find("#versions > p")).to_contain_text("c"*40)

    def test_manual_merge_refreshes_automation(self):
        self.task.update(status="running")
        self.setting.update(actions=[], reason=dict(code="project_busy", message="Unfinished task."))
        self.show()
        expect(self.state).to_have_text("Unfinished task.")
        self.task.update(version=2, status="merged")
        self.setting.update(actions=["on"], reason=None)
        self.data["versions"]["head"] = TARGET
        expect(self.find("#versions > p")).to_contain_text(TARGET)
        expect(self.toggle).to_be_enabled()

    def test_reserved_run_finishes_between_polls(self):
        self.page.clock.install()
        rid = str(uuid4())
        self.on()
        cycle = self.cycle(1, run_id=rid)
        self.show()
        expect(self.find("#runRead")).to_be_empty()
        self.data.update(current=dict(cycle, phase="train", outcome=None, finished_at=None))
        with self.page.expect_response(self.base + "/runs"):
            self.page.clock.fast_forward(2100)
        expect(self.state).to_have_text("Training")
        training.RunTests.add(self, run_id=rid)
        self.data.update(current=None, cycles=[cycle])
        self.page.clock.fast_forward(2100)
        expect(self.find("#cycles > summary")).to_contain_text("Latest: Undone: the score fell from 0.52 to 0.31")
        expect(self.find("#runState")).to_contain_text("Completed")

    def test_cycles_older_pages_task_run_and_phone(self):
        self.page.set_viewport_size(dict(width=390, height=844))
        self.page.emulate_media(color_scheme="dark")
        run = training.RunTests.add(self)
        cycles = [self.cycle(i, run_id=run["run_id"]) for i in range(21, 1, -1)]
        cursor = cycles[-1]["cycle_id"]
        self.data.update(cycles=cycles, next=cursor)
        older = self.cycle(1, outcome="failed", error=dict(code="timeout", message="Time ran out."))
        self.page.route(self.url + "?before=" + cursor,
                        lambda r: r.fulfill(json=dict(self.data, cycles=[older], next=None)))
        self.show()
        expect(self.find("#cycles > summary")).to_have_text("Cycles · Undone: 0.52 → 0.31")
        self.find("#cycles > summary").press("Enter")
        rows = self.find("#cycleList details")
        expect(rows.first).to_contain_text("Undone: the score fell from 0.52 to 0.31")
        rows.first.locator("summary").click()
        expect(rows.first).to_contain_text("merge/test")
        rows.first.locator("[data-task]").click()
        expect(rows.first).to_contain_text("Forecast")
        expect(self.find("#automation img")).to_have_count(0)
        self.find("#olderCycles").click()
        expect(rows).to_have_count(21)
        expect(rows.last).to_contain_text("Time ran out.")
        self.refresh()
        expect(rows.first.locator("summary")).to_be_visible()
        expect(rows).to_have_count(21)
        rows.first.locator("[data-run]").first.click()
        expect(self.find("#results h2")).to_be_focused()
        self.assertTrue(self.find("#barrack").evaluate("e => e.scrollWidth <= e.clientWidth"))
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

    def test_new_ids_minor_and_handoff(self):
        self.on()
        self.show()
        self.task.update(task_id=str(uuid4()), type="modify", status="running", step="minor", automatic=True,
                         tests=dict(status="failed", reason="invalid_metrics", output="Bad loss", exit_code=None,
                                    truncated=False), steps=[dict(step="tests", round=0, status="interrupted",
                                    model=None, error=dict(message="Restarted", code="interrupted"))])
        current = self.cycle(1, phase="task", finished_at=None, outcome=None)
        self.data.update(current=current)
        self.refresh()
        expect(self.find("#currentTask")).to_contain_text("Gemini’s small fix")
        expect(self.find("#artifacts")).to_contain_text("Invalid metrics")
        expect(self.find("#artifacts")).to_contain_text("Bad loss")
        expect(self.find("#artifacts")).to_contain_text("Restarted")
        self.task.update(version=2, status="paused", actions=["resume", "cancel"], automatic=False)
        self.setting.update(version=3, status="off", owner=None, actions=[])
        self.data.update(current=None, cycles=[dict(current, outcome="handed_off", phase="done")])
        self.refresh()
        expect(self.find("#decisions button")).to_have_text(["Resume", "Cancel task"])
        self.task.update(version=3, status="merged", actions=[])
        self.on()
        run = training.RunTests.add(self, actions=["stop"], status="training", validation=None)
        self.data.update(current=self.cycle(2, phase="train", run_id=run["run_id"], outcome=None))
        self.refresh()
        expect(self.find("#runState")).to_contain_text("Training")
        expect(self.find("#stopRun")).to_be_enabled()
        expect(self.find("#train")).to_be_disabled()

    def test_decline_analyze_and_report(self):
        analysis = self.offer(7320)

        def respond(route):
            body = route.request.post_data_json
            self.assertEqual(set(body), {"action_id", "session_id", "action"})
            self.assertEqual(body["session_id"], self.sid)
            self.posts.append(body["action"])
            if body["action"] == "decline":
                analysis.update(status="declined", actions=["analyze"])
            else:
                analysis.update(status="queued", actions=[])
            route.fulfill(json=dict(project_id=self.pid, session_id=self.sid))

        self.page.route(self.url + "/analysis", respond)
        self.show()
        expect(self.find("#offers")).to_contain_text(
            "Automation ran for 2 hours and 2 minutes. Do you want an analysis of the workflow?")
        self.find("#offers [data-action=decline]").click()
        self.find("#reports > summary").click()
        self.find("#reports details summary").click()
        self.find("#reports [data-action=analyze]").click()
        expect(self.find("#reports > summary")).to_contain_text("Queued")
        analysis.update(status="completed", text=training.LITERAL)
        expect(self.find("#reports p")).to_contain_text(training.LITERAL)
        expect(self.find("#reports img")).to_have_count(0)
        self.assertEqual(self.posts, ["decline", "analyze"])

    def test_return_confirmation_conflict_and_receipt(self):
        tid = str(uuid4())
        self.data["versions"]["items"].append(dict(task_id=tid, cycle_id=None, tag="merge/"+tid,
                                                  head=TARGET, kind="merge", merged_at=NOW))
        prompts = []

        def accept(dialog):
            prompts.append(dialog.message)
            dialog.accept()

        def restore(route):
            self.posts.append(route.request.post_data_json)
            if len(self.posts) == 1:
                self.data["versions"]["head"] = "c"*40
                return route.fulfill(status=409, json=dict(error=dict(code="stale_head", message="Main moved.")))
            self.task.update(task_id=str(uuid4()), type="return", step="merge", status="queued", actions=["cancel"])
            route.fulfill(json=dict(task_id=self.task["task_id"], version=1))

        self.page.route(self.base + "/return", restore)
        self.show()
        self.find("#versions > summary").click()
        self.find("#versions details summary").click()
        restore_button = self.find("#versions button")
        self.page.once("dialog", lambda d: d.dismiss())
        restore_button.click()
        self.assertFalse(self.posts)
        self.page.on("dialog", accept)
        restore_button.click()
        expect(self.find("#autoNotice")).to_have_text("Main moved.")
        expect(self.find("#versions > p")).to_contain_text("c"*40)
        restore_button.click()
        expect(self.find("#currentTask")).to_have_text("Return · Queued · Merge")
        expect(self.find("#archive")).to_be_disabled()
        expect(self.find("#train")).to_be_disabled()
        for text in [HEAD, TARGET, "new commit", "Nothing is deleted"]:
            self.assertIn(text, prompts[0])
        self.assertIn("c"*40, prompts[1])
        self.assertEqual([p["head"] for p in self.posts], [HEAD, "c"*40])
        self.assertEqual(self.posts[1]["task_id"], tid)
        self.assertNotEqual(self.posts[0]["action_id"], self.posts[1]["action_id"])

    def test_reason_and_forbidden(self):
        self.setting.update(actions=[], reason=dict(code="training_missing", message="Add training first."))
        self.show()
        expect(self.toggle).to_be_disabled()
        expect(self.state).to_have_text("Add training first.")
        self.find("#modify textarea").fill("Keep this")
        self.page.route(self.url, lambda r: r.fulfill(status=403))
        self.refresh()
        expect(self.find("#access")).to_be_visible()
        expect(self.find("#modify textarea")).to_have_value("Keep this")
        expect(self.find("#train")).to_be_disabled()
        expect(self.toggle).to_be_disabled()

    def test_yes_retry_failure_and_literal_error(self):
        analysis = self.offer(0)

        def respond(route):
            self.posts.append(route.request.post_data_buffer)
            if len(self.posts) == 1:
                return route.abort()
            analysis.update(status="failed", actions=[], error=dict(code="interrupted", message=training.LITERAL))
            route.fulfill(json=dict(project_id=self.pid, session_id=self.sid))

        self.page.route(self.url + "/analysis", respond)
        self.show()
        self.find("#offers [data-action=analyze]").click()
        self.find("#retryAuto").click()
        expect(self.find("#reports > summary")).to_contain_text("Failed")
        self.assertEqual(self.posts, [self.posts[0]] * 2)
        self.assertEqual(json.loads(self.posts[0])["action"], "analyze")
        expect(self.find("#reports p")).to_contain_text(training.LITERAL)
        expect(self.find("#reports img, #reports button")).to_have_count(0)

    def test_stale_setting_conflict_and_recovery(self):
        def conflict(route):
            if route.request.method == "GET":
                return self.snapshot(route)
            self.on("checking")
            route.fulfill(status=409, json=dict(error=dict(code="stale_automation", message="Setting changed.")))

        self.page.route(self.url, conflict)
        self.show()
        self.toggle.click()
        expect(self.find("#autoNotice")).to_have_text("Setting changed.")
        expect(self.state).to_contain_text("Checking")
        expect(self.toggle).to_have_attribute("aria-pressed", "true")
        expect(self.find("#retryAuto")).to_be_hidden()

    def test_deadline_and_hidden_module(self):
        self.page.clock.install()
        self.on("waiting", next_at="2026-12-31T10:00:12Z")
        self.show()
        self.page.clock.fast_forward(5000)
        self.assertEqual(len(self.gets), 1)
        self.on("checking")
        self.page.clock.fast_forward(7000)
        expect(self.state).to_contain_text("Checking")
        self.assertEqual(len(self.gets), 2)
        self.find("#llm").click()
        self.page.clock.fast_forward(60000)
        self.assertEqual(len(self.gets), 2)
        with self.page.expect_response(self.url):
            self.find("#training").click()
        expect(self.toggle).to_be_enabled()
        self.assertEqual(len(self.gets), 3)
