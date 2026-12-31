import asyncio
import json
import subprocess
import time

from .base import HubCase

MODELS = {"claude", "gpt", "gemini"}
RESET = "2027-01-15T08:00:00Z"


def stray_children() -> bool:
    return subprocess.run(["pgrep", "-f", "sleep 54321"], capture_output=True).returncode == 0


class RunTest(HubCase):
    async def test_followup_survives_restart_and_stays_isolated(self):
        chat, results = await self.ask("cedar")
        for model in MODELS:
            self.assertEqual(json.loads(results[model]["text"]), {"who": model, "seen": ["cedar"]})
        await self.shut()
        await self.boot()
        _, results = await self.ask("which word?", chat)
        for model in MODELS:
            self.assertEqual(self.seen(results[model]), ["cedar", "which word?"])
        _, results = await self.ask("new chat")
        self.assertEqual(self.seen(results["gpt"]), ["new chat"])
        self.assertEqual(len((await self.get(f"/api/chats/{chat}"))[1]["turns"]), 2)

    async def test_missed_prompts_are_sent_once(self):
        chat, results = await self.ask("one gpt:auth")
        self.assertEqual(results["gpt"]["code"], "sign_in_required")
        self.assertEqual(results["claude"]["status"], "answered")
        await self.ask("two gpt:auth", chat)
        _, results = await self.ask("three", chat)
        [only] = self.seen(results["gpt"])
        self.assertLess(only.index("one gpt:auth"), only.index("two gpt:auth"))
        self.assertTrue(only.endswith("[Current message]\nthree"))
        self.assertEqual(only.count("one gpt:auth"), 1)
        self.assertEqual(self.seen(results["claude"]), ["one gpt:auth", "two gpt:auth", "three"])
        _, results = await self.ask("four", chat)
        self.assertEqual(self.seen(results["gpt"]), [only, "four"])

    async def test_failures(self):
        for word, code, reset in (
            ("auth", "sign_in_required", None), ("context", "context_limit", None),
            ("limit", "limit_reached", RESET), ("blank", "model_error", None),
            ("secret", "model_error", None),
        ):  # fmt: skip
            with self.subTest(word):
                _, results = await self.ask(f"all:{word}")
                for model in MODELS:
                    self.assertEqual(set(results[model]), {"status", "code", "message", "reset_at"})
                    self.assertEqual(results[model]["code"], code)
                    self.assertEqual(results[model]["reset_at"], reset)
                self.assertNotIn("SECRET", json.dumps(results))

    async def test_one_retry_for_temporary_errors_only(self):
        calls = []
        real = self.hub.runner._call

        async def counted(chat, model, state, session, prompt):
            calls.append(model)
            if "flaky" in prompt and calls.count(model) == 1:
                prompt = prompt.replace("flaky", "all:fail503")
            return await real(chat, model, state, session, prompt)

        self.hub.runner._call = counted
        with self.assertLogs("ai_hub", "INFO") as logs:
            _, results = await self.ask("flaky")
        for model in MODELS:
            self.assertEqual(calls.count(model), 2)
            self.assertEqual(self.seen(results[model]), ["flaky"])  # the failed try left no trace
        self.assertNotIn("flaky", "".join(logs.output))
        for word, count in (("fail503", 2), ("auth", 1), ("limit", 1)):
            calls.clear()
            await self.ask(f"all:{word}")
            self.assertEqual(sorted(calls), sorted([*MODELS] * count))

    async def test_answers_arrive_separately(self):
        _, receipt = await self.send("claude:sleep=3")
        chat = receipt["chat_id"]
        for _ in range(50):
            results = await self.results(chat)
            if results["gpt"]["status"] == results["gemini"]["status"] == "answered":
                break
            await asyncio.sleep(0.05)
        self.assertEqual(results["claude"], {"status": "pending"})
        self.assertEqual(results["gpt"]["status"], "answered")
        self.assertEqual((await self.settled(chat))["claude"]["status"], "answered")

    async def test_restart_interrupts_only_pending(self):
        _, receipt = await self.send("gpt:sleep=60")
        chat = receipt["chat_id"]
        for _ in range(100):
            results = await self.results(chat)
            if results["claude"]["status"] == results["gemini"]["status"] == "answered":
                break
            await asyncio.sleep(0.05)
        await self.shut()
        self.assertFalse(stray_children())
        await self.boot()
        results = await self.results(chat)
        self.assertEqual(results["claude"]["status"], "answered")
        self.assertEqual(results["gpt"]["code"], "interrupted")
        self.assertEqual(list((self.hub.runner.chats / chat / "gpt").iterdir()), [])
        _, results = await self.ask("next", chat)
        self.assertIn("gpt:sleep=60", self.seen(results["gpt"])[0])
        self.assertEqual(self.seen(results["claude"]), ["gpt:sleep=60", "next"])

    async def test_sandbox(self):
        logins = {
            "claude": ".claude/.credentials.json",
            "gpt": ".codex/auth.json",
            "gemini": ".gemini/antigravity-cli/antigravity-oauth-token-unified",
        }
        chat, results = await self.ask("all:probe all:refresh")
        for model in MODELS:
            with self.subTest(model):
                probe = json.loads(results[model]["text"])
                visible = {k: v for k, v in probe["files"].items() if v}
                self.assertEqual(list(visible), [logins[model]])
                self.assertEqual(set(probe["writes"].values()), {False})
                self.assertEqual((probe["cwd"], probe["ls"]), ("/chat", []))
                self.assertFalse([k for k in probe["env"] if "KEY" in k or "TOKEN" in k])
        # A login refreshed by renaming, as codex does it, must reach the real home.
        self.assertEqual((self.home / ".codex/auth.json").read_text(), "refreshed")
        self.assertEqual((self.home / ".codex/history.jsonl").read_text(), "private")
        self.assertEqual(list((self.hub.runner.chats / chat / "cwd").iterdir()), [])


class TimeoutTest(HubCase):
    timeout = 1.5

    async def test_timeout_kills_the_whole_tree(self):
        started = time.monotonic()
        _, results = await self.ask("gemini:sleep=60")
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(results["gemini"]["code"], "timeout")
        self.assertEqual(results["claude"]["status"], "answered")
        self.assertFalse(stray_children())
