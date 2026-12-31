"""Run with python -m unittest test_chat after installing Playwright and Chromium."""
import unittest
from pathlib import Path
from uuid import uuid4, UUID

from playwright.sync_api import sync_playwright, expect

PUBLIC = Path(__file__).parent / "public"
ORIGIN = "http://localhost:8787"
MODELS = ("claude", "gpt", "gemini")


class ChatTests(unittest.TestCase):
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
        self.page.route("**/*", self.route)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.chats = {}
        self.posts = []
        self.reads = 0
        self.fail = None
        self.page.goto(ORIGIN)
        self.find = self.page.locator
        expect(self.find("#listStatus")).to_have_text("No chats yet")
        self.input = self.find("#chat textarea")

    def tearDown(self):
        self.page.close()
        self.assertEqual(self.errors, [])

    def route(self, route):
        request = route.request
        path = request.url.removeprefix(ORIGIN)
        if path in ("/", "/style.css", "/app.js", "/panels.js", "/tasks.js", "/runs.js", "/results.js", "/barrack.js", "/automate.js", "/cycles.js"):
            return route.fulfill(path=PUBLIC / (path[1:] or "index.html"),
                                 headers={"Referrer-Policy": "no-referrer"})
        if path == "/api/projects":
            return route.fulfill(json={"projects": []})
        if path == "/api/chats":
            return route.fulfill(json={"chats": [
                {k: v for k, v in chat.items() if k != "turns"}
                for chat in reversed(self.chats.values())]})
        if path == "/api/turns":
            self.assertEqual(request.headers.get("origin"), ORIGIN)
            item = request.post_data_json
            self.assertEqual(set(item), {"turn_id", "chat_id", "prompt"})
            self.assertEqual(UUID(item["turn_id"]).version, 4)
            self.posts.append(request.post_data)
            if self.fail in (403, 500):
                return route.fulfill(status=self.fail, json={"error": {
                    "code": "forbidden" if self.fail == 403 else "internal_error",
                    "message": "Failed"}})
            for chat in self.chats.values():
                if any(t["turn_id"] == item["turn_id"] for t in chat["turns"]):
                    return route.fulfill(json={"chat_id": chat["chat_id"], "turn_id": item["turn_id"]})
            key = item["chat_id"] or str(uuid4())
            now = "2026-12-31T10:00:00Z"
            chat = self.chats.setdefault(key, dict(chat_id=key, updated_at=now,
                title=" ".join(item["prompt"].split())[:60], turns=[]))
            chat["turns"].append(dict(turn_id=item["turn_id"], prompt=item["prompt"],
                created_at=now, results={m: dict(status="pending") for m in MODELS}))
            if self.fail == "lost":
                return route.abort()
            return route.fulfill(status=202, json={"chat_id": key, "turn_id": item["turn_id"]})
        if path.startswith("/api/chats/"):
            self.reads += 1
            return route.fulfill(json=self.chats[path.split("/")[-1]])
        route.abort()

    def submit(self, prompt):
        self.input.fill(prompt)
        self.find("#send").click()

    def resolve(self, model, text="cedar"):
        turn = next(iter(self.chats.values()))["turns"][-1]
        turn["results"][model] = dict(status="answered", text=text) if text else dict(
            status="failed", code="timeout", message="Timed out", reset_at=None)

    def test_enter_sends_and_shift_enter_inserts_newline(self):
        self.input.fill("First")
        self.input.press("Shift+Enter")
        expect(self.input).to_have_value("First\n")
        self.input.press_sequentially("Second")
        self.input.press("Enter")
        expect(self.find(".pending")).to_have_count(3)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(next(iter(self.chats.values()))["turns"][0]["prompt"], "First\nSecond")

    def test_chat(self):
        self.submit("  remember\ncedar  ")
        expect(self.find(".pending")).to_have_count(3)
        self.input.fill("Which word?")
        expect(self.find("#send")).to_be_disabled()
        self.resolve("claude", "<b>cedar</b> https://example.org")
        self.resolve("gpt", None)
        expect(self.find("#gpt .failed")).to_have_text("Timed out")
        expect(self.find("#claude .answered")).to_contain_text("<b>")
        expect(self.find(".pending")).to_have_count(1)
        self.resolve("gemini", "javascript:bad <script> https://example.org/a. ftp://example.org")
        expect(self.find("#gemini a")).to_have_attribute("href", "https://example.org/a")
        expect(self.find("a")).to_have_attribute("rel", "noopener noreferrer")
        expect(self.find("a")).to_have_attribute("target", "_blank")
        expect(self.find("article b, article script")).to_have_count(0)
        self.input.press("Control+Enter")
        expect(self.find(".pending")).to_have_count(3)
        self.assertEqual(len(self.chats), 1)
        for model in MODELS:
            self.resolve(model)
        self.find("#new").click()
        expect(self.find(".prompt")).to_have_count(0)
        self.page.reload()
        self.find("#recents button").click()
        expect(self.find(".prompt")).to_have_count(6)
        for model in MODELS:
            expect(self.find(f"#{model} .answered").last).to_have_text("cedar")

    def test_busy_until_other_turn_finishes(self):
        self.submit("First")
        expect(self.find(".pending")).to_have_count(3)
        for model in MODELS:
            self.resolve(model)
        expect(self.find(".answered")).to_have_count(3)
        chat = next(iter(self.chats.values()))
        chat["turns"].append(dict(turn_id=str(uuid4()), prompt="Other tab",
            results={m: dict(status="pending") for m in MODELS}))
        message = "Wait for this chat to finish."
        self.page.route("**/api/turns", lambda route: route.fulfill(status=409,
            json={"error": {"code": "chat_busy", "message": message}}), times=1)
        self.submit("Follow-up")
        expect(self.find(".pending")).to_have_count(3)
        expect(self.find("#message")).to_have_text(message)
        for model in MODELS:
            self.resolve(model)
        expect(self.find(".answered")).to_have_count(6)
        expect(self.find("#message")).to_be_empty()
        expect(self.input).to_have_value("Follow-up")
        expect(self.find("#send")).to_be_enabled()

    def test_recents_read_error(self):
        self.submit("Open me")
        expect(self.find(".pending")).to_have_count(3)
        self.page.reload()
        self.page.route("**/api/chats/*", lambda route: route.fulfill(status=404,
            json={"error": {"code": "chat_not_found", "message": "Chat missing"}}), times=1)
        self.find("#recents button").click()
        expect(self.find(".idle")).to_have_text(["Chat missing"] * 3)
        self.find("#recents button").click()
        expect(self.find(".pending")).to_have_count(3)

    def test_link_parentheses(self):
        self.submit("Sources")
        expect(self.find(".pending")).to_have_count(3)
        url = "https://en.wikipedia.org/wiki/Mercury_(planet)"
        answer = f"{url} (see {url})."
        self.resolve("gemini", answer)
        expect(self.find("#gemini a")).to_have_text([url, url])
        for link in self.find("#gemini a").all():
            expect(link).to_have_attribute("href", url)
        expect(self.find("#gemini .answered")).to_have_text(answer)

    def test_context_limit(self):
        self.submit("Continue")
        expect(self.find(".pending")).to_have_count(3)
        message = "This chat is too long for GPT. Start a new chat."
        turn = next(iter(self.chats.values()))["turns"][-1]
        turn["results"]["gpt"] = dict(status="failed", code="context_limit",
                                      message=message, reset_at=None)
        expect(self.find("#gpt .failed")).to_have_text(message)

    def expire_request(self, url, milliseconds):
        # Capture the actual abort callback so the test needn't wait 12–15 s.
        self.page.evaluate("""ms => {
            const schedule = window.setTimeout
            window.setTimeout = (callback, delay, ...args) => {
                if (delay === ms) {
                    window.expire = () => {
                        window.setTimeout = schedule
                        callback()
                    }
                }
                return schedule(callback, delay, ...args)
            }
        }""", milliseconds)
        held = []
        self.page.route(url, lambda route: held.append(route), times=1)
        with self.page.expect_request(url) as first:
            self.submit(" exact\n draft ")
        self.page.evaluate("window.expire()")
        return first.value

    def test_send_timeout_preserves_turn(self):
        first = self.expire_request("**/api/turns", 15000)
        expect(self.find("#retry")).to_be_visible()
        with self.page.expect_request("**/api/turns") as retry:
            self.find("#retry").click()
        expect(self.find(".pending")).to_have_count(3)
        self.assertEqual(first.post_data_buffer, retry.value.post_data_buffer)
        self.assertEqual(first.post_data_json["turn_id"], retry.value.post_data_json["turn_id"])

    def test_read_timeout_resumes_polling(self):
        self.expire_request("**/api/chats/*", 12000)
        expect(self.find("#chat")).to_contain_text("Connection lost. Reconnecting…")
        expect(self.find(".pending")).to_have_count(3)
        self.assertGreater(self.reads, 0)

    def test_retry(self):
        self.fail = "lost"
        self.submit(" exact\n draft ")
        expect(self.find("#retry")).to_be_visible()
        expect(self.input).to_have_value(" exact\n draft ")
        self.find("#training").click()
        expect(self.find("#barrack")).to_contain_text("Training Barrack")
        self.find("#llm").click()
        self.fail = None
        self.find("#retry").click()
        expect(self.find(".pending")).to_have_count(3)
        self.assertEqual(self.posts[0], self.posts[1])
        expect(self.input).to_have_value("")

    def test_edit_and_access(self):
        self.fail = 500
        self.submit("one")
        expect(self.find("#retry")).to_be_visible()
        self.fail = 403
        self.submit("two")
        expect(self.find("#access")).to_be_visible()
        expect(self.input).to_have_value("two")
        expect(self.find("#send")).to_be_disabled()
        self.assertNotEqual(self.posts[0].split(",")[0], self.posts[1].split(",")[0])

    def test_phone(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.submit("Phone")
        expect(self.find(".pending")).to_have_count(3)
        self.input.fill("Keep me")
        self.find("#menu").click()
        self.page.keyboard.press("Escape")
        expect(self.find("#menu")).to_be_focused()
        self.find("#menu").click()
        self.find("#new").click()
        expect(self.find("dialog")).to_be_hidden()
        self.input.fill("Other draft")
        expect(self.find("#send")).to_be_enabled()
        for model in MODELS:
            self.resolve(model, "x" * 160)
        self.find("#menu").click()
        self.find("#recents button").click()
        expect(self.find("dialog")).to_be_hidden()
        expect(self.input).to_have_value("Keep me")
        expect(self.find(".answered")).to_have_count(3)
        for width in (390, 320):
            self.page.set_viewport_size({"width": width, "height": 740})
            boxes = [self.find("#" + m).bounding_box() for m in MODELS]
            for a, b in zip(boxes, boxes[1:]):
                self.assertLessEqual(a["y"] + a["height"], b["y"])
            self.assertTrue(self.page.evaluate(
                "document.documentElement.scrollWidth <= innerWidth && panels.scrollWidth <= panels.clientWidth"))
            expect(self.find("#send")).to_be_in_viewport()

    def test_long_followup(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.submit("Start")
        expect(self.find(".pending")).to_have_count(3)
        for model in MODELS:
            self.resolve(model, "A long answer. " * 500)
        expect(self.find(".answered")).to_have_count(3)
        self.submit("Continue")
        expect(self.find(".pending")).to_have_count(3)
        expect(self.find("#claude .pending")).to_be_in_viewport()
        self.find("#training").click()
        for model in MODELS:
            self.resolve(model)
        self.find("#llm").click()
        expect(self.find(".answered")).to_have_count(6)
        self.page.set_viewport_size({"width": 1200, "height": 800})
        for model in MODELS:
            expect(self.find(f"#{model} .answered").last).to_be_in_viewport()

    def test_reconnect(self):
        self.submit("Test")
        expect(self.find(".pending")).to_have_count(3)
        self.resolve("claude")
        expect(self.find("#claude .answered")).to_have_text("cedar")
        self.page.route("**/api/chats/*", lambda route: route.abort(), times=1)
        expect(self.find("#message")).to_contain_text("Reconnecting")
        expect(self.find("#claude .answered")).to_have_text("cedar")
        self.resolve("gpt")
        self.resolve("gemini")
        expect(self.find(".answered")).to_have_count(3)
        expect(self.find("#message")).to_be_empty()

    def test_wait_for_receipt(self):
        requests = []
        self.page.route("**/api/turns", lambda route: requests.append(route), times=1)
        self.submit("Still sending")
        expect(self.find("#message")).to_have_text("Sending…")
        expect(self.input).to_have_value("Still sending")
        expect(self.find("#send")).to_be_disabled()
        expect(self.find("#recents button")).to_have_count(0)
        self.find("#new").click()
        self.input.fill("Independent draft")
        requests[0].fallback()
        expect(self.find("#recents button")).to_have_count(1)
        expect(self.input).to_have_value("Independent draft")
        self.find("#recents button").click()
        expect(self.find(".pending")).to_have_count(3)
