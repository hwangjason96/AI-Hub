import asyncio
import json
import tempfile
import unittest
import uuid
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from ai_hub.app import HUB, make_app
from ai_hub.config import Config

HOST = "pi.example.ts.net"
FAKE = str(Path(__file__).with_name("fake_cli.py"))


def new_id() -> str:
    return str(uuid.uuid4())


class HubCase(unittest.IsolatedAsyncioTestCase):
    timeout = 20.0
    works = False  # whether the Barrack worker runs
    trains = False  # whether the training worker runs

    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / "home"
        for name, text in {
            "photo.jpg": "private",
            ".claude/.credentials.json": "claude-login",
            ".claude/history.jsonl": "private",
            ".claude.json": "private",
            ".codex/auth.json": "codex-login",
            ".codex/history.jsonl": "private",
            ".codex/log/private": "private",
            ".codex/config.toml": "private",
            ".codex/AGENTS.md": "private",
            "AGENTS.md": "private",
            ".gemini/antigravity-cli/antigravity-oauth-token-unified": "agy-login",
            ".gemini/antigravity-cli/antigravity-oauth-token-unified-session": "",
        }.items():
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.public = Path(temporary.name) / "public"
        self.public.mkdir()
        (self.public / "index.html").write_text("<h1>hub</h1>")
        (Path(temporary.name) / "outside.txt").write_text("outside")
        self.config = Config(
            host=HOST, home=self.home, public=self.public,
            timeout=self.timeout, retry_delay=0.05,
            test_venv=Path.home() / ".local/share/ai-hub/test-venv",
            binaries=dict.fromkeys(("claude", "gpt", "gemini"), FAKE),
        )  # fmt: skip
        await self.boot()
        self.addAsyncCleanup(self.shut)

    async def boot(self):
        self.app = make_app(self.config)
        self.hub = self.app[HUB]
        self.hub.workflow.enabled = self.works
        self.hub.training.enabled = self.trains
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def shut(self):
        await self.client.close()

    async def call(self, method, path, *, drop=(), **kwargs):
        headers = {"Host": HOST, "X-Forwarded-Proto": "https", "Origin": f"https://{HOST}"}
        headers.update(kwargs.pop("headers", {}))
        for name in drop:
            headers.pop(name)
        async with self.client.request(method, path, headers=headers, **kwargs) as r:
            body = await r.read()
            self.headers = r.headers
            is_json = r.content_type == "application/json"
            return r.status, json.loads(body) if is_json and body else body

    async def get(self, path, **kwargs):
        return await self.call("GET", path, **kwargs)

    async def send(self, prompt, chat_id=None, turn_id=None):
        body = {"turn_id": turn_id or new_id(), "chat_id": chat_id, "prompt": prompt}
        return await self.call("POST", "/api/turns", json=body)

    async def results(self, chat_id):
        status, chat = await self.get(f"/api/chats/{chat_id}")
        self.assertEqual(status, 200)
        return chat["turns"][-1]["results"]

    async def settled(self, chat_id):
        for _ in range(600):
            results = await self.results(chat_id)
            if all(r["status"] != "pending" for r in results.values()):
                return results
            await asyncio.sleep(0.05)
        self.fail("still pending")

    async def ask(self, prompt, chat_id=None):
        status, receipt = await self.send(prompt, chat_id)
        self.assertEqual(status, 202, receipt)
        return receipt["chat_id"], await self.settled(receipt["chat_id"])

    def seen(self, result):
        return json.loads(result["text"])["seen"]
