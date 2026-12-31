import asyncio
import io
import json
import re
from unittest.mock import patch

from ai_hub.store import MAX_TURNS

from .base import HOST, HubCase, new_id

TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z")


class ApiTest(HubCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.started = []  # these tests look at HTTP only, so no CLI runs
        self.hub.runner.start = lambda chat, turn: self.started.append(turn)

    def finish_all(self):
        self.hub.store.db.execute("UPDATE results SET status = 'answered', text = 'x'")

    def assertError(self, reply, status, code):
        self.assertEqual((reply[0], reply[1]["error"]["code"]), (status, code))
        self.assertEqual(self.headers["Cache-Control"], "no-store")

    async def test_access(self):
        other = {"Origin": "https://evil.example"}
        for method, path in (("GET", "/"), ("GET", "/api/nope"), ("POST", "/api/turns")):
            for kwargs in (
                {"headers": {"Host": "evil.example"}},
                {"headers": {"Host": f"{HOST}:8443"}},
                {"headers": {"Host": "localhost:8787", "Origin": "http://localhost:8787"}},
                {"headers": other},
                {"headers": {"Origin": f"http://{HOST}"}},
                {"headers": {"Origin": "null"}},
                {"headers": {"X-Forwarded-Proto": "http"}},
                {"headers": {"Tailscale-Funnel-Request": "?1"}},
                {"drop": ["X-Forwarded-Proto"]},
            ):
                with self.subTest(method=method, path=path, **kwargs):
                    self.assertError(await self.call(method, path, **kwargs), 403, "forbidden")
        self.assertError(await self.call("POST", "/api/turns", drop=["Origin"]), 403, "forbidden")
        self.assertEqual((await self.get("/api/chats", drop=["Origin"]))[0], 200)
        self.assertNotIn("Access-Control-Allow-Origin", self.headers)

    async def test_localhost_only_when_enabled(self):
        self.config.allow_localhost = True
        local = {"Host": "localhost:8787", "Origin": "http://localhost:8787"}
        self.assertEqual((await self.get("/api/chats", headers=local))[0], 200)
        wrong = {"Host": "localhost:1", "Origin": "http://localhost:1"}
        self.assertError(await self.get("/api/chats", headers=wrong), 403, "forbidden")

    async def test_static(self):
        self.assertEqual(await self.get("/"), (200, b"<h1>hub</h1>"))
        self.assertEqual(self.headers["Content-Type"].split(";")[0], "text/html")
        (self.public / "link").symlink_to(self.public.parent / "outside.txt")
        for path in ("/link", "/%2e%2e/outside.txt", "/..%2foutside.txt", "/none", "/%00"):
            with self.subTest(path):
                self.assertError(await self.get(path), 404, "not_found")

    async def test_unknown_api_routes_are_json(self):
        for method, path in (
            ("GET", "/api"), ("GET", "/api/"), ("GET", "/api/x"), ("POST", "/api/chats"),
            ("GET", "/api/turns"), ("GET", f"/api/chats/{new_id()}/x"), ("DELETE", "/api/chats"),
        ):  # fmt: skip
            with self.subTest(path):
                self.assertError(await self.call(method, path), 404, "not_found")

    async def test_media_type(self):
        body = json.dumps({"turn_id": new_id(), "chat_id": None, "prompt": "hi"})
        for bad in ("text/plain", "application/json; charset=latin-1",
                    "application/json; x=1", "application/jsonx"):  # fmt: skip
            reply = await self.call("POST", "/api/turns", data=body, headers={"Content-Type": bad})
            self.assertError(reply, 415, "unsupported_media_type")
        good = {"Content-Type": "Application/JSON; Charset=UTF-8"}
        self.assertEqual((await self.call("POST", "/api/turns", data=body, headers=good))[0], 202)

    async def test_invalid_requests(self):
        ok = {"turn_id": new_id(), "chat_id": None, "prompt": "hi"}
        text = json.dumps(ok)
        v1 = "11111111-1111-1111-8111-111111111111"
        bad = [
            b"", b"{", b"[]", b"null", b"\xff", text[:-1] + ', "prompt": "twice"}',
            text.replace('"hi"', '"\\ud800"'), "[" * 100_000,
            *(json.dumps(ok | change) for change in (
                {"extra": 1}, {"prompt": 5}, {"prompt": None}, {"prompt": " \n\t"},
                {"prompt": " " * 16_001}, {"turn_id": new_id().upper()}, {"turn_id": v1},
                {"turn_id": None}, {"chat_id": "x"}, {"chat_id": 0}, {"chat_id": ""},
            )),
            json.dumps({k: v for k, v in ok.items() if k != "chat_id"}),
        ]  # fmt: skip
        headers = {"Content-Type": "application/json"}
        for body in bad:
            with self.subTest(body[:80]):
                reply = await self.call("POST", "/api/turns", data=body, headers=headers)
                self.assertError(reply, 400, "invalid_request")
        self.assertError(await self.get("/api/chats/nope"), 400, "invalid_request")
        self.assertEqual((await self.get("/api/chats"))[1], {"chats": []})

    async def test_prompt_limit_counts_code_points(self):
        self.assertEqual((await self.send("😀" * 16_000))[0], 202)
        self.assertError(await self.send("a" * 16_001), 413, "prompt_too_long")
        self.assertError(await self.send("a" * 2_000_000), 413, "prompt_too_long")

    async def test_invalid_comes_before_too_long(self):
        ok = {"turn_id": new_id(), "chat_id": None, "prompt": "a" * 2_000_000}
        headers = {"Content-Type": "application/json"}
        for name, body in {
            "malformed": json.dumps(ok)[:-1],
            "extra field": json.dumps(ok | {"extra": 1}),
            "bad turn ID": json.dumps(ok | {"turn_id": "x"}),
            "bad chat ID": json.dumps(ok | {"chat_id": "x"}),
            "wrong type": json.dumps(ok | {"prompt": ["a" * 2_000_000]}),
            "blank": json.dumps(ok | {"prompt": " " * 2_000_000}),
        }.items():
            with self.subTest(name):
                reply = await self.call(
                    "POST", "/api/turns", data=io.BytesIO(body.encode()), headers=headers
                )
                self.assertError(reply, 400, "invalid_request")

    async def test_body_cap(self):
        with patch("ai_hub.app.MAX_BODY", 1000):
            self.assertError(await self.send("a" * 1001), 413, "prompt_too_long")

    async def test_snapshot_and_recents(self):
        prompt = "  first \n\n line " + "é" * 80 + " "
        _, one = await self.send(prompt)
        _, two = await self.send("second")
        status, chat = await self.get(f"/api/chats/{one['chat_id']}")
        self.assertEqual(set(chat), {"chat_id", "updated_at", "title", "turns"})
        self.assertEqual(chat["title"], ("first line " + "é" * 80)[:60])
        turn = chat["turns"][0]
        self.assertEqual(turn["prompt"], prompt)
        self.assertRegex(turn["created_at"], TIME)
        self.assertEqual(turn["created_at"], chat["updated_at"])
        self.assertEqual(
            turn["results"], dict.fromkeys(("claude", "gpt", "gemini"), {"status": "pending"})
        )
        _, recents = await self.get("/api/chats")
        self.assertEqual([c["chat_id"] for c in recents["chats"]], [two["chat_id"], one["chat_id"]])
        self.assertEqual(set(recents["chats"][0]), {"chat_id", "updated_at", "title"})
        self.finish_all()
        await self.send("again", one["chat_id"])
        _, recents = await self.get("/api/chats")
        self.assertEqual(recents["chats"][0]["chat_id"], one["chat_id"])

    async def test_replay_and_conflict(self):
        turn = new_id()
        replies = await asyncio.gather(*(self.send("hi", turn_id=turn) for _ in range(12)))
        self.assertEqual(sorted(r[0] for r in replies), [200] * 11 + [202])
        self.assertEqual(len({r[1]["chat_id"] for r in replies}), 1)
        self.assertEqual(self.started, [turn])
        chat = replies[0][1]["chat_id"]
        self.assertError(await self.send("changed", turn_id=turn), 409, "turn_id_conflict")
        # The original request had a null chat, so naming the chat is a different request.
        self.assertError(await self.send("hi", chat, turn), 409, "turn_id_conflict")
        self.finish_all()
        self.assertEqual((await self.send("hi", turn_id=turn))[0], 200)
        self.assertEqual(self.started, [turn])

    async def test_missing_busy_full_order(self):
        self.assertError(await self.send("hi", new_id()), 404, "chat_not_found")
        self.assertError(await self.get(f"/api/chats/{new_id()}"), 404, "chat_not_found")
        first = new_id()
        chat = (await self.send("1", turn_id=first))[1]["chat_id"]
        self.assertError(await self.send("2", chat), 409, "chat_busy")
        self.finish_all()
        replies = await asyncio.gather(*(self.send("2", chat) for _ in range(5)))
        self.assertEqual(sorted(r[0] for r in replies), [202, 409, 409, 409, 409])
        for i in range(MAX_TURNS - 2):
            self.finish_all()
            self.assertEqual((await self.send("n", chat))[0], 202)
        self.assertError(await self.send("over", chat), 409, "chat_busy")
        self.finish_all()
        self.assertError(await self.send("over", chat), 409, "chat_full")
        self.assertEqual((await self.send("1", turn_id=first))[0], 200)
        self.assertEqual(len((await self.get(f"/api/chats/{chat}"))[1]["turns"]), MAX_TURNS)

    async def test_internal_error_is_plain(self):
        self.hub.store.chats = lambda: 1 / 0
        with self.assertLogs("ai_hub", "ERROR"):
            self.assertError(await self.get("/api/chats"), 500, "internal_error")
