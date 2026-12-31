"""Task browser checks. Run python -m unittest test_tasks."""
import json
from uuid import UUID, uuid4

from playwright.sync_api import expect

from test_barrack import BarrackPage, ORIGIN


class TaskTests(BarrackPage):
    def setUp(self):
        super().setUp()
        self.task = self.projects[0]["current_task"]
        self.path = ORIGIN + "/api/tasks/" + self.task["task_id"]
        self.modify = ORIGIN + "/api/projects/" + self.task["project_id"] + "/tasks"
        self.buttons = self.find("#decisions button")
        self.input = self.find("#modify textarea")
        self.status = self.find("#currentTask")
        self.circles = self.find("#circles button")

    def show(self, status, actions, **fields):
        self.task.update(status=status, actions=actions, **fields)
        self.circles.first.click()
        expect(self.status).to_be_visible()

    def track_reads(self):
        self.page.evaluate("""() => {
            const request = window.fetch
            window.reads = []
            window.fetch = (url, options) => {
                reads.push(url)
                return request(url, options)
            }
        }""")

    def watch_reply(self, url):
        # Run the marker in the next event loop turn, after the JSON, API and
        # poll/send promise continuations have all run.
        self.page.evaluate("""url => {
            const parse = Response.prototype.json
            window.processed = false
            Response.prototype.json = async function() {
                const body = await parse.call(this)
                if (this.url === url) setTimeout(() => window.processed = true, 0)
                return body
            }
        }""", url)

    def test_review_phone_and_stable_diff(self):
        self.page.set_viewport_size({"width": 320, "height": 700})
        literal = "<img src=x> https://example.org"
        self.show("awaiting_review", ["fix", "discard"], round=1, calls=8, step="review",
                  steps=[dict(step="compute", round=0, model="claude", status="interrupted"),
                         dict(step="visual", round=1, model="gpt", status="skipped")],
                  plan=dict(summary=literal, api="GET /metrics", compute="Calculate", visual=None,
                            risks=["Missing data"]),
                  critique=literal + " https://a:b@example.org javascript:alert(1)",
                  diff=("+" + "x"*125 + "\n")*4000,
                  tests=dict(output=literal, status="failed", exit_code=1,
                             truncated=True, reason="test_failed"),
                  audit=dict(verdict="block", findings=[
                      dict(severity="blocking", layer="compute", path="model.py",
                           message=literal, fix="Check size")]))
        expect(self.buttons).to_have_text(["Fix findings", "Discard changes"])
        expect(self.find("#taskError + #decisions + #pollStatus + #decisionStatus + #retryTask + #artifacts")).to_have_count(1)
        self.assertTrue(self.buttons.evaluate_all("""buttons => buttons.every(button => {
            const box = button.getBoundingClientRect()
            return box.left >= 0 && box.right <= innerWidth &&
                box.bottom <= document.querySelector('#artifacts').getBoundingClientRect().top
        })"""))
        expect(self.input).to_be_disabled()
        expect(self.find("#modifyStatus")).to_contain_text("Finish")
        expect(self.find("#taskInfo")).to_contain_text("8 of 11")
        expect(self.find("#artifacts img")).to_have_count(0)
        for name, words in [
            ("Steps", ["Interrupted", "Fix round 1", "Skipped"]),
            ("Plan", [literal, "GET /metrics", "Calculate", "Unchanged", "Missing data"]),
            ("Critique", [literal]), ("Tests", [literal]), ("Audit", ["Blocking", "model.py", "Check size"]),
        ]:
            self.find("summary").filter(has_text=name).press("Enter")
            body = self.find(f'pre[aria-label="{name}"]')
            expect(body).to_be_visible()
            for word in words:
                expect(body).to_contain_text(word)
        link = self.find("#artifacts a")
        expect(link).to_have_attribute("href", "https://example.org/")
        expect(link).to_have_attribute("rel", "noopener noreferrer")
        expect(link).to_have_attribute("target", "_blank")
        expect(self.find("summary").filter(has_text="Tests")).to_contain_text("Output truncated")
        self.find("summary").filter(has_text="Diff").click()
        diff = self.find('pre[aria-label="Diff"]')
        diff.evaluate("""el => {
            window.saved = el.firstChild
            el.scrollTop = 400
            el.scrollLeft = 50
            window.changes = 0
            new MutationObserver(() => changes++).observe(document.querySelector('#currentTask'),
                {childList:true, subtree:true, characterData:true})
        }""")
        self.task.update(version=2, calls=9)
        expect(self.find("#taskInfo")).to_contain_text("9 of 11")
        expect(diff).to_be_visible()
        self.assertTrue(diff.evaluate("""el => saved === el.firstChild && !changes &&
            el.scrollTop === 400 && el.scrollLeft === 50"""))
        self.assertTrue(self.find("#barrack").evaluate("el => el.scrollWidth <= el.clientWidth"))

    def test_confirmations_and_server_actions(self):
        self.page.route(self.path + "/actions", lambda r: self.posts.append(r.request.post_data_json)
                        or r.fulfill(status=409, json={"error": {"code": "action_not_allowed",
                                                                   "message": "Changed"}}))
        for version, (status, action, text) in enumerate([
                ("not_started", "cancel", "Cancel task"),
                ("awaiting_approval", "reject", "Reject plan"),
                ("awaiting_review", "discard", "Discard changes")], 1):
            self.show(status, [action], version=version)
            expect(self.buttons).to_have_text([text])
            self.page.once("dialog", lambda d: d.dismiss())
            self.buttons.click()
            self.assertEqual(len(self.posts), version - 1)
            self.page.once("dialog", lambda d: d.accept())
            with self.page.expect_request(self.path + "/actions"):
                self.buttons.click()
            expect(self.buttons).to_be_enabled()
            self.assertEqual(self.posts[-1]["action"], action)

    def test_stale_then_lost_action_and_old_snapshot(self):
        self.show("awaiting_approval", ["approve", "reject"], version=7)

        def action(route):
            self.posts.append(route.request.post_data_buffer)
            if len(self.posts) == 1:
                self.task.update(version=8, calls=2)
                return route.fulfill(status=409, json={"error": {"code": "stale_task", "message": "Old"}})
            if len(self.posts) == 2:
                return route.abort()
            return route.fulfill(json={"task_id": self.task["task_id"], "version": 9})

        self.page.route(self.path + "/actions", action)
        self.buttons.first.click()
        expect(self.find("#taskInfo")).to_contain_text("2 of 11")
        expect(self.find("#decisionStatus")).to_contain_text("decide again")
        self.assertEqual(len(self.posts), 1)
        self.buttons.first.click()
        expect(self.find("#retryTask")).to_be_visible()
        self.circles.last.click()
        expect(self.find("#projectName")).to_have_text("apple")
        expect(self.find("#retryTask")).to_be_hidden()
        self.circles.first.click()
        with self.page.expect_response(self.path):
            self.find("#retryTask").click()
        expect(self.buttons.first).to_be_disabled()
        self.task.update(version=9, status="running", step="compute", actions=["cancel"])
        expect(self.status).to_contain_text("Compute")
        expect(self.buttons).to_have_text(["Cancel task"])
        self.assertEqual(self.posts[1:], [self.posts[1]] * 2)
        for version, raw in enumerate(self.posts[:2], 7):
            body = json.loads(raw)
            self.assertEqual(UUID(body.pop("action_id")).version, 4)
            self.assertEqual(body, dict(action="approve", version=version))

    def test_modify_drafts_unicode_retry_and_merge(self):
        self.projects[1]["current_task"].update(status="failed", actions=[])
        self.show("merged", [])
        self.input.fill("😀"*16001)
        expect(self.find("#modify .send")).to_be_disabled()
        self.input.fill("😀"*16000)
        expect(self.find("#modify .send")).to_be_enabled()
        self.input.fill("  first")
        self.input.press("Shift+Enter")
        self.input.press_sequentially("second  ")
        self.circles.last.click()
        expect(self.find("#projectName")).to_have_text("apple")
        expect(self.input).to_have_value("")
        self.input.fill("Other")
        self.circles.first.click()
        expect(self.input).to_have_value("  first\nsecond  ")

        def modify(route):
            self.posts.append(route.request.post_data_buffer)
            if len(self.posts) == 1:
                return route.fulfill(status=500, json={"error": {"code": "internal_error"}})
            body = route.request.post_data_json
            self.task.update(task_id=body["task_id"], type="modify", text=body["prompt"],
                             status="queued", actions=["cancel"],
                             waiting_on=dict(name="apple", status="awaiting_review"))
            return route.fulfill(json={"task_id": body["task_id"], "version": 1})

        self.page.route(self.modify, modify)
        self.input.press("Enter")
        expect(self.find("#retryModify")).to_be_visible()
        self.input.press("Enter")
        self.find("#retryModify").click()
        expect(self.find("#taskInfo")).to_contain_text("Waiting on apple")
        expect(self.input).to_have_value("")
        self.assertEqual(self.posts, [self.posts[0]] * 2)
        body = json.loads(self.posts[0])
        self.assertEqual(UUID(body.pop("task_id")).version, 4)
        self.assertEqual(body, {"prompt": "  first\nsecond  "})
        self.task.update(version=11, status="awaiting_review", actions=["merge", "discard"],
                         waiting_on=None, step="review")

        def merge(route):
            self.posts.append(route.request.post_data_json)
            self.task.update(version=13, status="merged", actions=[], tag="merge/" + self.task["task_id"])
            route.fulfill(status=202, json={"task_id": self.task["task_id"], "version": 12})

        self.page.route("**/api/tasks/*/actions", merge)
        self.page.get_by_role("button", name="Merge", exact=True).click()
        expect(self.find("#taskInfo")).to_contain_text(self.task["task_id"])
        expect(self.input).to_be_enabled()
        self.assertEqual(self.posts[-1]["version"], 11)
        self.assertEqual(self.posts[-1]["action"], "merge")

    def test_pause_archive_busy_and_terminal_stop(self):
        self.show("limit_reached", ["wait", "cancel"],
                  error=dict(model="gpt", message="<b>Limit</b>", reset_at="2027-01-01T00:00:00Z"))
        expect(self.find("#taskError")).to_contain_text("GPT · <b>Limit</b>")
        expect(self.find("#taskError")).to_contain_text("Resets")
        expect(self.buttons).to_have_text(["Wait for reset", "Cancel task"])
        self.page.route("**/archive", lambda r: r.fulfill(status=409, json={
            "error": {"code": "project_busy", "message": "Conflict"}}))
        self.page.once("dialog", lambda d: d.accept())
        self.find("#archive").click()
        expect(self.find("#projectStatus")).to_contain_text("Finish the current task")
        self.task.update(version=2, status="failed", actions=[], error=None)
        expect(self.status).to_contain_text("Failed")
        self.assert_no_poll()

    def assert_no_poll(self):
        reads = []
        self.page.on("request", lambda req: reads.append(req.url) if "/api/tasks/" in req.url else None)
        self.page.wait_for_timeout(1200)
        self.assertEqual(reads, [])

    def test_visibility_old_version_and_forbidden(self):
        self.show("running", ["cancel"], version=5)
        self.page.evaluate("""() => {
            window.hide = value => {
                Object.defineProperty(document, 'hidden', {configurable:true, value})
                document.dispatchEvent(new Event('visibilitychange'))
            }
            hide(true)
        }""")
        self.assert_no_poll()
        self.task.update(version=4, status="failed", actions=[])
        self.watch_reply(self.path)
        self.page.evaluate("hide(false)")
        self.page.wait_for_function("window.processed")
        expect(self.status).to_contain_text("Running")
        self.find("#llm").click()
        self.assert_no_poll()
        self.page.route(self.path, lambda r: r.fulfill(status=403))
        self.find("#training").click()
        expect(self.find("#access")).to_be_visible()
        expect(self.status).to_contain_text("Running")
        expect(self.buttons).to_be_disabled()
        self.assert_no_poll()

    def test_late_poll_after_switch(self):
        self.page.evaluate("""() => {
            const parse = Response.prototype.json
            Response.prototype.json = async function() {
                const body = await parse.call(this)
                if (body.task_id) await new Promise(resolve => window.release = resolve)
                return body
            }
        }""")
        self.show("running", ["cancel"])
        self.task.update(version=2, status="failed", actions=[])
        self.page.wait_for_function("() => !!window.release")
        self.circles.last.click()
        expect(self.find("#projectName")).to_have_text("apple")
        self.page.evaluate("() => { release(); return new Promise(requestAnimationFrame) }")
        expect(self.status).to_contain_text("Not started")

    def test_poll_backoff_and_recovery(self):
        # Accelerate scheduled polls only. Leave request deadlines alone.
        self.page.evaluate("""() => {
            const schedule = window.setTimeout
            window.delays = []
            window.setTimeout = (fn, ms, ...args) => {
                if ([1000, 2000, 4000, 8000, 16000, 30000].includes(ms)) {
                    delays.push(ms)
                    ms = 60
                }
                return schedule(fn, ms, ...args)
            }
        }""")
        self.page.route(self.path, lambda r: r.abort(), times=6)
        self.show("running", ["cancel"])
        self.page.wait_for_function("delays.length >= 8")
        self.assertEqual(self.page.evaluate("delays.slice(0, 8)"),
                         [1000, 2000, 4000, 8000, 16000, 30000, 30000, 1000])
        expect(self.find("#pollStatus")).to_be_empty()

    def test_modify_busy_refresh(self):
        self.show("failed", [])
        self.input.fill("Keep draft")
        self.task.update(task_id=str(uuid4()), status="running", actions=["cancel"])
        self.page.route(self.modify, lambda r: r.fulfill(status=409, json={
            "error": {"code": "project_busy", "message": "Busy"}}))
        self.input.press("Enter")
        expect(self.status).to_contain_text("Running")
        expect(self.input).to_be_disabled()
        expect(self.input).to_have_value("Keep draft")

    def test_late_modify_receipt(self):
        # No scheduled reads on the other tab. A misplaced receipt would poll it.
        self.projects[1]["current_task"].update(status="merged", actions=[])
        held = []
        self.page.route(self.modify, lambda route: held.append(route))
        self.show("failed", [])
        self.input.fill("Change the score")
        with self.page.expect_request(self.modify):
            self.input.press("Enter")
        self.circles.last.click()
        expect(self.find("#projectName")).to_have_text("apple")
        body = held[0].request.post_data_json
        self.task.update(task_id=body["task_id"], version=1, type="modify", text=body["prompt"],
                         status="queued", actions=["cancel"])
        self.watch_reply(self.modify)
        self.track_reads()
        held[0].fulfill(status=202, json={"task_id": body["task_id"], "version": 1})
        self.page.wait_for_function("window.processed")
        self.assertEqual(self.page.evaluate("reads"), [])
        expect(self.status).to_contain_text("Merged")
        self.circles.first.click()
        expect(self.status).to_contain_text("Modify · Queued")
        expect(self.input).to_have_value("")

    def refresh_now(self):
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

    def test_lost_decision_advances(self):
        self.show("awaiting_approval", ["approve"], version=7)
        self.page.route(self.path + "/actions", lambda r: r.abort())
        self.buttons.click()
        expect(self.find("#retryTask")).to_be_visible()
        self.task.update(version=8, status="awaiting_review", actions=["merge"])
        self.refresh_now()
        expect(self.buttons).to_have_text(["Merge"])
        expect(self.buttons).to_be_enabled()
        expect(self.find("#retryTask")).to_be_hidden()
        expect(self.find("#decisionStatus")).to_contain_text("Review")

        self.buttons.click()
        expect(self.find("#retryTask")).to_be_visible()
        self.task.update(version=9, status="merged", actions=[])
        self.refresh_now()
        expect(self.status).to_contain_text("Merged")
        expect(self.find("#decisionStatus")).to_be_empty()
        self.input.fill("Next")
        expect(self.find("#modify .send")).to_be_enabled()

    def test_poll_overtakes_lost_decision(self):
        held = []
        self.show("awaiting_approval", ["approve"])
        self.page.route(self.path + "/actions", lambda r: held.append(r))
        with self.page.expect_request(self.path + "/actions"):
            self.buttons.click()
        self.task.update(version=2, status="awaiting_review", actions=["merge"])
        self.refresh_now()
        expect(self.buttons).to_have_text(["Merge"])
        expect(self.buttons).to_be_disabled()
        held[0].abort()
        expect(self.buttons).to_be_enabled()
        expect(self.find("#decisionStatus")).to_contain_text("Review")

    def test_lost_decision_replaced_task(self):
        self.show("awaiting_review", ["merge"], version=5)
        self.page.route(self.path + "/actions", lambda r: r.abort())
        self.buttons.click()
        expect(self.find("#retryTask")).to_be_visible()
        self.show("running", ["cancel"], task_id=str(uuid4()), version=1)
        expect(self.buttons).to_have_text(["Cancel task"])
        expect(self.buttons).to_be_enabled()
        expect(self.find("#decisionStatus")).to_be_empty()

    def lose_modify(self):
        self.show("failed", [])

        def lose(route):
            self.posts.append(route.request.post_data_json)
            route.abort()

        self.page.route(self.modify, lose)
        self.input.fill("Keep draft")
        self.input.press("Enter")
        expect(self.find("#retryModify")).to_be_visible()
        expect(self.input).not_to_be_editable()

    def test_lost_modify_accepted(self):
        self.lose_modify()
        self.task.update(task_id=self.posts[0]["task_id"], status="running", actions=["cancel"])
        expect(self.status).to_contain_text("Running")
        expect(self.input).to_have_value("")
        expect(self.find("#modifyStatus")).not_to_contain_text("uncertain")
        expect(self.find("#retryModify")).to_be_hidden()
        expect(self.buttons).to_be_enabled()
        self.assertEqual(len(self.posts), 1)

    def test_lost_modify_preserves_changed_draft(self):
        self.lose_modify()
        # Simulate a restored form value while the request is held.
        self.input.evaluate("""input => {
            input.value = 'Restored'
            input.dispatchEvent(new Event('input'))
        }""")
        self.show("merged", [], task_id=self.posts[0]["task_id"])
        expect(self.input).to_have_value("Restored")
        expect(self.find("#modify .send")).to_be_enabled()

    def test_lost_modify_other_task(self):
        self.lose_modify()
        self.show("merged", [], task_id=str(uuid4()))
        expect(self.input).to_have_value("Keep draft")
        expect(self.find("#modify .send")).to_be_enabled()
        expect(self.find("#editModify")).to_be_hidden()

    def test_edit_uncertain_modify(self):
        self.lose_modify()
        with self.page.expect_request(self.modify.removesuffix("/tasks")):
            self.find("#editModify").click()
        expect(self.find("#modifyStatus")).to_contain_text("may already have been accepted")
        expect(self.find("#retryModify")).to_be_hidden()
        expect(self.find("#editModify")).to_be_hidden()
        expect(self.input).to_be_editable()
        expect(self.input).to_have_value("Keep draft")
        self.input.fill("Revised")
        expect(self.find("#modify .send")).to_be_enabled()
        self.assertEqual(len(self.posts), 1)

    def test_refresh_rejection_clears_receipt_floor(self):
        self.show("failed", [])

        def accepted(route):
            task_id = route.request.post_data_json["task_id"]
            self.page.route(ORIGIN + "/api/tasks/" + task_id, lambda r: r.fulfill(
                status=404, json={"error": {"code": "not_found", "message": "Missing task"}}))
            route.fulfill(status=202, json=dict(task_id=task_id, version=1))

        self.page.route(self.modify, accepted)
        self.input.fill("New task")
        self.input.press("Enter")
        expect(self.find("#pollStatus")).to_have_text("Missing task")
        expect(self.find("#modifyStatus")).to_be_empty()
        expect(self.input).to_be_editable()
        # A lingering receipt floor would reject this project snapshot.
        self.show("failed", [], version=2, calls=3)
        expect(self.find("#taskInfo")).to_contain_text("3 of 11")

    def test_project_refresh_rejection_clears_reload(self):
        self.show("failed", [])
        self.page.route(self.modify, lambda r: r.fulfill(status=409, json={
            "error": {"code": "project_busy", "message": "Busy"}}), times=1)
        self.page.route(self.modify.removesuffix("/tasks"), lambda r: r.fulfill(
            status=404, json={"error": {"code": "not_found", "message": "Missing project"}}))
        self.input.fill("Change")
        self.input.press("Enter")
        expect(self.find("#pollStatus")).to_have_text("Missing project")
        expect(self.input).to_be_editable()
        expect(self.find("#modify .send")).to_be_enabled()
        self.track_reads()
        self.refresh_now()
        # Training results refresh independently when the page becomes visible.
        project = "/api/projects/" + self.task["project_id"]
        reads = self.page.evaluate("reads")
        self.assertEqual([url for url in reads if url == project or url.startswith("/api/tasks/")], [])

    def test_late_receipt_after_newer_project_snapshot(self):
        held = []
        self.show("failed", [])
        self.page.route(self.modify, lambda route: held.append(route))
        self.input.fill("Sent")
        with self.page.expect_request(self.modify):
            self.input.press("Enter")
        sent = held[0].request.post_data_json
        self.show("merged", [], task_id=str(uuid4()))
        expect(self.status).to_contain_text("Merged")
        expect(self.input).not_to_be_editable()
        expect(self.find("#modify .send")).to_be_disabled()
        self.watch_reply(self.modify)
        held[0].fulfill(status=202, json=dict(task_id=sent["task_id"], version=1))
        self.page.wait_for_function("window.processed")
        expect(self.input).to_have_value("")
        expect(self.input).to_be_editable()
        expect(self.status).to_contain_text("Merged")

    def test_failed_writers_and_handoffs(self):
        def failed(who, why, layer="visual", number=1):
            return dict(step=layer, round=number, model=who, status="failed",
                        error=dict(model=who, message=why, code="refused"))

        steps = [
            failed("gpt", "Earlier round", number=0),
            dict(step="visual", round=0, model="claude", status="completed"),
            failed("claude", "Other layer", layer="compute"),
            dict(step="compute", round=1, model="gpt", status="completed"),
            dict(step="visual", round=1, model="gpt", status="interrupted"),
            failed("gpt", "<b>Cannot edit</b>"),
            dict(step="visual", round=1, model="claude", status="interrupted"),
            failed("claude", "Missing context"),
            failed("gemini", "Declined"),
        ]
        self.show("failed", [], step="visual", round=1, steps=steps, calls=14, call_limit=15,
                  error=dict(code="all_writers_failed", message="All three failed.", model=None))
        expect(self.find("#taskInfo")).to_contain_text("14 of 15 calls")
        self.assertEqual(self.find("#taskError").text_content(),
                         "All three failed.\nGPT · <b>Cannot edit</b>\nClaude · Missing context\nGemini · Declined")
        self.find("summary").filter(has_text="Steps").click()
        lines = self.find('pre[aria-label="Steps"]').text_content().splitlines()
        self.assertEqual([line for line in lines if line.startswith("Handoff")], [
            "Handoff · GPT to Claude", "Handoff · Claude to GPT",
            "Handoff · GPT to Claude", "Handoff · Claude to Gemini"])
        self.assertEqual(lines[-6:], [
            "Fix round 1 · Visual · GPT · Failed · <b>Cannot edit</b>",
            "Handoff · GPT to Claude",
            "Fix round 1 · Visual · Claude · Interrupted",
            "Fix round 1 · Visual · Claude · Failed · Missing context",
            "Handoff · Claude to Gemini",
            "Fix round 1 · Visual · Gemini · Failed · Declined"])

    def test_crossings_and_live_votes(self):
        self.page.set_viewport_size({"width": 320, "height": 700})
        reason = "<img src=x>" + "a" * 989
        steps = [
            dict(step="compute", round=0, model="claude", status="failed",
                 crossing=dict(status="denied", reason=reason, paths=["frontend/a.js", "frontend/b.js"]),
                 error=dict(model="claude", message="Permission denied")),
            dict(step="vote", round=0, model="gpt", proposal=0, status="completed",
                 vote=dict(vote="no", reason="<i>Too broad</i>")),
            dict(step="compute", round=0, model="gpt", status="completed"),
            dict(step="visual", round=0, model="gpt", status="waiting",
                 crossing=dict(status="pending", reason="Update metric", paths=["metrics.py"])),
            dict(step="vote", round=0, model="claude", proposal=3, status="interrupted"),
            dict(step="vote", round=0, model="claude", proposal=3, status="running"),
        ]
        self.show("running", ["cancel"], step="vote", steps=steps, calls=8, call_limit=14)
        expect(self.status).to_contain_text("Vote")
        self.find("summary").filter(has_text="Steps").press("Enter")
        body = self.find('pre[aria-label="Steps"]')
        expect(body).to_be_visible()
        history = body.text_content()
        self.assertIn("Crossing · Claude · Denied\n" + reason +
                      "\nOutside paths\n  frontend/a.js\n  frontend/b.js\n"
                      "Vote · GPT · No · <i>Too broad</i>\nGemini · Not asked\nHandoff · Claude to GPT", history)
        self.assertIn("Crossing · GPT · Pending\nUpdate metric\nOutside paths\n  metrics.py\n"
                      "Vote · Claude · Interrupted\nVote · Claude · Running\nGemini · Not yet asked", history)
        expect(self.find("#artifacts img, #artifacts i")).to_have_count(0)
        self.assertTrue(self.find("#barrack").evaluate("el => el.scrollWidth <= el.clientWidth"))
        body.evaluate("el => el.scrollTop = 80")
        steps[-1].update(status="completed", vote=dict(vote="yes", reason="Matches the plan"))
        steps.append(dict(step="vote", round=0, model="gemini", proposal=3, status="failed",
                          error=dict(model="gemini", message="<b>Invalid reply</b>")))
        steps[3]["crossing"]["status"] = "denied"
        steps[3].update(status="failed", error=dict(model="gpt", message="Denied"))
        self.task.update(version=2, step="visual", calls=9, call_limit=16)
        expect(self.find("#taskInfo")).to_contain_text("9 of 16 calls")
        expect(body).to_be_visible()
        self.assertEqual(body.evaluate("el => el.scrollTop"), 80)
        second = body.text_content().split("Crossing · GPT · Denied")[1]
        self.assertIn("Vote · Claude · Yes · Matches the plan\nVote · Gemini · Failed · <b>Invalid reply</b>", second)
        self.assertNotIn("Not asked", second)

    def test_audit_uses_completed_record_for_report_head(self):
        steps = [
            dict(step="audit", model="gemini", status="completed", round=0, head="a"),
            dict(step="compute", model="gemini", status="completed", round=1, head="b"),
            dict(step="audit", model="claude", status="completed", round=1, head="b"),
        ]
        self.show("awaiting_review", ["merge"], steps=steps, step="review", round=1,
                  audit=dict(head="b", verdict="pass", findings=[]))
        caption = self.find("summary").filter(has_text="Audit")
        expect(caption).to_contain_text("Audited by Claude · Gemini wrote part of this change")
        self.show("awaiting_review", ["merge"], task_id=str(uuid4()), steps=steps,
                  step="review", audit=dict(head="a", verdict="pass", findings=[]))
        expect(caption).to_contain_text("Audited by Gemini")
        expect(caption).not_to_contain_text("Gemini wrote")

    def test_minor_commit_keeps_auditor(self):
        steps = [dict(step="audit", model="gemini", status="completed", round=0, head="a"),
                 dict(step="minor", model=None, status="completed", round=0, head="b")]
        self.show("merged", [], steps=steps, automatic=True, audit=dict(head="b", verdict="pass", findings=[]))
        expect(self.find("#artifacts")).to_contain_text("Audited by Gemini")

    def test_approved_and_cancelled_crossings(self):
        self.show("cancelled", [], step="vote", steps=[
            dict(step="compute", round=0, model="claude", status="completed",
                 crossing=dict(status="approved", reason="Sync chart", paths=["frontend/chart.js"])),
            dict(step="vote", round=0, model="gpt", proposal=0, status="completed",
                 vote=dict(vote="yes", reason="Correct field")),
            dict(step="vote", round=0, model="gemini", proposal=0, status="completed",
                 vote=dict(vote="yes", reason="Required")),
            dict(step="visual", round=0, model="gpt", status="cancelled",
                 crossing=dict(status="cancelled", reason="Sync data", paths=["data.py"])),
            dict(step="vote", round=0, model="claude", proposal=3, status="cancelled"),
        ])
        self.find("summary").filter(has_text="Steps").click()
        history = self.find('pre[aria-label="Steps"]').text_content()
        first, second = history.split("Crossing · GPT · Cancelled")
        self.assertIn("Crossing · Claude · Approved", first)
        self.assertIn("Vote · GPT · Yes · Correct field\nVote · Gemini · Yes · Required", first)
        self.assertNotIn("Not asked", first)
        self.assertIn("Vote · Claude · Cancelled\nGemini · Not asked", second)
