import asyncio
import json
import subprocess
import time
from unittest.mock import patch

from ai_hub.config import Config
from ai_hub.providers import classify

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

    async def test_gemini_is_not_asked_when_its_tool_would_cut_the_prompt_off(self):
        with patch("ai_hub.runner.MAX_GEMINI", 50):
            _, results = await self.ask("é" * 26)
        self.assertEqual(results["gemini"]["code"], "context_limit")
        self.assertEqual({results[m]["status"] for m in ("claude", "gpt")}, {"answered"})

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
        for word, count, code in (
            ("fail503", 2, "model_error"), ("fail404", 2, "model_error"),
            ("rate", 1, "limit_reached"), ("slow", 1, "timeout"),
            ("auth", 1, "sign_in_required"), ("limit", 1, "limit_reached"),
        ):  # fmt: skip
            with self.subTest(word):
                calls.clear()
                _, results = await self.ask(f"all:{word}")
                self.assertEqual(sorted(calls), sorted([*MODELS] * count))
                self.assertEqual({r["code"] for r in results.values()}, {code})
        self.config.quick = 0  # now every error counts as a slow one
        calls.clear()
        await self.ask("all:fail503")
        self.assertEqual(sorted(calls), sorted(MODELS))

    def test_error_wording(self):
        for text, code, temporary in (
            ("404 Not Found", "model_error", True),
            ("connection reset by peer", "model_error", True),
            ("529 overloaded_error", "model_error", True),
            ("exceeded retry limit, last status: 429", "limit_reached", False),
            ("RESOURCE_EXHAUSTED", "limit_reached", False),
            ("connection timed out", "timeout", False),
            ("operation timeout", "timeout", False),
            ("authentication failed or timed out", "sign_in_required", False),
            ("Something went wrong, try again", "model_error", False),
        ):
            with self.subTest(text):
                outcome = classify(text)
                self.assertEqual((outcome.code, outcome.temporary), (code, temporary))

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
            "claude": [".login/claude/.credentials.json"],
            # The link in codex's own folder, and the real file it points to.
            "gpt": [".codex/auth.json", ".login/codex/auth.json"],
            "gemini": [".gemini/antigravity-cli/antigravity-oauth-token-unified"],
        }
        chat, results = await self.ask("all:probe")
        for model in MODELS:
            with self.subTest(model):
                probe = json.loads(results[model]["text"])
                self.assertEqual(probe["files"], logins[model])
                self.assertEqual(set(probe["writes"].values()), {False})
                self.assertEqual((probe["cwd"], probe["ls"]), ("/chat", []))
                self.assertFalse([k for k in probe["env"] if "KEY" in k or "TOKEN" in k])
        self.assertEqual(list((self.hub.runner.chats / chat / "cwd").iterdir()), [])

    def real_files(self) -> dict[str, str]:
        return {
            str(path.relative_to(self.home)): path.read_text() if path.is_file() else ""
            for name in (".claude", ".codex", ".gemini")
            for path in (self.home / name).rglob("*")
        }

    async def test_only_a_login_refresh_reaches_the_real_folders(self):
        before = self.real_files()
        chat, _ = await self.ask("all:junk=mine")
        self.assertEqual(self.real_files(), before)
        await self.ask("all:refresh", chat)
        after = self.real_files()
        self.assertEqual(after.pop(".codex/auth.json.lock"), "")
        changed = {".claude/.credentials.json": "refreshed", ".codex/auth.json": "refreshed"}
        self.assertEqual(after, before | changed)

    async def test_chats_share_no_state(self):
        chat, _ = await self.ask("all:junk=mine")
        _, same = await self.ask("all:probe", chat)
        _, other = await self.ask("all:probe")
        for model in MODELS:
            self.assertEqual(json.loads(same[model]["text"])["junk"], ["mine"] * 3)
            self.assertEqual(json.loads(other[model]["text"])["junk"], [])

    async def test_codex_helpers_are_sandboxed(self):
        limits = []

        def capture(found):
            limits.append(found)
            return False, None

        with patch("ai_hub.runner.codex_limit", capture):
            await self.ask("gpt:limit")
        models = json.loads((self.config.data / "codex-models.json").read_text())["models"]
        for look in (models[0]["look"], limits[0]["look"]):
            self.assertEqual(look["files"], [".codex/auth.json", ".login/codex/auth.json"])
            self.assertEqual((look["cwd"], look["ls"]), ("/chat", []))
        self.assertEqual(list(self.config.data.glob("scratch-*")), [])

    async def test_missing_login(self):
        paths = (
            ".claude/.credentials.json", ".codex/auth.json",
            ".gemini/antigravity-cli/antigravity-oauth-token-unified",
        )  # fmt: skip
        for path in paths:
            (self.home / path).unlink()
        _, results = await self.ask("hello")
        self.assertEqual({r["code"] for r in results.values()}, {"sign_in_required"})
        for path in paths:  # not even the folder is there
            for file in (self.home / path).parent.rglob("*"):
                if file.is_file():
                    file.unlink()
        (self.home / ".claude").rmdir()
        _, results = await self.ask("hello")
        self.assertEqual({r["code"] for r in results.values()}, {"sign_in_required"})

    async def test_first_version_sessions_still_work(self):
        chat, _ = await self.ask("cedar")
        for model, folder in (("claude", ".claude/projects"), ("gpt", ".codex/sessions")):
            [state] = (self.hub.runner.chats / chat / model).iterdir()
            (state / folder).rename(state / ".sessions")
        _, results = await self.ask("which word?", chat)
        for model in MODELS:
            self.assertEqual(self.seen(results[model]), ["cedar", "which word?"])

    def test_system_bwrap(self):
        self.assertEqual(self.config.bwrap, "/usr/bin/bwrap")
        with self.hub.runner._scratch() as (state, cwd):
            command = self.hub.runner.command(cwd, "gemini", state, [])
        self.assertEqual(command[0], "/usr/bin/bwrap")
        with self.assertRaises(ValueError):
            Config(host="pi.example.ts.net", home=self.home, bwrap="/nowhere/bwrap")


class TimeoutTest(HubCase):
    timeout = 1.5

    async def test_timeout_kills_the_whole_tree(self):
        started = time.monotonic()
        _, results = await self.ask("gemini:sleep=60")
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(results["gemini"]["code"], "timeout")
        self.assertEqual(results["claude"]["status"], "answered")
        self.assertFalse(stray_children())
