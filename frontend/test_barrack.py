"""Run with python -m unittest test_barrack after installing Playwright and Chromium."""
import json
import unittest
from pathlib import Path
from uuid import UUID, uuid4

from playwright.sync_api import expect, sync_playwright

PUBLIC = Path(__file__).parent / "public"
ORIGIN = "http://localhost:8787"


def project(name, color="#104f42"):
    pid = str(uuid4())
    return dict(project_id=pid, name=name, letter=name[0].upper(), color=color,
                goal="<b>Forecast</b>", score=dict(metric="<i>loss</i>", direction="lower", margin=.25),
                current_task=dict(type="build", text="<b>Forecast</b>", status="not_started",
                                  task_id=str(uuid4()), project_id=pid, version=1, calls=0,
                                  step=None, round=0, steps=[], actions=["start", "cancel"],
                                  waiting_on=None, plan=None, critique=None, diff=None,
                                  tests=None, audit=None, error=None, tag=None))


class BarrackPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = sync_playwright().start()
        cls.browser = cls.engine.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.engine.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.set_default_timeout(4000)
        self.find = self.page.locator
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.projects = [project("Alpha"), project("apple", "#513289")]
        self.posts = []
        self.archives = []
        self.reads = 0
        self.failure = None
        self.page.route("**/*", self.route)
        self.page.goto(ORIGIN)
        self.find("#training").click()
        expect(self.find("#circles button")).to_have_count(2)

    def tearDown(self):
        self.page.close()
        self.assertEqual(self.errors, [])

    def route(self, route):
        request = route.request
        path = request.url.removeprefix(ORIGIN)
        if path in ("/", "/app.js", "/panels.js", "/tasks.js", "/runs.js", "/results.js", "/barrack.js", "/automate.js", "/cycles.js", "/style.css"):
            return route.fulfill(path=PUBLIC / (path[1:] or "index.html"),
                                 headers={"Referrer-Policy": "no-referrer"})
        if path == "/api/chats":
            return route.fulfill(json={"chats": []})
        if path == "/api/projects":
            if request.method == "GET":
                self.reads += 1
                return route.fulfill(json={"projects": [
                    {k: p[k] for k in ("project_id", "name", "letter", "color")}
                    for p in self.projects]})
            self.assertEqual(request.headers["origin"], ORIGIN)
            self.assertEqual(request.headers["content-type"], "application/json")
            self.posts.append(request.post_data_buffer)
            if self.failure == "lost":
                return route.abort()
            if self.failure:
                code = {403: "forbidden", 409: "name_taken", 500: "repo_creation_failed"}[self.failure]
                return route.fulfill(status=self.failure, json={"error": {
                    "code": code, "message": "<b>Choose another name</b>"}})
            item = request.post_data_json
            created = project(item["name"], "#273486")
            created.update(item)
            created["current_task"].update(text=item["goal"], project_id=item["project_id"])
            self.projects.append(created)
            self.projects.sort(key=lambda p: p["name"].lower())
            return route.fulfill(status=201, json=created)
        for p in self.projects:
            base = "/api/projects/" + p["project_id"]
            if path == "/api/tasks/" + p["current_task"]["task_id"]:
                return route.fulfill(json=p["current_task"])
            if path == base:
                return route.fulfill(json=p)
            if path in (base + "/runs", base + "/automation"):
                return route.fulfill(status=404, json={"error": {"code": "not_found", "message": "Unknown route"}})
            if path == base + "/archive":
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.post_data_json, {})
                self.archives.append(p["name"])
                self.projects.remove(p)
                return route.fulfill(json={"archived": True})
        route.abort()


