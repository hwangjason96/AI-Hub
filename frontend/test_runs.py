"""Training browser checks. Run python -m unittest test_runs."""
import json
from uuid import UUID, uuid4

from playwright.sync_api import expect

from test_barrack import BarrackPage, ORIGIN

NOW = "2026-12-31T10:00:00Z"
SPLIT = dict(validation_start="2026-11-01", final_start="2026-12-01", end="2027-01-01")
LITERAL = "<img src=x> https://example.org"


def summary(run):
    return {key: run[key] for key in (
        "run_id", "project_id", "version", "created_at", "head", "device", "base_model",
        "status", "validation", "final", "actions")}


def final_job(status, value=None):
    return dict(status=status, value=value, action_id=str(uuid4()), created_at=NOW,
                started_at=NOW, finished_at=NOW if value is not None else None, error=None)


class RunTests(BarrackPage):
    def setUp(self):
        super().setUp()
        self.pid = self.projects[0]["project_id"]
        self.projects[0]["current_task"].update(status="merged", actions=[])
        self.base = ORIGIN + "/api/projects/" + self.pid + "/runs"
        self.runs = []
        self.pages = []
        self.reason = None
        self.main = dict(device="cpu", base_model=None)
        self.circles = self.find("#circles button")
        self.train = self.find("#train")
        self.stop = self.find("#stopRun")
        self.final = self.find("#scoreFinal")
        self.rows = self.find("#runList button")
        self.page.route(self.base + "**", self.listing)
        self.page.route(ORIGIN + "/api/runs/*", self.snapshot)

    def add(self, **changes):
        run = dict(run_id=str(uuid4()), project_id=self.pid, version=4, created_at=NOW, updated_at=NOW,
                   started_at=NOW, finished_at=NOW, status="completed", head="a"*40, device="cpu",
                   base_model=None, model_id=None, released=None, peak_vram_mib=None,
                   config=dict(data="dated_csv", settings=dict(seed=12, note=LITERAL)),
                   score=self.projects[0]["score"], split=SPLIT, data_id="c"*64, attempt=2,
                   metrics=[dict(step=3, loss=.5)], metrics_count=1, output=None, truncated=False,
                   weights=dict(bytes=2048, sha256="b"*64), validation=0, final=None,
                   prior_finals=3, error=None, actions=["final"])
        run.update(changes)
        if run["device"] == "cuda":
            run["config"].update(device="cuda", base_model=run["base_model"])
        self.runs.append(run)
        return run

    def listing(self, route):
        self.assertEqual(route.request.method, "GET")
        self.pages.append(route.request.url)
        offset = 0
        if route.request.url != self.base:
            self.assertEqual(route.request.url, self.base + "?before=" + self.runs[19]["run_id"])
            offset = 20
        rows = [summary(run) for run in self.runs]
        active = next((r for r in rows if "stop" in r["actions"]), None)
        route.fulfill(json=dict(ready=not self.reason, reason=self.reason, active=active,
                                device=None if self.reason else self.main["device"],
                                base_model=None if self.reason else self.main["base_model"],
                                runs=rows[offset:offset+20],
                                next=rows[offset+19]["run_id"] if len(rows) > offset+20 else None))

    def snapshot(self, route):
        rid = route.request.url.split("/")[-1]
        route.fulfill(json=next(run for run in self.runs if run["run_id"] == rid))

    def show(self):
        self.circles.first.click()
        expect(self.find("#projectName")).to_have_text("Alpha")
        expect(self.find("#runRead")).to_be_empty()

    def test_unavailable_then_merge_and_stage_four(self):
        self.reason = dict(code="training_missing", message="Ask Modify " + LITERAL)
        task = self.projects[0]["current_task"]
        task.update(status="awaiting_review", actions=["merge"])
        self.show()
        expect(self.find("#availability")).to_contain_text(LITERAL)
        expect(self.find("#trainDevice")).to_be_empty()
        expect(self.train).to_be_disabled()
        expect(self.find("#results img")).to_have_count(0)
        self.reason = None
        task.update(status="merged", actions=[], version=2)
        expect(self.train).to_be_enabled()
        expect(self.find("#historyStatus")).to_have_text("No runs yet.")
        self.circles.last.click()
        expect(self.find("#runRead")).to_contain_text("aren’t available")
        expect(self.find("#currentTask")).to_contain_text("Not started")
        expect(self.train).to_be_disabled()
        self.find("#llm").click()
        expect(self.find("#chat textarea")).to_be_enabled()

    def test_train_lost_retry_switch_poll_and_completion(self):
        def start(route):
            if route.request.method == "GET":
                return self.listing(route)
            self.posts.append(route.request.post_data_buffer)
            if len(self.posts) == 1:
                return route.abort()
            rid = route.request.post_data_json["run_id"]
            self.add(run_id=rid, status="training", version=2, actions=["stop"], validation=None)
            route.fulfill(json=dict(run_id=rid, version=1))

        self.page.route(self.base, start)
        self.show()
        self.train.press("Enter")
        expect(self.find("#retryRun")).to_be_visible()
        self.circles.last.click()
        expect(self.find("#projectName")).to_have_text("apple")
        expect(self.find("#retryRun")).to_be_hidden()
        self.circles.first.click()
        self.find("#retryRun").click()
        expect(self.find("#runState")).to_contain_text("Training")
        self.assertEqual(self.posts, [self.posts[0]]*2)
        body = json.loads(self.posts[0])
        self.assertEqual(set(body), {"run_id"})
        self.assertEqual(UUID(body["run_id"]).version, 4)
        expect(self.train).to_be_disabled()
        expect(self.stop).to_be_enabled()
        count = len(self.pages)
        self.runs[0].update(status="completed", version=3, validation=-.75, actions=["final"])
        expect(self.find("#scores")).to_contain_text("Validation -0.75")
        expect(self.train).to_be_enabled()
        expect(self.stop).to_be_hidden()
        self.assertGreater(len(self.pages), count)
        expect(self.rows).to_contain_text("Completed")

    def test_lost_responses_after_train_and_final_acceptance(self):
        old = self.add()

        def start(route):
            if route.request.method == "GET":
                return self.listing(route)
            run = self.add(run_id=route.request.post_data_json["run_id"], head="b"*40)
            self.runs[:] = [run, old]
            route.abort()

        def score(route):
            job = final_job("completed", .75)
            job["action_id"] = route.request.post_data_json["action_id"]
            self.runs[0].update(version=6, final=job, actions=[])
            route.abort()

        self.page.route(self.base, start)
        self.page.route("**/final", score)
        self.show()
        self.train.click()
        expect(self.find("#runState")).to_contain_text("bbbbbbbb")
        expect(self.train).to_be_enabled()
        expect(self.final).to_be_enabled()
        expect(self.find("#retryRun")).to_be_hidden()
        self.page.once("dialog", lambda d: d.accept())
        self.final.click()
        expect(self.find("#scores")).to_contain_text("Final 0.75")
        expect(self.train).to_be_enabled()
        expect(self.find("#retryRun")).to_be_hidden()
        expect(self.find("#runNotice")).to_be_empty()

    def return_after_new_runs(self, count, run, **changes):
        self.circles.last.click()
        expect(self.find("#projectName")).to_have_text("apple")
        run.update(version=5, **changes)
        for _ in range(count):
            self.add(head="d"*40)
        self.runs.reverse()
        self.show()
        expect(self.find("#runState")).to_contain_text("dddddddd")
        expect(self.train).to_be_enabled()
        expect(self.final).to_be_enabled()
        expect(self.find("#retryRun")).to_be_hidden()

    def test_uncertain_final_superseded_beyond_first_page(self):
        run = self.add()
        self.page.route("**/final", lambda r: r.abort())
        self.show()
        self.page.once("dialog", lambda d: d.accept())
        self.final.click()
        expect(self.find("#retryRun")).to_be_visible()
        self.return_after_new_runs(20, run, prior_finals=4)
        expect(self.find("#runNotice")).to_contain_text("Run changed")

    def check_stop_return(self, count):
        run = self.add(status="training", actions=["stop"])
        self.page.route("**/stop", lambda r: r.abort())
        self.show()
        self.stop.click()
        expect(self.find("#retryRun")).to_be_visible()
        self.return_after_new_runs(count, run, status="stopped", actions=[])
        expect(self.find("#runNotice")).to_be_empty()

    def test_uncertain_stop_in_history(self):
        self.check_stop_return(1)

    def test_uncertain_stop_beyond_first_page(self):
        self.check_stop_return(20)

    def test_new_merged_task_refreshes_training(self):
        self.reason = dict(code="training_missing", message="Missing training")
        self.show()
        expect(self.train).to_be_disabled()
        self.page.route("**/projects/*/tasks", lambda r: r.abort())
        prompt = self.find("#modify textarea")
        prompt.fill("Add training")
        prompt.press("Enter")
        expect(self.find("#retryModify")).to_be_visible()
        self.reason = None
        self.projects[0]["current_task"].update(task_id=str(uuid4()), type="modify")
        expect(self.find("#currentTask")).to_contain_text("Modify · Merged")
        expect(self.train).to_be_enabled()
        expect(self.find("#availability")).to_be_empty()

    def test_disjoint_history_refresh(self):
        self.add()
        self.show()
        self.find("#llm").click()
        for _ in range(21):
            self.add()
        self.runs.reverse()
        self.find("#training").click()
        expect(self.find("#older")).to_be_visible()
        expect(self.rows).to_have_count(20)
        self.find("#older").click()
        expect(self.rows).to_have_count(22)
        expect(self.find("#older")).to_be_hidden()

    def test_compact_numbers_and_exact_table(self):
        points = [dict(step=1, loss=1.0300000000000002), dict(step=2, loss=.123456789)]
        self.add(metrics=points, metrics_count=2, validation=-.000000123456,
                 final=final_job("completed", 12345678), actions=[])
        self.show()
        expect(self.find("#ticks text")).to_have_text(["0.1235", "1", "1.03", "2"])
        expect(self.find("#lossSummary")).to_have_text(
            "First loss 1.03 at step 1 · Latest 0.1235 at step 2 · Lowest 0.1235 at step 2")
        scores = "Validation -1.235e-7 · Final 1.235e+7"
        expect(self.find("#scores")).to_have_text(scores)
        expect(self.rows.first).to_contain_text(scores)
        expect(self.find("#values tbody td")).to_have_text(["1", "1.0300000000000002", "2", "0.123456789"])

    def test_loss_title_clear_of_top_tick(self):
        self.page.set_viewport_size(dict(width=1600, height=900))
        self.add(metrics=[dict(step=1, loss=0), dict(step=2, loss=1.0300000000000002)], metrics_count=2)
        self.show()
        title = self.find("#loss text").first.bounding_box()
        tick = self.find("#ticks text").nth(2).bounding_box()
        self.assertGreater(tick["y"] - title["y"] - title["height"], 4)

    def test_chart_cases(self):
        cases = [[], [0], [-1, -1], [-4, -3, -6], [1.79e308, 0, -1.79e308]]
        for i, losses in enumerate(cases):
            points = [dict(step=step, loss=loss) for step, loss in zip([1, 2, 101], losses)]
            self.add(head=str(i)*40, metrics=points, metrics_count=1001 if i == 4 else len(points))
        self.show()
        expect(self.find("#lossSummary")).to_contain_text("No loss")
        expect(self.find("#loss")).to_be_hidden()
        for i, losses in enumerate(cases[1:], 1):
            self.rows.nth(i).press("Enter")
            expect(self.find("#runState")).to_contain_text(str(i)*8)
            expect(self.find("#loss")).to_be_visible()
            expect(self.find("#loss text").first).to_have_text("Loss")
            expect(self.find("#loss text").nth(1)).to_have_text("Step")
            expect(self.find("#lossSummary")).to_contain_text("Lowest " + str(min(losses)))
            points = self.find("#loss polyline").evaluate("""el =>
                Array.from(el.points, p => [p.x, p.y])""")
            self.assertEqual(len(points), len(losses))
            self.assertTrue(all(0 <= x <= 400 and 0 <= y <= 190 for x, y in points))
            if i == 1:
                expect(self.find("#loss circle")).to_be_visible()
            if i == 2:
                self.assertEqual(points[0][1], points[1][1])
            if i >= 3:
                self.assertAlmostEqual(points[1][0] - points[0][0], 2.86, places=3)
        expect(self.find("#lossSummary")).to_contain_text("Sampled")
        expect(self.find("#lossSummary")).to_contain_text("3 of 1001")
        self.find("#values summary").press("Enter")
        expect(self.find("#values tbody tr")).to_have_count(3)
        expect(self.find("#values tbody tr").last).to_contain_text("101")

    def test_gpu_queue_phone_and_stop(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.main.update(device="cuda", base_model="M"*64)
        self.add(device="cuda", base_model="W"*64, status="queued", actions=["stop"],
                 validation=None, weights=None, split=None, metrics=[], metrics_count=0)
        self.add()
        self.show()
        expect(self.find("#trainDevice")).to_have_text("Graphics card · " + "M"*64)
        expect(self.find("#activeRun")).to_have_text("Queued · aaaaaaaa · Graphics card · " + "W"*64)
        expect(self.rows.first).to_contain_text("Graphics card · " + "W"*64)
        expect(self.rows.last).to_contain_text("CPU")
        expect(self.find("#runError")).to_be_empty()
        expect(self.find("#runNotice")).to_be_empty()
        self.find("#snapshot summary").filter(has_text="Run details").press("Enter")
        expect(self.find("#runInfo")).not_to_contain_text("Sampled peak")
        for selector in ("#barrack", "#runBar", "#runInfo", "#runList"):
            self.assertTrue(self.find(selector).evaluate("el => el.scrollWidth <= el.clientWidth"), selector)
        self.stop_job("training")

    def test_undated_adapter(self):
        self.add(device="cuda", base_model="Base", split=None, prior_finals=0, actions=[],
                 config=dict(data="synthetic", settings={}), released="2025-04-29")
        self.show()
        expect(self.find("#runInfo")).to_contain_text("Base model released 2025-04-29")
        expect(self.find("#runInfo")).not_to_contain_text("cannot prove")

    def test_adapter_details_and_final_warning(self):
        run = self.add(device="cuda", base_model="Qwen3-8B-4bit", released="2025-04-29",
                       model_id="e"*64, peak_vram_mib=12600)
        self.show()
        expect(self.find("#trainDevice")).to_have_text("CPU")
        self.find("#snapshot summary").filter(has_text="Run details").press("Enter")
        warning = ("cannot prove what the base model has read", "predates the events")
        for text in ("Graphics card · Qwen3-8B-4bit", "8 GiB RAM", "14 GiB video memory above idle",
                     "Sampled peak video memory", "12600 MiB", "e"*64, "2025-04-29",
                     "Adapter weights 2048 bytes", *warning):
            expect(self.find("#runInfo")).to_contain_text(text)
        messages = []
        self.page.once("dialog", lambda d: messages.append(d.message) or d.dismiss())
        self.final.click()
        for text in (*warning, run["run_id"], SPLIT["final_start"], SPLIT["end"], "dates: 3", "independent check"):
            self.assertIn(text, messages[0])

    def test_gpu_errors_and_standalone_weights(self):
        def reject(route):
            if route.request.method == "GET":
                return self.listing(route)
            route.fulfill(status=409, json=dict(error=dict(code=code, message=code + LITERAL)))

        self.main.update(device="cuda")
        self.add(device="cuda", final=dict(final_job("failed"), error=dict(code="model_changed",
                 message="Base changed.")), actions=[], peak_vram_mib=0)
        self.add(device="cuda", status="failed", actions=[], validation=None, weights=None,
                 error=dict(code="gpu_busy", message="Card busy."))
        self.page.route(self.base, reject)
        self.show()
        expect(self.find("#trainDevice")).to_have_text("Graphics card")
        expect(self.find("#runError")).to_have_text("Base changed.")
        expect(self.find("#runInfo")).to_contain_text("Weights 2048 bytes")
        expect(self.find("#runInfo")).to_contain_text("0 MiB")
        expect(self.find("#runInfo")).not_to_contain_text("release date")
        self.rows.last.press("Enter")
        expect(self.find("#runError")).to_have_text("Card busy.")
        for code in ("gpu_unavailable", "model_missing", "invalid_model", "model_changed"):
            self.train.click()
            expect(self.find("#runNotice")).to_have_text(code + LITERAL)

    def test_phone_output_and_details(self):
        self.page.set_viewport_size({"width": 320, "height": 700})
        self.add(output="cpuinfo warning " + LITERAL, truncated=True, final=final_job("completed", -2), actions=[])
        self.show()
        expect(self.find("#metric")).to_contain_text("<i>loss</i> · lower is better")
        expect(self.find("#scores")).to_have_text("Validation 0 · Final -2")
        for name in ("Run details", "Settings", "Training output"):
            self.find("#snapshot summary").filter(has_text=name).press("Enter")
        for text in ("CPU", "6 GiB RAM", "Weights 2048 bytes", "Attempt 2", "a"*40, "2048 bytes", "b"*64, *SPLIT.values()):
            expect(self.find("#runInfo")).to_contain_text(text)
        expect(self.find("#output")).to_contain_text("cpuinfo warning " + LITERAL)
        expect(self.find("#diagnostics summary")).to_contain_text("truncated")
        expect(self.find("#runError")).to_be_empty()
        expect(self.find("#settings")).to_contain_text(LITERAL)
        expect(self.find("#results img, #results i, #results a")).to_have_count(0)
        self.assertTrue(self.find("#barrack").evaluate("el => el.scrollWidth <= el.clientWidth"))
        self.assertTrue(self.find("#results").evaluate("""el =>
            el.getBoundingClientRect().top >= el.previousElementSibling.getBoundingClientRect().bottom"""))

    def test_history_pages_and_training_stop(self):
        self.add(status="validating", actions=["stop"], validation=None)
        for _ in range(20):
            self.add(head="d"*40)
        self.show()
        expect(self.rows).to_have_count(20)
        self.find("#older").press("Enter")
        expect(self.rows).to_have_count(21)
        expect(self.find("#older")).to_be_hidden()
        self.rows.last.press("Enter")
        expect(self.find("#runState")).to_contain_text("dddddddd")
        expect(self.final).to_be_disabled()
        expect(self.find("#activeRun")).to_contain_text("Validating")
        self.stop_job("training")
        expect(self.find("#runState")).to_contain_text("dddddddd")
        expect(self.rows).to_have_count(21)
        expect(self.rows.first).to_contain_text("Stopped")

    def stop_job(self, target):
        run = self.runs[0]

        def stop(route):
            self.posts.append(route.request.post_data_json)
            (run["final"] or run).update(status="stopped")
            run.update(version=run["version"]+1, actions=[])
            route.fulfill(status=202, json=dict(run_id=run["run_id"], version=run["version"]))

        self.page.route(ORIGIN + "/api/runs/" + run["run_id"] + "/stop", stop)
        self.stop.click()
        expect(self.stop).to_be_hidden()
        expect(self.train).to_be_enabled()
        self.assertEqual(set(self.posts[-1]), {"action_id", "target"})
        self.assertEqual(self.posts[-1]["target"], target)
        self.assertEqual(UUID(self.posts[-1]["action_id"]).version, 4)

    def test_final_confirmation_poll_and_stop(self):
        run = self.add()
        messages = []

        def score(route):
            self.posts.append(route.request.post_data_json)
            run.update(final=final_job("queued"), actions=["stop"], version=5)
            route.fulfill(status=202, json=dict(run_id=run["run_id"], version=5))

        self.page.route("**/final", score)
        self.show()
        self.page.once("dialog", lambda d: messages.append(d.message) or d.dismiss())
        self.final.click()
        for text in (run["run_id"], SPLIT["final_start"], SPLIT["end"], "dates: 3", "independent check"):
            self.assertIn(text, messages[0])
        self.assertNotIn("release date", messages[0])
        self.assertFalse(self.posts)
        self.page.once("dialog", lambda d: d.accept())
        self.final.click()
        expect(self.find("#activeRun")).to_contain_text("Final · Queued")
        self.assertEqual(set(self.posts[0]), {"action_id", "version"})
        self.assertEqual(self.posts[0]["version"], 4)
        self.assertEqual(UUID(self.posts[0]["action_id"]).version, 4)
        run.update(version=6, final=final_job("scoring_final"))
        expect(self.find("#runState")).to_contain_text("Scoring final")
        expect(self.train).to_be_disabled()
        self.stop_job("final")
        expect(self.find("#scores")).to_contain_text("Validation 0")
        expect(self.find("#runState")).to_contain_text("Final · Stopped")
        expect(self.final).to_be_hidden()

    def test_stale_then_busy(self):
        run = self.add()

        def reject(route):
            self.posts.append(route.request.post_data_json)
            if len(self.posts) == 1:
                run.update(version=5, prior_finals=17)
                code = "stale_run"
            else:
                self.add(status="training", actions=["stop"], head="b"*40)
                code = "run_busy"
            route.fulfill(status=409, json={"error": dict(code=code, message=code + LITERAL)})

        self.page.route("**/final", reject)
        self.show()
        messages = []
        for code in ("stale_run", "run_busy"):
            self.page.once("dialog", lambda d: messages.append(d.message) or d.accept())
            self.final.click()
            expect(self.find("#runNotice")).to_have_text(code + LITERAL)
        expect(self.stop).to_be_enabled()
        self.assertEqual([post["version"] for post in self.posts], [4, 5])
        self.assertIn("dates: 17", messages[1])
        expect(self.final).to_be_disabled()
        expect(self.train).to_be_disabled()
        expect(self.find("#runNotice img")).to_have_count(0)

    def test_focus_scroll_and_stale_poll(self):
        points = [dict(step=i, loss=-i) for i in range(1, 80)]
        run = self.add(status="training", actions=["stop"], metrics=points, metrics_count=len(points))
        self.show()
        self.find("#values summary").press("Enter")
        box = self.find("#values div")
        box.focus()
        box.evaluate("el => el.scrollTop = 150")
        run.update(version=5, metrics=points + [dict(step=80, loss=-80)], metrics_count=80)
        expect(self.find("#lossSummary")).to_contain_text("Latest -80")
        expect(box).to_be_focused()
        self.assertEqual(box.evaluate("el => el.scrollTop"), 150)
        url = ORIGIN + "/api/runs/" + run["run_id"]
        self.page.route(url, lambda r: r.fulfill(json=dict(run, version=3, metrics=[])), times=1)
        expect(self.find("#runRead")).to_contain_text("Waiting")
        expect(self.find("#lossSummary")).to_contain_text("Latest -80")
        expect(box).to_be_focused()

    def test_receipt_floor_and_final_completion(self):
        run = self.add()
        url = ORIGIN + "/api/runs/" + run["run_id"]
        self.show()
        old = dict(run, version=5, final=final_job("queued"), actions=["stop"])

        def score(route):
            run.update(version=6, final=final_job("scoring_final"), actions=["stop"])
            route.fulfill(json=dict(run_id=run["run_id"], version=6))

        self.page.route(url + "/final", score)
        self.page.route(url, lambda r: r.fulfill(json=old), times=1)
        self.page.once("dialog", lambda d: d.accept())
        self.final.click()
        expect(self.find("#runRead")).to_contain_text("Waiting")
        expect(self.find("#runState")).not_to_contain_text("Queued")
        expect(self.final).to_be_disabled()
        run.update(version=7, final=final_job("completed", 0), actions=[])
        expect(self.find("#scores")).to_contain_text("Final 0")
        expect(self.train).to_be_enabled()

    def test_late_snapshot_after_selection_and_project_switch(self):
        self.add()
        other = self.add(head="b"*40)
        self.show()
        self.page.evaluate("""id => {
            const parse = Response.prototype.json
            Response.prototype.json = async function() {
                const body = await parse.call(this)
                if (body.run_id === id) await new Promise(resolve => window.release = resolve)
                return body
            }
        }""", other["run_id"])
        for switch in (False, True):
            self.rows.last.click()
            self.page.wait_for_function("() => !!window.release")
            if switch:
                self.circles.last.click()
                expect(self.find("#projectName")).to_have_text("apple")
            else:
                self.rows.first.click()
                expect(self.find("#runState")).to_be_visible()
            self.page.evaluate("""() => {
                release()
                window.release = null
                return new Promise(requestAnimationFrame)
            }""")
            if switch:
                expect(self.find("#snapshot")).to_be_hidden()
                expect(self.rows).to_have_count(0)
            else:
                expect(self.find("#runState")).to_contain_text("aaaaaaaa")

    def assert_no_run_reads(self):
        reads = []

        def record(request):
            if request.method == "GET" and (request.url.startswith(self.base) or "/api/runs/" in request.url):
                reads.append(request.url)

        self.page.on("request", record)
        self.page.wait_for_timeout(2300)  # Longer than one active poll interval.
        self.page.remove_listener("request", record)
        self.assertEqual(reads, [])

    def test_archive_run_busy_and_forbidden_on_return(self):
        self.add(status="training", actions=["stop"])
        self.show()
        self.page.route("**/archive", lambda r: r.fulfill(status=409, json={
            "error": dict(code="project_busy", message="Busy")}))
        self.page.once("dialog", lambda d: d.accept())
        self.find("#archive").click()
        expect(self.find("#projectStatus")).to_contain_text("training")
        expect(self.stop).to_be_enabled()
        self.find("#llm").click()
        self.assert_no_run_reads()
        self.page.route(self.base, lambda r: r.fulfill(status=403))
        self.find("#training").click()
        expect(self.find("#access")).to_be_visible()
        expect(self.stop).to_be_disabled()
        expect(self.find("#archive")).to_be_disabled()
        self.assert_no_run_reads()

    def test_active_final_outside_page_and_visibility(self):
        for _ in range(20):
            self.add()
        run = self.add(head="f"*40, actions=["stop"], final=final_job("scoring_final"))
        self.show()
        expect(self.find("#runState")).to_contain_text("ffffffff")
        expect(self.rows).to_have_count(20)
        self.rows.first.click()
        expect(self.find("#runState")).to_contain_text("aaaaaaaa")
        expect(self.final).to_be_disabled()
        self.find("#viewActive").press("Enter")
        expect(self.find("#runState")).to_contain_text("ffffffff")
        self.page.evaluate("""() => {
            window.hide = value => {
                Object.defineProperty(document, 'hidden', {configurable: true, value})
                document.dispatchEvent(new Event('visibilitychange'))
            }
            hide(true)
        }""")
        count = len(self.pages)
        run.update(version=5, actions=[], final=final_job("completed", 1.5))
        self.assert_no_run_reads()
        self.page.evaluate("hide(false)")
        expect(self.find("#scores")).to_contain_text("Final 1.5")
        self.assertGreater(len(self.pages), count)

    def test_lost_stop_retry_reuses_training_request(self):
        run = self.add(status="training", actions=["stop"])

        def stop(route):
            self.posts.append(route.request.post_data_buffer)
            if len(self.posts) == 1:
                return route.abort()
            run.update(status="completed", version=6, final=final_job("scoring_final"))
            route.fulfill(status=409, json={"error": dict(code="action_not_allowed", message="Already finished")})

        self.page.route("**/stop", stop)
        self.show()
        self.stop.click()
        self.find("#retryRun").click()
        expect(self.find("#activeRun")).to_contain_text("Scoring final")
        expect(self.find("#runNotice")).to_contain_text("Already finished")
        self.assertEqual(self.posts, [self.posts[0]]*2)
        self.assertEqual(json.loads(self.posts[1])["target"], "training")
        expect(self.stop).to_be_enabled()

    def test_uncertain_training_stop_clears_when_final_starts(self):
        run = self.add(status="training", actions=["stop"])
        self.page.route("**/stop", lambda route: route.abort())
        self.show()
        self.stop.click()
        expect(self.find("#retryRun")).to_be_visible()
        run.update(status="completed", version=6, final=final_job("scoring_final"))
        expect(self.find("#activeRun")).to_contain_text("Scoring final")
        expect(self.find("#retryRun")).to_be_hidden()
        self.stop_job("final")

    def test_backoff_and_reconnect(self):
        self.add(status="training", actions=["stop"])
        self.page.evaluate("""() => {
            const schedule = window.setTimeout
            window.delays = []
            window.setTimeout = (fn, ms, ...args) => {
                if ([2000, 4000, 8000, 16000, 30000].includes(ms)) {
                    delays.push(ms)
                    ms = 60
                }
                return schedule(fn, ms, ...args)
            }
        }""")
        self.page.route(self.base, lambda r: r.abort(), times=6)
        self.show()
        self.page.wait_for_function("delays.length >= 7")
        self.assertEqual(self.page.evaluate("delays.slice(0, 7)"), [2000, 4000, 8000, 16000, 30000, 30000, 2000])
        expect(self.stop).to_be_enabled()
