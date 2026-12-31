"""The Barrack worker: takes one task at a time from plan to merge.

Each turn does one step and saves its result, so a restart repeats at most the step that was
cut off. Git moves are saved as a journal first and finished from there. Decisions arrive
through act(), between two awaits of the worker, and are saved with their receipt.

A writing step tries up to three models on one frozen instruction. doc["_work"] says where it is:
the model whose turn it is, and for an edit outside the layer the vote on it. The instruction and
a reply that is not dealt with yet are kept as payloads, so neither is asked for twice.
"""

import asyncio
import json
import logging
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import agents, gpu
from .agents import NAMES, WRITERS, ModelFailed, Stop, failure
from .config import Config
from .datasets import DataError, Datasets
from .gitwork import Changed, Git, RepoError, Unsafe
from .runner import Runner
from .store import Rejected, Store, now
from .tasks import ACTIONS, TERMINAL, Tasks, allowed, decision, to_fix
from .testbox import SandboxError, TestBox

log = logging.getLogger("ai_hub")
CHECK_EVERY = 30 * 60
AFTER = {"compute": "visual", "visual": "tests"}
# Trouble that is not the change's fault. Automate waits for you instead of failing the task.
HOLDS = {
    "repo_changed", "repo_error", "sandbox_error", "data_missing", "invalid_data", "data_changed",
    "disk_full", "context_limit", "internal_error", "gpu_busy", "gpu_unavailable", "model_missing",
    "invalid_model", "model_changed",
}  # fmt: skip
OPEN = ("running", "waiting")