class BarrackTests(BarrackPage):
    def field(self, name):
        return self.find(f"#create [name={name}]")

    def fill(self):
        self.find("#plus").click()
        self.field("name").fill(" Cedar_2-x ")
        self.field("goal").fill(" <b>Forecast</b> ")
        self.field("metric").fill(" loss ")
        self.field("direction").select_option("lower")
        self.field("margin").fill("0.25")

    def test_phone_circles_details_and_archive(self):
        self.page.set_viewport_size({"width": 320, "height": 700})
        buttons = self.find("#projects button")
        expect(buttons).to_have_text(["+", "A", "A"])
        for index, name, color in [(1, "Alpha", "rgb(16, 79, 66)"), (2, "apple", "rgb(81, 50, 137)")]:
            expect(buttons.nth(index)).to_have_accessible_name(name)
            expect(buttons.nth(index)).to_have_css("background-color", color)
            expect(buttons.nth(index)).to_have_css("color", "rgb(255, 255, 255)")
        expect(self.page.get_by_role("button", name="Automate")).to_be_disabled()
        buttons.nth(1).click()
        expect(self.find("#goal")).to_have_text("<b>Forecast</b>")
        expect(self.find("#score")).to_have_text("<i>loss</i> · lower is better · Margin 0.25")
        expect(self.find("#project b, #project i")).to_have_count(0)
        expect(self.find("#tasks h2, #past h2")).to_have_text(
            ["Current task", "Training results", "Past runs"])
        expect(self.find("#currentTask")).to_have_text("Build · Not started")
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.page.once("dialog", lambda dialog: dialog.dismiss())
        self.find("#archive").click()
        self.assertFalse(self.archives)
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.find("#archive").click()
        expect(buttons).to_have_count(2)
        expect(self.find("#project")).to_be_hidden()
        expect(self.find("#projects [aria-current=true]")).to_have_count(0)
        self.assertEqual(self.archives, ["Alpha"])
        self.page.reload()
        self.find("#training").click()
        expect(self.find("#circles button")).to_have_accessible_name("apple")

    def test_task_uses_project_payload(self):
        self.projects[0]["current_task"].update(type="modify", status="queued", actions=["cancel"])
        self.find("#circles button").first.click()
        expect(self.find("#currentTask")).to_have_text("Modify · Queued")

    def test_refresh_clears_missing_selection(self):
        self.find("#circles button").first.click()
        expect(self.find("#project")).to_be_visible()
        self.find("#llm").click()
        self.projects.pop(0)
        self.find("#training").click()
        expect(self.find("#circles button")).to_have_count(1)
        expect(self.find("#welcome")).to_be_visible()
        expect(self.find("#project")).to_be_hidden()

    def test_old_list_cannot_clear_newly_created_project(self):
        self.fill()
        # Pause the next list after parsing its pre-create snapshot.
        self.page.evaluate("""() => {
            const parse = Response.prototype.json
            Response.prototype.json = async function () {
                const data = await parse.call(this)
                if (data.projects) {
                    Response.prototype.json = parse
                    await new Promise(resolve => window.releaseList = resolve)
                }
                return data
            }
        }""")
        self.find("#llm").click()
        self.find("#training").click()
        self.page.wait_for_function("() => !!window.releaseList")
        self.find("#submitProject").click()
        current = self.find("#circles [aria-current=true]")
        expect(current).to_have_accessible_name("Cedar_2-x")
        self.page.evaluate("() => { releaseList(); return new Promise(requestAnimationFrame) }")
        expect(self.find("#project")).to_be_visible()
        expect(current).to_have_accessible_name("Cedar_2-x")

    def test_validation_and_unicode_boundaries(self):
        self.fill()
        for key, value in [("name", "1abc"), ("name", "a.b"), ("name", "x"*65),
                           ("goal", "  "), ("goal", "😀"*16001), ("metric", "😀"*129),
                           ("metric", " "), ("margin", "-1"), ("margin", "")]:
            field = self.field(key)
            previous = field.input_value()
            field.fill(value)
            self.find("#submitProject").click()
            expect(self.find("#createStatus")).not_to_be_empty()
            self.assertFalse(self.posts)
            field.fill(previous)
        self.field("goal").fill("  " + "😀"*16000 + " ")
        self.field("metric").fill("😀"*128)
        self.field("margin").fill("0")
        self.find("#submitProject").click()
        expect(self.find("#projectName")).to_have_text("Cedar_2-x")
        self.assertEqual(json.loads(self.posts[0])["goal"], "😀"*16000)

    def test_retry_conflict_and_reopen(self):
        self.fill()
        for failure in ("lost", 500):
            self.failure = failure
            self.find("#submitProject").click()
            expect(self.find("#submitProject")).to_have_text("Retry")
            expect(self.field("goal")).to_have_value(" <b>Forecast</b> ")
            self.find("#llm").click()
            self.find("#training").click()
        self.failure = 409
        self.find("#submitProject").click()
        expect(self.find("#createStatus")).to_have_text("<b>Choose another name</b>")
        expect(self.field("name")).to_be_enabled()
        self.assertEqual(self.posts, [self.posts[0]] * 3)
        item = json.loads(self.posts[0])
        uid = item.pop("project_id")
        self.assertEqual(UUID(uid).version, 4)
        self.assertEqual(item, dict(name="Cedar_2-x", goal="<b>Forecast</b>",
                                   score=dict(metric="loss", direction="lower", margin=.25)))
        self.failure = None
        self.field("name").fill("Birch")
        self.find("#submitProject").click()
        expect(self.find("#projectName")).to_have_text("Birch")
        expect(self.find("#circles [aria-current=true]")).to_have_accessible_name("Birch")
        self.assertNotEqual(json.loads(self.posts[-1])["project_id"], uid)
        self.page.reload()
        self.find("#training").click()
        self.page.get_by_role("button", name="Birch").click()
        expect(self.find("#goal")).to_have_text("<b>Forecast</b>")
        expect(self.find("#score")).to_have_text("loss · lower is better · Margin 0.25")

    def test_edit_after_lost_response(self):
        self.fill()
        edit = self.find("#editProject")
        expect(edit).to_be_hidden()
        self.failure = "lost"
        self.find("#submitProject").click()
        expect(edit).to_be_visible()
        expect(self.field("name")).to_be_disabled()
        original = json.loads(self.posts[0])
        saved = project(original["name"])
        saved.update(original)
        self.projects.append(saved)
        edit.click()
        expect(self.find("#circles button")).to_have_count(3)
        expect(self.find("#create")).to_be_visible()
        expect(self.find("#createStatus")).to_contain_text("may already exist")
        expect(edit).to_be_hidden()
        expect(self.find("#submitProject")).to_have_text("Create project")
        expect(self.field("name")).to_be_enabled()
        expect(self.field("name")).to_have_value(" Cedar_2-x ")
        self.failure = 409
        self.find("#submitProject").click()
        expect(self.find("#createStatus")).to_contain_text("Choose another name")
        retry = json.loads(self.posts[1])
        self.assertNotEqual(retry.pop("project_id"), original.pop("project_id"))
        self.assertEqual(retry, original)

    def test_timeout_resends_original_bytes(self):
        self.fill()
        self.page.evaluate("""() => {
            const timeout = AbortSignal.timeout.bind(AbortSignal)
            window.delivery = new AbortController()
            AbortSignal.timeout = ms => ms === 15000 ? delivery.signal : timeout(ms)
        }""")
        held = []
        self.page.route("**/api/projects", lambda route: held.append(route), times=1)
        with self.page.expect_request("**/api/projects") as first:
            self.find("#submitProject").click()
        expect(self.find("#editProject")).to_be_hidden()
        self.page.evaluate("delivery.abort(); window.delivery = new AbortController()")
        expect(self.find("#submitProject")).to_have_text("Retry")
        self.find("#submitProject").click()
        expect(self.find("#projectName")).to_have_text("Cedar_2-x")
        self.assertEqual(self.posts, [first.value.post_data_buffer])

    def test_background_create_and_drafts(self):
        self.fill()
        self.find("#llm").click()
        self.find("#chat textarea").fill("Chat draft")
        self.find("#training").click()
        expect(self.field("name")).to_have_value(" Cedar_2-x ")
        held = []
        self.page.route("**/api/projects", lambda route: held.append(route)
                        if route.request.method == "POST" else route.fallback())
        with self.page.expect_request(lambda r: r.method == "POST"):
            self.find("#submitProject").click()
        self.find("#llm").click()
        held[0].fallback()
        expect(self.find("#projectName")).to_have_text("Cedar_2-x")
        expect(self.find("#chat textarea")).to_have_value("Chat draft")
        self.find("#training").click()
        expect(self.find("#project")).to_be_visible()

    def test_late_responses(self):
        self.fill()
        held = []
        self.page.route("**/api/projects", lambda route: held.append(route), times=1)
        self.page.route("**/api/projects/*", lambda route: held.append(route), times=1)
        with self.page.expect_request("**/api/projects"):
            self.find("#submitProject").click()
        with self.page.expect_request("**/api/projects/*"):
            self.find("#circles button").first.click()
        self.find("#circles button").last.click()
        expect(self.find("#projectName")).to_have_text("apple")
        held[1].fallback()
        held[0].fallback()
        expect(self.find("#circles button")).to_have_count(3)
        expect(self.find("#projectName")).to_have_text("apple")
        expect(self.find("#circles [aria-current=true]")).to_have_accessible_name("apple")

    def test_forbidden_detail_clears_both_statuses(self):
        self.find("#llm").click()
        self.page.route("**/api/projects", lambda route: route.abort(), times=1)
        self.find("#training").click()
        expect(self.find("#projectListStatus")).not_to_be_empty()
        self.page.route("**/api/projects/*", lambda route: route.fulfill(status=403))
        self.find("#circles button").first.click()
        expect(self.find("#access")).to_be_visible()
        expect(self.find("#projectStatus")).to_be_empty()
        expect(self.find("#projectListStatus")).to_be_empty()

    def test_access(self):
        self.find("#llm").click()
        self.find("#chat textarea").fill("Keep this")
        self.find("#training").click()
        self.fill()
        self.failure = 403
        self.find("#submitProject").click()
        expect(self.find("#access")).to_be_visible()
        expect(self.find("#editProject")).to_be_hidden()
        reads = self.reads
        expect(self.field("name")).to_have_value(" Cedar_2-x ")
        expect(self.find("#submitProject")).to_be_disabled()
        self.find("#llm").click()
        expect(self.find("#send")).to_be_disabled()
        expect(self.find("#chat textarea")).to_have_value("Keep this")
        self.find("#training").click()
        expect(self.find("#access")).to_be_visible()
        self.assertEqual(self.reads, reads)
        self.assertEqual(len(self.posts), 1)
