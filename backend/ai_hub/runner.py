"""Runs the model calls for each accepted turn, independent of any browser."""

import asyncio
import json
import logging
import os
import shutil
import signal
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .config import MODELS, Config
from .agents import MAX_GEMINI, SYSTEM
from . import usage
from .providers import PROVIDERS, Codex, Outcome, Role, chat_role, json_lines, message
from .sandbox import wrap
from .store import Store
from .usage import utc

log = logging.getLogger("ai_hub")
CATALOGUE_MAX_AGE = 24 * 3600
PROBE = "Reply with OK and nothing else."


def joined(prompts: list[str]) -> str:
    """The current prompt, preceded by any this model's session never received."""
    *missed, current = prompts
    if not missed:
        return current
    parts = [f"[Earlier message {i} that you did not receive]\n{p}" for i, p in enumerate(missed, 1)]
    return "\n\n".join([*parts, f"[Current message]\n{current}"])


class Runner:
    def __init__(self, config: Config, store: Store):
        self.config = config
        self.store = store
        self.chats = config.data / "chats"
        self.tasks: set[asyncio.Task] = set()
        self.readings: dict[str, asyncio.Task] = {}
        self.closing = False
        self.catalogue_lock = asyncio.Lock()

    def recover(self):
        """After a restart: close unfinished results and drop half-made session copies."""
        for model in MODELS:
            self.store.interrupt(model, message(model, "interrupted"))
        for folder in self.chats.glob("*/*"):
            if folder.name in MODELS:
                session = self.store.session(folder.parent.name, folder.name)
                self._prune(folder, session["rev"] if session else None)
        for folder in self.config.data.glob("scratch-*"):
            shutil.rmtree(folder, ignore_errors=True)

    def start(self, chat_id: str, turn_id: str):
        for model in MODELS:
            task = asyncio.create_task(self._answer(chat_id, turn_id, model))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def stop(self):
        """Kill running calls. Their results stay pending for recover() to close."""
        self.closing = True
        jobs = [*self.tasks, *self.readings.values()]
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def _answer(self, chat_id: str, turn_id: str, model: str):
        started = time.monotonic()
        attempts = 0
        folder = self.chats / chat_id / model
        try:
            session = self.store.session(chat_id, model)
            if session and not (folder / session["rev"]).is_dir():
                session = None  # saved state is gone, so begin again with every prompt
            seq, prompts = self.store.prompts(turn_id, session["last_seq"] if session else 0)
            prompt = joined(prompts)
            async with asyncio.timeout(self.config.timeout):
                while True:
                    attempts += 1
                    # Each attempt gets a fresh copy of the last good session, so a failed
                    # one leaves no trace and its prompt is still known to be missing.
                    rev = uuid.uuid4().hex
                    state = await asyncio.to_thread(self._copy_state, folder, session, rev)
                    began = time.monotonic()
                    outcome = await self._call(
                        chat_id, model, state, session and session["session_id"], prompt
                    )
                    quick = time.monotonic() - began <= self.config.quick
                    if not (outcome.temporary and quick and attempts == 1):
                        break
                    log.info("%s: temporary error (%s), retrying", model, outcome.code)
                    await asyncio.sleep(self.config.retry_delay)
                if outcome.code == "limit_reached" and not outcome.reset_at:
                    outcome.reset_at = await self._reset_time(model)
        except TimeoutError:
            outcome = Outcome(code="timeout")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # The type only: details could hold prompt text or paths.
            log.error("%s: hub error %s", model, type(error).__name__)
            outcome = Outcome(code="model_error")

        if outcome.code:
            self.store.fail(
                turn_id, model, outcome.code, message(model, outcome.code), outcome.reset_at
            )
        else:
            self.store.answer(
                turn_id, model, outcome.text,
                chat_id=chat_id, session_id=outcome.session_id, rev=rev, seq=seq,
            )  # fmt: skip
        log.info(
            "turn=%s model=%s result=%s attempts=%d tools=%s seconds=%.1f",
            turn_id, model, outcome.code or "answered", attempts,
            ",".join(outcome.tools) or "none", time.monotonic() - started,
        )  # fmt: skip
        session = self.store.session(chat_id, model)
        await asyncio.to_thread(self._prune, folder, session["rev"] if session else None)

    def _copy_state(self, folder: Path, session: dict | None, rev: str) -> Path:
        state = folder / rev
        if session:
            shutil.copytree(folder / session["rev"], state, symlinks=True)
        else:
            state.mkdir(parents=True)
        return state

    def _prune(self, folder: Path, keep: str | None):
        if folder.is_dir():
            for rev in folder.iterdir():
                if rev.name != keep:
                    shutil.rmtree(rev, ignore_errors=True)

    @contextmanager
    def _scratch(self):
        """A private home and an empty working folder for a CLI call outside any chat."""
        with tempfile.TemporaryDirectory(
            dir=self.config.data, prefix="scratch-", ignore_cleanup_errors=True
        ) as folder:
            state, cwd = Path(folder, "home"), Path(folder, "cwd")
            state.mkdir()
            cwd.mkdir()
            yield state, cwd

    def command(
        self, cwd: Path, model: str, state: Path, args: list[str], role: Role | None = None
    ) -> list[str]:
        provider = PROVIDERS[model]
        role = role or chat_role(model)
        return wrap(
            self.config.bwrap,
            home=self.config.home,
            state=state,
            cwd=cwd,
            binary=self.config.binaries[model],
            mounts=provider.mounts(self.config.home, state, self.config.data, role),
            env=provider.env(self.config.home),
            args=args,
        )

    async def _call(self, chat_id, model, state, session_id, prompt) -> Outcome:
        provider = PROVIDERS[model]
        if not all(login.exists() for login in provider.logins(self.config.home)):
            return Outcome(code="sign_in_required")
        if model == "gemini" and len(prompt.encode()) > MAX_GEMINI:
            return Outcome(code="context_limit")
        if model == "gpt":
            await self._refresh_catalogue()
        cwd = self.chats / chat_id / "cwd"
        cwd.mkdir(parents=True, exist_ok=True)
        args = provider.args(session_id, self.config.models.get(model), chat_role(model))
        out, err = await self._exec(self.command(cwd, model, state, args), prompt)
        outcome = provider.parse(out, err)
        self._note(model, out, outcome)
        return outcome

    def _note(self, model: str, out: str, outcome: Outcome):
        """Every Claude call tells how much of the account's limits is used."""
        if model != "claude":
            if outcome.code in ("limit_reached", "sign_in_required"):
                self.store.save_usage(model, usage.reading(None, None, outcome.code))
            elif not self.closing and model not in self.readings:  # free, but takes a few seconds
                self.readings[model] = task = asyncio.create_task(self.refresh(model))
                task.add_done_callback(lambda _: self.readings.pop(model))
            return
        found = usage.claude(json_lines(out))
        if not found and outcome.code in ("limit_reached", "sign_in_required"):
            found = usage.reading(None, None, outcome.code)
        if found:
            self.store.save_usage(model, found)

    def signed_in(self, model: str) -> bool:
        return all(login.exists() for login in PROVIDERS[model].logins(self.config.home))

    async def refresh(self, model: str):
        """Save a new reading for GPT or Gemini. Makes no model call."""
        if not self.signed_in(model):
            found = usage.reading(None, None, "sign_in_required")
        else:
            try:
                raw = await self._raw_usage(model)
                found = usage.agy(raw) if model == "gemini" else usage.codex(raw)
            except Exception as error:
                log.warning("%s: no usage reading (%s)", model, type(error).__name__)
                found = usage.reading(None, None)
        self.store.save_usage(model, found)

    async def probe(self) -> Outcome:
        """Claude tells its usage only with a call, so make the smallest one."""
        before = self.store.usage()["claude"]["observed_at"]
        outcome = await self._agent("claude", "probe", "Reply with OK.", PROBE, chosen="haiku")
        if self.store.usage()["claude"]["observed_at"] == before:
            known = outcome.code if outcome.code in ("limit_reached", "sign_in_required") else None
            self.store.save_usage("claude", usage.reading(None, None, known))
        return outcome

    async def agent(self, model: str, step: str, prompt: str, system: str = "") -> Outcome:
        """One Barrack call: no chat, no memory, no files, and no retry."""
        if model == "gemini" and len(prompt.encode()) > MAX_GEMINI:
            return Outcome(code="context_limit")  # better than an answer to half of it
        outcome = await self._agent(model, step, prompt, system)
        if outcome.code == "model_error" and not outcome.worked and not await self._sandboxed():
            return Outcome(code="sandbox_error")  # not this model's fault
        return outcome

    async def _sandboxed(self) -> bool:
        """Whether bubblewrap itself works here."""
        command = [
            self.config.bwrap, "--unshare-all", "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/lib", "/lib", "--proc", "/proc", "--dev", "/dev",
            "--", "/usr/bin/echo", "ok",
        ]  # fmt: skip
        try:
            async with asyncio.timeout(20):
                return (await self._exec(command))[0] == "ok\n"
        except (OSError, TimeoutError):
            return False

    async def _agent(
        self, model: str, step: str, prompt: str, system: str, chosen: str | None = None
    ) -> Outcome:
        provider = PROVIDERS[model]
        role = Role(system or SYSTEM[step], search=step == "critique")
        with self._scratch() as (state, cwd):  # if this fails, the hub has a problem
            try:
                if not all(login.exists() for login in provider.logins(self.config.home)):
                    return Outcome(code="sign_in_required")
                async with asyncio.timeout(self.config.task_timeout):
                    if model == "gpt":
                        await self._refresh_catalogue()
                    args = provider.args(None, chosen or self.config.models.get(model), role)
                    out, err = await self._exec(
                        self.command(cwd, model, state, args, role), prompt
                    )
                outcome = provider.parse(out, err)
                outcome.worked, outcome.refused = provider.began(out)
                self._note(model, out, outcome)
            except TimeoutError:
                return Outcome(code="timeout", worked=True)
            except Exception as error:
                log.error("%s: hub error %s", model, type(error).__name__)
                return Outcome(code="model_error")
        if outcome.code == "limit_reached" and not outcome.reset_at:
            outcome.reset_at = await self._reset_time(model)
        return outcome

    async def _exec(self, command: list[str], text: str = "") -> tuple[str, str]:
        """Run to completion. However this ends, the whole process tree is gone after it."""
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env(),
            start_new_session=True,
        )
        try:
            out, err = await process.communicate(text.encode())
        finally:
            # Killing bwrap ends its PID namespace, and with it every descendant.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
        return out.decode(errors="replace"), err.decode(errors="replace")

    def _env(self) -> dict[str, str]:
        """Nothing inherited, so an API key in the environment can never be used."""
        return {"HOME": str(self.config.home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}

    async def _refresh_catalogue(self):
        """Keep a tool-free copy of codex's model list. This makes no model call."""
        path = self.config.data / "codex-models.json"
        async with self.catalogue_lock:
            if path.exists() and time.time() - path.stat().st_mtime < CATALOGUE_MAX_AGE:
                return
            try:
                with self._scratch() as (state, cwd):
                    async with asyncio.timeout(30):
                        out, _ = await self._exec(
                            self.command(cwd, "gpt", state, ["debug", "models"])
                        )
                trimmed = Codex.trim_catalogue(out)
            except (OSError, TimeoutError, ValueError, KeyError, TypeError):
                if not path.exists():
                    raise  # without it GPT would be offered tools, so do not call it
                log.warning("gpt: could not refresh the model list, using the saved one")
                return
            temporary = path.with_suffix(".tmp")
            temporary.write_text(trimmed)
            temporary.replace(path)

    async def _reset_time(self, model: str) -> str | None:
        """Ask the CLI when a limit resets. Free of model calls, and best effort."""
        return (await self.usage(model))[1]

    async def usage(self, model: str) -> tuple[bool, str | None]:
        """Whether a limit is known to be used up, and when it resets. Makes no model call."""
        try:
            if model == "gemini":
                return agy_limit(await self._raw_usage(model))
            if model == "gpt":
                return codex_limit(await self._raw_usage(model))
        except Exception as error:
            log.warning("%s: no reset time (%s)", model, type(error).__name__)
        return False, None

    async def _raw_usage(self, model: str) -> dict:
        """What GPT's or Gemini's CLI reports about its limits."""
        with self._scratch() as (state, cwd):
            async with asyncio.timeout(20):
                if model == "gpt":
                    return await self._codex_limits(self.command(cwd, model, state, ["app-server"]))
                command = self.command(cwd, model, state, ["usage", "--json"])
                return json.loads((await self._exec(command))[0])

    async def _codex_limits(self, command: list[str]) -> dict:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=self._env(), start_new_session=True,
        )  # fmt: skip

        def send(**request):
            process.stdin.write(json.dumps(request).encode() + b"\n")

        try:
            info = {"clientInfo": {"name": "ai-hub", "version": "1"}}
            send(id=1, method="initialize", params=info)
            async for line in process.stdout:
                reply = json.loads(line)
                if reply.get("id") == 1:
                    send(method="initialized")
                    send(id=2, method="account/rateLimits/read")
                elif reply.get("id") == 2:
                    return reply["result"]["rateLimits"]
            return {}
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()


def codex_limit(limits: dict) -> tuple[bool, str | None]:
    windows = [limits.get("primary") or {}, limits.get("secondary") or {}]
    full = [w for w in windows if w.get("usedPercent", 0) >= 100]
    times = [w["resetsAt"] for w in full if w.get("resetsAt")]
    return bool(full), utc(max(times)) if times else None


def agy_limit(usage: dict) -> tuple[bool, str | None]:
    full = [
        bucket
        for group in usage["command"]["data"]["groups"]
        for bucket in group["buckets"]
        if bucket["id"].startswith("gemini") and bucket.get("remaining_fraction", 1) <= 0
    ]
    times = []
    for bucket in full:
        try:
            moment = datetime.fromisoformat(bucket["reset_time"])
            if moment.tzinfo:
                times.append(moment.timestamp())
        except (KeyError, TypeError, ValueError):
            pass  # no usable time, so the hub checks every 30 minutes instead
    return bool(full), utc(max(times)) if times else None