def later(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def seconds_until(moment: str) -> float:
    return (datetime.fromisoformat(moment) - datetime.now(UTC)).total_seconds()


class Workflow:
    def __init__(
        self, config: Config, store: Store, runner: Runner, git: Git, datasets: Datasets
    ):
        self.config = config
        self.store = store
        self.tasks: Tasks = store.tasks
        self.runner = runner
        self.git = git
        self.datasets = datasets
        self.box = TestBox(config)
        self.auto = None  # Automate, which clears each step of its own tasks
        self.check = None  # Training.check
        self.bases = list  # the base models that may be named to the models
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
        if self.tasks.busy(project_id) or self.store.cycles.owner() == project_id:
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
        if doc["automatic"] or action not in allowed(doc):
            raise Rejected("action_not_allowed")
        before = doc["status"]
        self._decided(doc, action, action_id)
        if doc["status"] == "cancelling" and before in ("running", "waiting_reset") and self.job:
            self.job.cancel()
        self.wake()
        return {"task_id": task_id, "version": doc["version"]}, True

    def _decided(self, doc: dict, action: str, action_id: str | None = None):
        """Save a decision, yours with its receipt or Automate's."""
        at, task_id, version = now(), doc["task_id"], doc["version"]
        crossing = self._decide(doc, action, at)
        with self.store.db:
            self.store._begin()
            self.tasks.write(doc, at)
            if action_id:
                self.store.db.execute(
                    "INSERT INTO actions VALUES (?, ?, ?, ?, ?, ?)",
                    (action_id, task_id, version, action, doc["version"], at),
                )
            self.tasks.note(task_id, at, "decision", action=action, head=doc["head"],
                            automatic=doc["automatic"])  # fmt: skip
            if crossing:
                self.tasks.note(task_id, at, "crossing", **crossing)

    def _decide(self, doc: dict, action: str, at: str) -> dict | None:
        """Apply a decision. Returns the log entry of a vote it cut short, if any."""
        crossing = None
        if action == "start" or (action == "resume" and doc["status"] == "paused"):
            doc["status"], doc["error"] = "queued", None
        elif action == "cancel" and not doc["base"] and doc["status"] in (
            "not_started", "queued", "paused",
        ):  # fmt: skip
            doc["status"] = "cancelled"
        elif action in ("cancel", "reject", "discard"):
            doc["_outcome"] = {"cancel": "cancelled", "reject": "rejected"}.get(action, "discarded")
            crossing = self._abandon(doc)
            for record in doc["steps"] if action == "cancel" else doc["steps"][-1:]:
                if record["status"] in OPEN:
                    done = "cancelled" if action == "cancel" else "completed"
                    record.update(status=done, finished_at=at, error=None, head=doc["head"])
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
                doc["_findings"], doc["_tests"] = to_fix(doc), doc["tests"]
                doc["tests"] = doc["audit"] = None
                doc["round"] += 1
                doc["step"] = "compute"
            elif action == "merge":
                self._close(doc, "completed", at)
                doc["step"] = "merge"
            doc["error"] = None  # resume keeps its step
            doc["status"] = "running"
        return crossing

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
        while True:
            self.event.clear()
            wait = None
            try:
                doc = self.tasks.next_quick() or self.tasks.holder() or self.tasks.next_queued()
                if doc and not self._called_off(doc):
                    if doc["automatic"] and not self.auto.stopping() and (pick := decision(doc)):
                        self._decided(doc, pick)
                        continue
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

    def _called_off(self, doc: dict) -> bool:
        """Off came before this automatic task began. The coordinator cancels it."""
        return (doc["automatic"] and doc["type"] != "return" and doc["status"] == "queued"
                and not doc["step"] and self.auto.stopping())  # fmt: skip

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
                first = "merge" if doc["type"] == "return" else "plan"
                doc["status"], doc["step"] = "running", doc["step"] or first
                self._save(doc)
            elif doc["status"] == "cancelling":
                await self._cleanup(doc)
            elif doc.get("_journal"):
                await self._finish_journal(doc)
            elif doc["automatic"] and doc["step"] != "merge" and not await self._cleared(doc):
                pass
            elif not doc["base"]:
                await self._prepare(doc)
            else:
                await getattr(self, f"_do_{doc['step']}")(doc)
        except Exception as problem:
            stop = self._reason(problem)
            held = self.tasks.load(task_id)
            if held["automatic"] and held["type"] != "return" and stop.code in HOLDS:
                if stop.code != "gpu_busy":  # only seen after Off, and nothing to resume
                    self.auto.hold(stop.code, None, stop.message)
                self._park(held, failure(stop.code, None, stop.message))
                return
            log.error("task=%s step=%s failed: %s (%s)", task_id, doc["step"], stop.code,
                      type(problem.__cause__ or problem).__name__)  # fmt: skip
            self._fail(task_id, stop)

    async def _cleared(self, doc: dict) -> bool:
        """Whether an automatic task may take its next step. If not, it leaves the slot."""
        if not self.auto.stopping():
            model = self._next_model(doc)
            clear = await self.auto.clear(model)
            doc |= self.tasks.load(doc["task_id"])
            if clear and not self.auto.stopping():
                return True
        if self.auto.stopping():
            doc["automatic"] = False  # yours from here on
        self._park(doc)
        return False

    def _park(self, doc: dict, error: dict | None = None):
        writer = self._writer(doc)
        if doc["steps"] and doc["steps"][-1] is not writer:
            self._close(doc, "interrupted", now(), error)
        doc["status"], doc["error"] = "paused", error
        self._save(doc, "paused", code=error and error["code"])

    @staticmethod
    def _next_model(doc: dict) -> str | None:
        step, work = doc["step"], doc.get("_work") or {}
        if step in WRITERS:
            return work.get("model") or WRITERS[step][0]
        if step == "vote":
            return work["voters"][work["voter"]]
        if step == "audit":
            return "claude" if doc.get("_gemini_wrote") else "gemini"
        return {"plan": "gpt", "critique": "gemini"}.get(step)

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
        if isinstance(problem, DataError):
            return Stop(problem.code, None, problem.message)
        if isinstance(problem, RepoError):
            return Stop("repo_error")
        return Stop("internal_error")

    def _fail(self, task_id: str, stop: Stop):
        doc = self.tasks.load(task_id)
        if doc["status"] in TERMINAL:
            return
        error, at = failure(stop.code, stop.model, stop.message), now()
        writer = self._writer(doc)
        voting = writer and writer["crossing"]["status"] == "pending"
        crossing = None
        if writer and writer["status"] in OPEN and not voting:  # its edit was allowed, but could not be applied
            writer.update(status="failed", finished_at=at, error=error)
        else:
            last = doc["steps"][-1] if doc["steps"] else None
            if not last or last is writer or last["status"] not in OPEN:
                self._open(doc, None if voting else stop.model)
            self._close(doc, "failed", at, error)
            if voting:  # the vote failed, not the writer
                crossing = self._abandon(doc)
                writer.update(status="cancelled", finished_at=at)
        doc["status"], doc["error"] = "failed", error
        doc["_journal"] = None
        self._save(doc, "failed", crossing=crossing, code=stop.code)

    # Saving

    CLEAR = {"instruction": None, "ballot": None, "reply": None}
    ALL = CLEAR | {"cycle": None}

    def _save(self, doc: dict, kind: str | None = None, texts=None, crossing=None, **data):
        """One transaction: the document, its log entries and its private texts."""
        at = now()
        if doc["status"] in TERMINAL:
            texts = self.ALL
        with self.store.db:
            self.store._begin()
            self.tasks.write(doc, at)
            self.tasks.keep(doc["task_id"], **(texts or {}))
            if crossing:
                self.tasks.note(doc["task_id"], at, "crossing", **crossing)
            if kind:
                self.tasks.note(doc["task_id"], at, kind, step=doc["step"], round=doc["round"],
                                head=doc["head"], **data)  # fmt: skip

    def _open(self, doc: dict, model: str | None, status: str = "running"):
        """Append the record of an attempt at the current step."""
        at, writer = now(), self._writer(doc)
        if not (writer and doc["steps"][-1] is writer):  # a writer waits while others vote
            self._close(doc, "interrupted", at)
        doc["steps"].append({
            "step": doc["step"], "round": doc["round"], "model": model, "status": status,
            "started_at": at, "finished_at": None, "head": doc["head"], "error": None,
            "crossing": None, "vote": None,
            "proposal": doc["_work"]["writer"] if doc["step"] == "vote" else None,
        })  # fmt: skip

    @staticmethod
    def _writer(doc: dict) -> dict | None:
        """The record of the writer whose edit is or was voted on in this attempt."""
        index = (doc.get("_work") or {}).get("writer")
        return None if index is None else doc["steps"][index]

    def _abandon(self, doc: dict) -> dict | None:
        """Cancel a vote that is still open. Returns its log entry."""
        writer = self._writer(doc)
        if not writer or writer["crossing"]["status"] != "pending":
            return None
        return self._settle(doc, "cancelled")

    def _settle(self, doc: dict, status: str) -> dict:
        """End a vote. Returns its log entry."""
        work, writer = doc["_work"], self._writer(doc)
        writer["crossing"]["status"] = status
        cast = {
            s["model"]: {"vote": s["vote"], "error": s["error"]}
            for s in doc["steps"]
            if s.get("proposal") == work["writer"] and s["status"] in ("completed", "failed")
        }
        return {
            **writer["crossing"], "round": doc["round"], "layer": work["layer"],
            "writer": writer["model"],
            "votes": [{"model": m, "called": m in cast} | cast.get(m, {}) for m in work["voters"]],
        }  # fmt: skip

    @staticmethod
    def _close(doc: dict, status: str, at: str, error: dict | None = None):
        if doc["steps"] and doc["steps"][-1]["status"] in OPEN:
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
        if doc["type"] == "return":
            if main != doc["_expected"]:
                raise Changed("main")
            head = await self._thread(
                self.git.restore, project, main, doc["_target"], f"{doc['text']}\n\nTask: {doc['task_id']}"
            )
            diff = await self._thread(self.git.diff, project, main, head)
            doc.update(base=main, head=head, diff=None, _main=main)
            if len(diff.encode()) <= agents.MAX_DIFF:
                doc["diff"] = diff
            doc["_journal"] = {"op": "branch", "old": None, "new": head}
            self._save(doc)
            return
        preview = await self.datasets.preview(doc["project_id"])
        doc.update(base=base, head=base, diff="", _main=main, _data=preview)
        doc["_journal"] = {"op": "branch", "old": None, "new": base}
        self._save(doc)

    async def _finish_journal(self, doc: dict):
        journal, task_id = doc["_journal"], doc["task_id"]
        _, project = self._project(doc)
        if journal["op"] == "merge":
            async with self.git.locks[doc["project_id"]]:
                await self._thread(
                    self.git.merge, project, task_id, doc["_main"], doc["head"], self.started
                )
            await self._thread(self.git.drop_branch, project, task_id, {doc["head"]})
            if doc["type"] == "return" and not doc["automatic"]:  # what was open belongs to the past
                memory = self.store.cycles.memory(doc["project_id"])
                with self.store.db:
                    self.store._begin()
                    self.store.cycles.save_memory(
                        doc["project_id"], memory | {"pending": [], "reviews": []}
                    )
            self._close(doc, "completed", now())
            doc.update(status="merged", tag=f"merge/{task_id}", _journal=None)
            self._save(doc, "merged")
            log.info("task=%s merged", task_id)
            return
        await self._thread(
            self.git.move_branch, project, task_id, journal["old"], journal["new"], doc["_main"]
        )
        doc["_journal"] = None
        if journal["op"] == "advance":
            doc["head"], doc["diff"] = journal["new"], journal["diff"]
            record = self._writer(doc) or doc["steps"][-1]
            record.update(status="completed", finished_at=now(), error=None, head=doc["head"])
            if record["model"] == "gemini":
                doc["_gemini_wrote"] = True
                doc["_by_gemini"] = [*doc.get("_by_gemini", []), [journal["old"], journal["new"]]]
            if doc["step"] == "minor":
                doc["tests"], doc["audit"]["head"] = journal["tests"], doc["head"]
                doc["_fixed"] = doc.pop("_minor")["finding"]
                self._to_review(doc)
                return
            if doc["step"] == "compute" and record.get("crossing"):
                doc["_crossed"] = doc["round"]
            doc["step"], doc["_work"] = AFTER[doc["step"]], None
            self._save(doc, "committed", texts=self.CLEAR, model=record["model"])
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

    async def _instruction(self, doc: dict) -> str:
        row, project = self._project(doc)
        files = await self._thread(self.git.files, project, doc["head"])
        env = agents.environment(self.box.packages(self.config.test_venv), self.config.python)
        if not gpu.missing(self.config):
            env += "\n\n" + agents.card(
                self.box.packages(self.config.gpu_venv, agents.GPU_PACKAGES), self.bases()
            )
        source = agents.snapshot(files)
        notes = self.tasks.payload(doc["task_id"], "cycle")
        return agents.instruction(doc["step"], doc, row, source, env, doc.get("_data"), notes)

    async def _before_launch(self, doc: dict):
        """Close an attempt cut off earlier, so that trouble found now is not put on it."""
        last = doc["steps"][-1]
        if last["status"] in OPEN and last is not self._writer(doc):
            self._close(doc, "interrupted", now())
            self._save(doc)
        _, project = self._project(doc)
        await self._thread(
            self.git.untouched, project, doc["task_id"], doc["_main"], doc["head"]
        )

    @staticmethod
    def _no_calls(doc: dict, model: str) -> Stop:
        return Stop("call_limit", model,
                    f"This task has used its {doc['call_limit']} model calls.")  # fmt: skip

    async def _ask(
        self, doc: dict, model: str, text: str | None = None, system: str = "", keep=False
    ) -> tuple[dict, str | None]:
        """Returns the current document and the reply, or None if the task is paused.

        With keep, the reply is also saved, to be dealt with after a restart.
        """
        step = doc["step"]
        text = text or await self._instruction(doc)
        if doc["calls"] >= doc["call_limit"]:
            raise self._no_calls(doc, model)
        self._open(doc, model)
        charged = doc.setdefault("_charged", {})
        doc["calls"] += 1
        charged[model] = charged.get(model, 0) + 1
        self._save(doc)
        began = time.monotonic()
        outcome = await self.runner.agent(model, step, text, system)
        seconds = round(time.monotonic() - began, 1)
        code = outcome.code
        if outcome.refused and code in ("", "model_error"):
            code = "refused"  # a refusal often comes with no text, which parses as an error
        doc = self.tasks.load(doc["task_id"])
        log.info("task=%s step=%s model=%s result=%s seconds=%.1f",
                 doc["task_id"], step, model, code or "answered", seconds)  # fmt: skip
        paused = code in ("limit_reached", "sign_in_required")
        self.tasks.log(doc["task_id"], now(), "call", step=step, round=doc["round"], model=model,
                       result=code or "answered", seconds=seconds, head=doc["head"],
                       charged=outcome.worked or not paused, reply=outcome.text)  # fmt: skip
        if paused:
            if not outcome.worked:
                doc["calls"] -= 1  # turned away before any work
                doc["_charged"][model] -= 1
            if doc["calls"] >= doc["call_limit"]:
                raise self._no_calls(doc, model)
            self._pause(doc, model, code, outcome.reset_at)
            return doc, None
        if code == "sandbox_error":
            raise Stop(code)
        if code:
            raise ModelFailed(code, model, agents.refusal(outcome.text or "", model)
                              if code == "refused" else None)  # fmt: skip
        doc["_waits"] = False
        if keep:
            self.tasks.save(doc, now(), visible=False, reply=outcome.text)
        return doc, outcome.text

    def _pause(self, doc: dict, model: str, code: str, reset_at: str | None):
        error = failure(code, model, reset_at=reset_at)
        if doc["automatic"]:
            self.auto.hold(code, model, None, reset_at)
            self._park(doc, error)
            return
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
        """One move in a writing step: skip it, ask its next writer, or deal with a reply."""
        layer, task_id = doc["step"], doc["task_id"]
        work = doc.get("_work")
        if not work:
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
            await self._before_launch(doc)
            frozen = {"system": agents.SYSTEM[layer], "text": await self._instruction(doc)}
            work = doc["_work"] = {"layer": layer, "model": WRITERS[layer][0], "crossed": False}
            self.tasks.save(doc, now(), visible=False, instruction=json.dumps(frozen))

        model = work["model"]
        _, project = self._project(doc)
        reply = self.tasks.payload(task_id, "reply")
        if reply is None:
            frozen = json.loads(self.tasks.payload(task_id, "instruction"))
            await self._before_launch(doc)
            try:
                doc, reply = await self._ask(doc, model, **frozen, keep=True)
            except ModelFailed as stop:
                self._hand_over(self.tasks.load(task_id), stop)
                return
            if reply is None:
                return
            work = doc["_work"]

        head = doc["head"]
        files = await self._thread(self.git.files, project, head)
        try:
            edits, outside, reason = agents.read_edits(
                reply, layer, files, model,
                may_be_empty=layer == "visual" and doc.get("_crossed") == doc["round"],
            )  # fmt: skip
            after = {p: f for p, f in files.items() if edits.get(p, "") is not None}
            after |= {p: ("", t.encode()) for p, t in edits.items() if t is not None}
            agents.snapshot(after)
        except Stop as stop:
            self._hand_over(doc, Stop(stop.code, model, stop.message))
            return
        if not edits:  # an earlier crossing already did this work
            self._close(doc, "completed", now())
            doc["step"], doc["_work"] = AFTER[layer], None
            self._save(doc, "nothing_to_do", texts=self.CLEAR)
            return
        title = f"{NAMES[model]}: {layer} layer" + (f", fix {doc['round']}" if doc["round"] else "")
        commit = await self._thread(
            self.git.commit, project, head, edits, f"{title}\n\nTask: {task_id}"
        )
        diff = await self._thread(self.git.diff, project, doc["base"], commit)
        if len(diff.encode()) > agents.MAX_DIFF:
            self._hand_over(doc, Stop("context_limit", model))
            return
        if outside and work.get("writer") is None:
            try:
                ballot = agents.ballot(doc, model, agents.snapshot(files), edits, outside, reason)
            except Stop as stop:
                self._hand_over(doc, Stop(stop.code, model, stop.message))
                return
            if work["crossed"]:
                self._hand_over(doc, Stop("layer_violation", model, "Permission to change files "
                                "outside this layer was already asked for once."))  # fmt: skip
                return
            self._call_vote(doc, outside, reason, ballot)
            return
        doc["_journal"] = {"op": "advance", "old": head, "new": commit, "diff": diff}
        self.tasks.save(doc, now(), visible=False)

    def _hand_over(self, doc: dict, stop: Stop, crossing: dict | None = None):
        """A writer's edit failed as a whole. Give the same request to the next model."""
        work, at = doc["_work"], now()
        record = self._writer(doc) or doc["steps"][-1]
        error = failure(stop.code, stop.model, stop.message)
        record.update(status="failed", finished_at=at, error=error, head=doc["head"])
        doc["step"], doc["_waits"] = work["layer"], False
        order = WRITERS[work["layer"]]
        following = order[order.index(work["model"]) + 1 :]
        if following:
            doc["_work"] = {k: work[k] for k in ("layer", "crossed")} | {"model": following[0]}
            doc["call_limit"] += 1
            self._save(doc, "handoff", texts={"reply": None, "ballot": None}, crossing=crossing,
                       code=stop.code, writer=work["model"], to=following[0])  # fmt: skip
        else:
            doc["_work"] = None
            doc["status"], doc["error"] = "failed", failure("all_writers_failed", None)
            self._save(doc, "failed", crossing=crossing, code=stop.code, writer=work["model"])
        log.info("task=%s %s by %s failed: %s", doc["task_id"], doc["step"], work["model"], stop.code)

    def _call_vote(self, doc: dict, outside: list[str], reason: str, ballot: str):
        work = doc["_work"]
        work |= {"crossed": True, "writer": len(doc["steps"]) - 1, "voter": 0,
                 "voters": [m for m in agents.VOTERS if m != work["model"]]}  # fmt: skip
        self._writer(doc).update(status="waiting", crossing={
            "reason": reason, "paths": outside, "head": doc["head"], "status": "pending"})  # fmt: skip
        doc["step"] = "vote"
        doc["call_limit"] += 1
        frozen = {"system": agents.SYSTEM["vote"], "text": ballot}
        self._save(doc, "vote", texts={"ballot": json.dumps(frozen)}, paths=outside)

    async def _do_vote(self, doc: dict):
        work, task_id = doc["_work"], doc["task_id"]
        model = work["voters"][work["voter"]]
        await self._before_launch(doc)
        frozen = json.loads(self.tasks.payload(task_id, "ballot"))
        try:
            doc, reply = await self._ask(doc, model, **frozen)
            if reply is None:
                return
            vote = agents.read_vote(reply, model)
        except Stop as stop:
            if stop.code in ("call_limit", "sandbox_error"):
                raise
            doc, vote = self.tasks.load(task_id), None
            self._close(doc, "failed", now(), failure(stop.code, model, stop.message))
        else:
            self._close(doc, "completed", now())
            doc["steps"][-1]["vote"] = vote
        work = doc["_work"]
        if not vote or vote["vote"] == "no":
            denied = Stop("crossing_denied", work["model"])
            self._hand_over(doc, denied, self._settle(doc, "denied"))
        elif work["voter"] == 0:
            work["voter"] = 1
            doc["call_limit"] += 1
            self._save(doc)
        else:  # the saved reply is now applied, and nothing else
            doc["step"] = work["layer"]
            self._save(doc, crossing=self._settle(doc, "approved"))

    async def _do_tests(self, doc: dict):
        self._open(doc, None)
        self._save(doc)
        doc["tests"] = await self._examine(doc, doc["head"])
        self._close(doc, "completed", now())
        doc["step"] = "audit"
        self._save(doc, "tests", result=doc["tests"])

    async def _examine(self, doc: dict, commit: str) -> dict:
        """The project's tests, and for Automate also whether training can start."""
        _, project = self._project(doc)
        with tempfile.TemporaryDirectory(
            dir=self.config.data, prefix="scratch-", ignore_cleanup_errors=True
        ) as folder:
            source = Path(folder, "project")
            await self._thread(self.git.export, project, commit, source)
            result = await self.box.run(source)
            if doc["automatic"] and result["status"] == "passed":
                files = await self._thread(self.git.files, project, doc["base"])
                before = json.loads(files["training.json"][1])
                result = await self.check(doc["project_id"], source, before) or result
        return {"head": commit, **result}

    async def _do_audit(self, doc: dict):
        model = "claude" if doc.get("_gemini_wrote") else "gemini"  # nobody audits their own work
        doc, reply = await self._ask(doc, model)
        if reply is None:
            return
        failed, edit = doc["tests"]["status"] != "passed", None
        if doc["automatic"] and model == "gemini":
            audit, edit = agents.read_audit_edit(reply, failed)
        else:
            audit = agents.read_audit(reply, failed, model)
        doc["audit"] = {**audit, "head": doc["head"]}
        self._close(doc, "completed", now())
        if edit and doc["diff"]:
            doc["_minor"], doc["step"] = edit, "minor"
            self._save(doc)
            return
        self._to_review(doc)

    def _to_review(self, doc: dict):
        doc["step"], doc["status"] = "review", "awaiting_review"
        self._open(doc, None, "waiting")
        self._save(doc)

    async def _do_minor(self, doc: dict):
        """Try the one small fix Gemini offered with a passing audit. If it fails, leave it out."""
        if not doc["automatic"]:  # Off came first, and only Automate makes such fixes
            doc["_minor"] = None
            return self._to_review(doc)
        _, project = self._project(doc)
        head = doc["head"]
        self._open(doc, "gemini")
        self._save(doc)
        reason = None
        try:
            files = await self._thread(self.git.files, project, head)
            edits = agents.read_minor(doc["_minor"], doc["audit"]["findings"], files)
            agents.snapshot(files | {p: ("", t.encode()) for p, t in edits.items()})
            commit = await self._thread(
                self.git.commit, project, head, edits, f"Gemini: minor fix\n\nTask: {doc['task_id']}"
            )
            diff = await self._thread(self.git.diff, project, doc["base"], commit)
            if not diff or len(diff.encode()) > agents.MAX_DIFF:
                raise Stop("invalid_output", "gemini")
            tests = await self._examine(doc, commit)
            if tests["status"] != "passed":
                reason = failure("invalid_output", "gemini", "This small fix did not pass the tests.")
        except Stop as stop:
            reason = failure(stop.code, "gemini", stop.message)
        if reason:
            self._close(doc, "failed", now(), reason)
            doc["_minor"] = None
            self.tasks.log(doc["task_id"], now(), "minor", dropped=reason["message"])
            self._to_review(doc)
            return
        doc["_journal"] = {"op": "advance", "old": head, "new": commit, "diff": diff, "tests": tests}
        self.tasks.save(doc, now(), visible=False)

    async def _do_merge(self, doc: dict):
        _, project = self._project(doc)
        self._open(doc, None)
        self._save(doc)
        await self._thread(
            self.git.before_merge, project, doc["task_id"], doc["_main"], doc["base"], doc["head"]
        )
        doc["_journal"] = {"op": "merge"}
        self.tasks.save(doc, now(), visible=False)


__all__ = ["ACTIONS", "Workflow"]
