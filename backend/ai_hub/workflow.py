"""The Barrack worker: takes one task at a time from plan to merge.

Each turn does one step and saves its result, so a restart repeats at most the step that was
cut off. Git moves are saved as a journal first and finished from there. Decisions arrive
through act(), between two awaits of the worker, and are saved with their receipt.
"""

import asyncio
import logging
import subprocess
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import agents
from .agents import NAMES, OWNER, Stop, failure
from .config import Config
from .gitwork import Changed, Git, Unsafe
from .runner import Runner
from .store import Rejected, Store, now
from .tasks import ACTIONS, MAX_CALLS, TERMINAL, Tasks, allowed, layers_to_fix
from .testbox import SandboxError, TestBox

log = logging.getLogger("ai_hub")
CHECK_EVERY = 30 * 60
AFTER = {"compute": "visual", "visual": "tests"}


def later(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def seconds_until(moment: str) -> float:
    return (datetime.fromisoformat(moment) - datetime.now(UTC)).total_seconds()


class Workflow:
    def __init__(self, config: Config, store: Store, runner: Runner, git: Git):
        self.config = config
        self.store = store
        self.tasks: Tasks = store.tasks
        self.runner = runner
        self.git = git
        self.box = TestBox(config)
        self.enabled = True  # off in tests that look at other things
        self.started = time.time()
        self.event = asyncio.Event()
        self.job: asyncio.Task | None = None
        self.worker: asyncio.Task | None = None

    # Requests

    def modify(self, project_id: str, task_id: str, prompt: str) -> tuple[dict, bool]:
        known = self.tasks.load(task_id)
        if known:
            same = (known["project_id"], known["type"], known["text"])
            if same != (project_id, "modify", prompt):
                raise Rejected("task_id_conflict")
            return {"task_id": task_id, "version": 1}, False
        self.store.require_active(project_id)
        if self.tasks.busy(project_id):
            raise Rejected("project_busy")
        with self.store.db:
            self.store._begin()
            self.tasks.add(project_id, "modify", prompt, now(), task_id)
        self.wake()
        return {"task_id": task_id, "version": 1}, True

    def read(self, task_id: str) -> dict:
        doc = self.tasks.load(task_id)
        if not doc or not self.store.is_active(doc["project_id"]):
            raise Rejected("task_not_found")
        return self.tasks.public(doc)

    def act(self, task_id: str, action_id: str, version: int, action: str) -> tuple[dict, bool]:
        db = self.store.db
        known = db.execute("SELECT * FROM actions WHERE action_id = ?", (action_id,)).fetchone()
        if known:
            if (known["task_id"], known["version"], known["action"]) != (task_id, version, action):
                raise Rejected("action_id_conflict")
            return {"task_id": task_id, "version": known["receipt"]}, False
        self.read(task_id)  # refuses missing and archived ones
        doc = self.tasks.load(task_id)
        if doc["version"] != version:
            raise Rejected("stale_task")
        if action not in allowed(doc):
            raise Rejected("action_not_allowed")
        at, before = now(), doc["status"]
        self._decide(doc, action, at)
        with db:
            self.store._begin()
            self.tasks.write(doc, at)
            db.execute(
                "INSERT INTO actions VALUES (?, ?, ?, ?, ?, ?)",
                (action_id, task_id, version, action, doc["version"], at),
            )
            self.tasks.note(task_id, at, "decision", action=action, head=doc["head"])
        if doc["status"] == "cancelling" and before in ("running", "waiting_reset") and self.job:
            self.job.cancel()
        self.wake()
        return {"task_id": task_id, "version": doc["version"]}, True

    def _decide(self, doc: dict, action: str, at: str):
        if action == "start":
            doc["status"] = "queued"
        elif action == "cancel" and doc["status"] in ("not_started", "queued"):
            doc["status"] = "cancelled"
        elif action in ("cancel", "reject", "discard"):
            doc["_outcome"] = {"cancel": "cancelled", "reject": "rejected"}.get(action, "discarded")
            self._close(doc, "cancelled" if action == "cancel" else "completed", at)
            doc["status"], doc["error"] = "cancelling", None
        elif action == "wait":
            doc["status"] = "waiting_reset"
            doc["_waits"] = True
            doc["_next_check"] = doc["error"]["reset_at"] or later(CHECK_EVERY)
        else:
            if action == "approve":
                self._close(doc, "completed", at)
                doc["step"] = "compute"
            elif action == "fix":
                self._close(doc, "completed", at)
                doc["_findings"], doc["_tests"] = doc["audit"]["findings"], doc["tests"]
                doc["tests"] = doc["audit"] = None
                doc["round"] += 1
                doc["step"] = "compute"
            elif action == "merge":
                self._close(doc, "completed", at)
                doc["step"] = "merge"
            doc["error"] = None  # resume keeps its step
            doc["status"] = "running"

    # The worker

    def wake(self):
        self.event.set()

    def start(self):
        if self.enabled:
            self.worker = asyncio.create_task(self._work())

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)

    async def _work(self):
        await asyncio.to_thread(self._sweep)
        while True:
            self.event.clear()
            wait = None
            try:
                doc = self.tasks.holder() or self.tasks.next_queued()
                if doc:
                    if doc["status"] in ("queued", "running", "cancelling"):
                        await self._job(self._turn(doc["task_id"]))
                        continue
                    if doc["status"] == "waiting_reset":
                        wait = seconds_until(doc["_next_check"])
                        if wait <= 0:
                            await self._job(self._probe(doc["task_id"]))
                            continue
            except Exception as problem:
                log.error("barrack worker: %s", type(problem).__name__)
                wait = 5
            try:
                async with asyncio.timeout(wait):
                    await self.event.wait()
            except TimeoutError:
                pass

    def _sweep(self):
        try:
            self.box.sweep()
        except Exception as problem:
            log.error("test jobs: %s", type(problem).__name__)

    async def _job(self, work):
        """Run cancellable work. A decision may cancel the job, stopping the hub cancels both."""
        self.job = asyncio.create_task(work)
        try:
            await asyncio.wait({self.job})
        except asyncio.CancelledError:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)
            raise
        finally:
            job, self.job = self.job, None
        if not job.cancelled() and job.exception():
            raise job.exception()

    async def _turn(self, task_id: str):
        doc = self.tasks.load(task_id)
        if doc["status"] not in ("queued", "running", "cancelling"):
            return  # decided between being picked and getting here
        try:
            if doc["status"] == "queued":
                doc["status"], doc["step"] = "running", "plan"
                self._save(doc)
            elif doc["status"] == "cancelling":
                await self._cleanup(doc)
            elif doc.get("_journal"):
                await self._finish_journal(doc)
            elif not doc["base"]:
                await self._prepare(doc)
            else:
                await getattr(self, f"_do_{doc['step']}")(doc)
        except Exception as problem:
            stop = self._reason(problem)
            log.error("task=%s step=%s failed: %s (%s)", task_id, doc["step"], stop.code,
                      type(problem.__cause__ or problem).__name__)  # fmt: skip
            self._fail(task_id, stop)

    @staticmethod
    def _reason(problem: Exception) -> Stop:
        if isinstance(problem, Stop):
            return problem
        if isinstance(problem, Changed):
            return Stop("repo_changed")
        if isinstance(problem, Unsafe):
            return Stop("unsafe_path")
        if isinstance(problem, SandboxError):
            return Stop("sandbox_error")
        if isinstance(problem, (OSError, subprocess.SubprocessError, ValueError)):
            return Stop("repo_error")
        return Stop("internal_error")

    def _fail(self, task_id: str, stop: Stop):
        doc = self.tasks.load(task_id)
        if doc["status"] in TERMINAL:
            return
        error = failure(stop.code, stop.model, stop.message)
        last = doc["steps"][-1] if doc["steps"] else None
        if not last or last["status"] not in ("running", "waiting"):
            self._open(doc, stop.model)
        self._close(doc, "failed", now(), error)
        doc["status"], doc["error"] = "failed", error
        doc["_journal"] = None
        self._save(doc, "failed", code=stop.code)

    # Saving

    def _save(self, doc: dict, kind: str | None = None, **data):
        at = now()
        with self.store.db:
            self.store._begin()
            self.tasks.write(doc, at)
            if kind:
                self.tasks.note(doc["task_id"], at, kind, step=doc["step"], round=doc["round"],
                                head=doc["head"], **data)  # fmt: skip

    def _open(self, doc: dict, model: str | None, status: str = "running"):
        """Append the record of an attempt at the current step."""
        at = now()
        self._close(doc, "interrupted", at)
        doc["steps"].append({
            "step": doc["step"], "round": doc["round"], "model": model, "status": status,
            "started_at": at, "finished_at": None, "head": doc["head"], "error": None,
        })  # fmt: skip

    @staticmethod
    def _close(doc: dict, status: str, at: str, error: dict | None = None):
        if doc["steps"] and doc["steps"][-1]["status"] in ("running", "waiting"):
            doc["steps"][-1].update(status=status, finished_at=at, error=error, head=doc["head"])

    def _project(self, doc: dict) -> tuple[dict, tuple[str, str]]:
        row = self.store.project_row(doc["project_id"])
        return row, (row["project_id"], row["name"])

    async def _thread(self, work, *args):
        """Blocking work that always finishes, so that cleanup never runs beside it."""
        running = asyncio.ensure_future(asyncio.to_thread(work, *args))
        try:
            return await asyncio.shield(running)
        except asyncio.CancelledError:
            await asyncio.wait({running})
            if not running.cancelled():
                running.exception()
            raise

    # Git moves

    async def _prepare(self, doc: dict):
        _, project = self._project(doc)
        main, base = await self._thread(self.git.prepare, project, doc["task_id"])
        doc.update(base=base, head=base, diff="", _main=main)
        doc["_journal"] = {"op": "branch", "old": None, "new": base}
        self._save(doc)

    async def _finish_journal(self, doc: dict):
        journal, task_id = doc["_journal"], doc["task_id"]
        _, project = self._project(doc)
        if journal["op"] == "merge":
            await self._thread(
                self.git.merge, project, task_id, doc["_main"], doc["head"], self.started
            )
            await self._thread(self.git.drop_branch, project, task_id, {doc["head"]})
            self._close(doc, "completed", now())
            doc.update(status="merged", tag=f"merge/{task_id}", _journal=None)
            self._save(doc, "merged")
            log.info("task=%s merged", task_id)
            return
        await self._thread(
            self.git.move_branch, project, task_id, journal["old"], journal["new"]
        )
        doc["_journal"] = None
        if journal["op"] == "advance":
            doc["head"], doc["diff"] = journal["new"], journal["diff"]
            self._close(doc, "completed", now())
            doc["step"] = AFTER[doc["step"]]
            self._save(doc, "committed")
        else:
            self.tasks.save(doc, now(), visible=False)

    async def _cleanup(self, doc: dict):
        if doc["base"]:
            _, project = self._project(doc)
            expected = {doc["head"], (doc.get("_journal") or {}).get("new")}
            await self._thread(self.git.drop_branch, project, doc["task_id"], expected)
        doc["status"], doc["_journal"] = doc.get("_outcome") or "cancelled", None
        self._save(doc, doc["status"])

    # Model calls

    async def _ask(self, doc: dict, model: str) -> tuple[dict, str | None]:
        """Returns the current document and the reply, or None if the task is paused."""
        step = doc["step"]
        row, project = self._project(doc)
        files = await self._thread(self.git.files, project, doc["head"])
        env = agents.environment(self.box.packages(), self.config.python)
        text = agents.instruction(step, doc, row, agents.snapshot(files), env)
        if doc["calls"] >= MAX_CALLS:
            raise Stop("call_limit", model)
        self._open(doc, model)
        doc["calls"] += 1
        self._save(doc)
        began = time.monotonic()
        outcome = await self.runner.agent(model, step, text)
        seconds = round(time.monotonic() - began, 1)
        code = outcome.code
        if outcome.refused and code in ("", "model_error"):
            code = "refused"  # a refusal often comes with no text, which parses as an error
        doc = self.tasks.load(doc["task_id"])
        log.info("task=%s step=%s model=%s result=%s seconds=%.1f",
                 doc["task_id"], step, model, code or "answered", seconds)  # fmt: skip
        self.tasks.log(doc["task_id"], now(), "call", step=step, round=doc["round"], model=model,
                       result=code or "answered", seconds=seconds, head=doc["head"],
                       reply=outcome.text)  # fmt: skip
        if code in ("limit_reached", "sign_in_required"):
            if not outcome.worked:
                doc["calls"] -= 1  # turned away before any work
            if doc["calls"] >= MAX_CALLS:
                raise Stop("call_limit", model)
            self._pause(doc, model, code, outcome.reset_at)
            return doc, None
        if code:
            raise Stop(code, model)
        doc["_waits"] = False
        return doc, outcome.text

    def _pause(self, doc: dict, model: str, code: str, reset_at: str | None):
        error = failure(code, model, reset_at=reset_at)
        doc["error"], doc["status"] = error, code
        doc["steps"][-1].update(status="waiting", error=error)
        if code == "limit_reached" and doc.get("_waits"):
            doc["status"] = "waiting_reset"
            doc["_next_check"] = self._next(reset_at)
        self._save(doc, "paused", code=code)

    @staticmethod
    def _next(reset_at: str | None) -> str:
        return reset_at if reset_at and seconds_until(reset_at) > 0 else later(CHECK_EVERY)

    async def _probe(self, task_id: str):
        """A limit may be over. Ask for free where possible, otherwise try the step again."""
        doc = self.tasks.load(task_id)
        if doc["status"] != "waiting_reset":
            return
        model = doc["error"]["model"]
        used_up, reset_at = await self.runner.usage(model)
        doc = self.tasks.load(task_id)
        if used_up:
            doc["_next_check"] = self._next(reset_at)
            doc["error"] = failure("limit_reached", model, reset_at=reset_at)
        else:
            doc["status"], doc["error"] = "running", None
        self._save(doc)

    # Steps

    async def _do_plan(self, doc: dict):
        doc, reply = await self._ask(doc, "gpt")
        if reply is not None:
            doc["plan"] = agents.read_plan(reply)
            self._advance(doc, "critique")

    async def _do_critique(self, doc: dict):
        doc, reply = await self._ask(doc, "gemini")
        if reply is not None:
            doc["critique"] = agents.read_critique(reply)
            self._close(doc, "completed", now())
            doc["step"], doc["status"] = "approve", "awaiting_approval"
            self._open(doc, None, "waiting")
            self._save(doc)

    def _advance(self, doc: dict, step: str):
        self._close(doc, "completed", now())
        doc["step"] = step
        self._save(doc)

    async def _do_compute(self, doc: dict):
        await self._write(doc)

    async def _do_visual(self, doc: dict):
        await self._write(doc)

    async def _write(self, doc: dict):
        layer = doc["step"]
        model = OWNER[layer]
        wanted = (
            any(f["layer"] == layer for f in doc["_findings"])
            if doc["round"]
            else doc["plan"][layer]
        )
        if not wanted:
            self._open(doc, None)
            self._close(doc, "skipped", now())
            doc["step"] = AFTER[layer]
            self._save(doc)
            return
        doc, reply = await self._ask(doc, model)
        if reply is None:
            return
        _, project = self._project(doc)
        head = doc["head"]
        files = await self._thread(self.git.files, project, head)
        edits = agents.read_edits(reply, layer, files)
        after = {p: f for p, f in files.items() if edits.get(p, "") is not None}
        after |= {p: ("", t.encode()) for p, t in edits.items() if t is not None}
        agents.snapshot(after)
        title = f"{NAMES[model]}: {layer} layer" + (f", fix {doc['round']}" if doc["round"] else "")
        commit = await self._thread(
            self.git.commit, project, head, edits, f"{title}\n\nTask: {doc['task_id']}"
        )
        diff = await self._thread(self.git.diff, project, doc["base"], commit)
        if len(diff.encode()) > agents.MAX_DIFF:
            raise Stop("context_limit", model)
        doc["_journal"] = {"op": "advance", "old": head, "new": commit, "diff": diff}
        self.tasks.save(doc, now(), visible=False)

    async def _do_tests(self, doc: dict):
        self._open(doc, None)
        self._save(doc)
        _, project = self._project(doc)
        with tempfile.TemporaryDirectory(
            dir=self.config.data, prefix="scratch-", ignore_cleanup_errors=True
        ) as folder:
            source = Path(folder, "project")
            await self._thread(self.git.export, project, doc["head"], source)
            result = await self.box.run(source)
        doc["tests"] = {"head": doc["head"], **result}
        self._close(doc, "completed", now())
        doc["step"] = "audit"
        self._save(doc, "tests", result=doc["tests"])

    async def _do_audit(self, doc: dict):
        doc, reply = await self._ask(doc, "gemini")
        if reply is None:
            return
        audit = agents.read_audit(reply, doc["tests"]["status"] != "passed")
        doc["audit"] = {**audit, "head": doc["head"]}
        self._close(doc, "completed", now())
        doc["step"], doc["status"] = "review", "awaiting_review"
        self._open(doc, None, "waiting")
        self._save(doc)

    async def _do_merge(self, doc: dict):
        _, project = self._project(doc)
        self._open(doc, None)
        self._save(doc)
        await self._thread(
            self.git.before_merge, project, doc["task_id"], doc["_main"], doc["base"], doc["head"]
        )
        doc["_journal"] = {"op": "merge"}
        self.tasks.save(doc, now(), visible=False)


__all__ = ["ACTIONS", "Workflow", "layers_to_fix"]
