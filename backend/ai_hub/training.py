"""The training worker: runs one training or scoring job at a time, beside the Barrack.

A run pins the merged commit, its settings and a frozen copy of the data. Each turn of the worker
does one phase and saves its result, so a restart repeats at most the phase that was cut off. An
accepted stop wins: every save after a wait first checks that the job was not stopped.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import agents, gpu, models
from .config import Config
from .datasets import PARTS, DataError, Datasets, comparison
from .gitwork import Changed, Git, RepoError, TooLarge, Unsafe
from .repos import folder, rename_new
from .runs import STOPPABLE, TERMINAL, actions, job
from .store import Rejected, Store, now
from .testbox import SandboxError
from .trainbox import MAX_WEIGHTS, Card, CheckBox, Result, TrainBox

log = logging.getLogger("ai_hub")

FILES = ("train.py", "training.json")
MAX_CONFIG = 16 << 10
MAX_DEPTH = 8
MAX_SOURCE = 16 << 20
BUSY = 30.0  # seconds between looks at a card that something else uses

MESSAGES = {
    "repo_changed": "The project's repo was changed outside the hub.",
    "repo_error": "A Git operation on the project's repo failed.",
    "unsafe_path": "The project holds a link, an unsupported file type or a path the hub cannot use.",
    "sandbox_error": "The training sandbox could not run.",
    "timeout": "This took longer than the time limit.",
    "resource_limit": "This passed the memory, thread or scratch space limit.",
    "disk_full": "There is not enough free disk space.",
    "invalid_metrics": "Training did not report its loss in a valid way.",
    "invalid_weights": "The final weights are missing, too large or were changed.",
    "invalid_score": "Scoring did not return one finite number.",
    "training_failed": "The project's training code failed. See its output.",
    "scoring_failed": "The project's scoring code failed.",
    "internal_error": "The hub had a problem with this run.",
    **gpu.MESSAGES, **models.MESSAGES,
}


# What the project itself did wrong. Everything else is trouble with the hub or the data.
PROJECT_FAULTS = {
    "timeout", "resource_limit", "invalid_metrics", "invalid_weights", "invalid_score",
    "training_failed", "scoring_failed",
}  # fmt: skip


class Failed(Exception):
    def __init__(self, code: str, message: str | None = None):
        super().__init__(code)
        self.code, self.message = code, message or MESSAGES[code]


class Busy(Exception):
    """Something else uses the graphics card. The job stays in the queue."""


class Stopped(Exception):
    """The job was stopped while a phase was under way."""


def read_config(content: bytes) -> dict:
    """The project's training.json, or ValueError."""
    if len(content) > MAX_CONFIG:
        raise ValueError

    def refuse(_):
        raise ValueError

    try:
        config = json.loads(
            content.decode(), object_pairs_hook=agents.unique, parse_constant=refuse
        )
    except RecursionError:
        raise ValueError from None
    if not isinstance(config, dict) or set(config) not in (
        {"data", "settings"}, {"data", "settings", "device", "base_model"},
    ):  # fmt: skip
        raise ValueError
    device, base = placed(config)
    named = isinstance(base, str) and device == "cuda" and models.NAME.fullmatch(base)
    if device not in ("cpu", "cuda") or not (base is None or named):
        raise ValueError
    settings = config["settings"]
    if config["data"] not in ("dated_csv", "synthetic") or not isinstance(settings, dict):
        raise ValueError
    if type(settings.get("seed")) is not int or not 0 <= settings["seed"] < 2**32:
        raise ValueError
    _check(settings, 1)
    return config


def placed(config: dict) -> tuple[str, str | None]:
    """The device a project trains on, and its base model."""
    return config.get("device", "cpu"), config.get("base_model")


def _check(value, depth: int):
    if isinstance(value, str):
        value.encode()  # refuses unpaired surrogates
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError
    elif isinstance(value, (dict, list)):
        if depth > MAX_DEPTH:
            raise ValueError
        for key in value if isinstance(value, dict) else ():
            key.encode()
        for item in value.values() if isinstance(value, dict) else value:
            _check(item, depth + 1)


def hash_file(path: Path) -> dict:
    hashed, size = hashlib.sha256(), 0
    file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with open(file, "rb") as content:
        while chunk := content.read(1 << 20):
            hashed.update(chunk)
            size += len(chunk)
    return {"bytes": size, "sha256": hashed.hexdigest()}


class Training:
    def __init__(self, config: Config, store: Store, git: Git, datasets: Datasets):
        self.config = config
        self.store = store
        self.runs = store.runs
        self.git = git
        self.datasets = datasets
        self.models = models.Models(config.data, store)
        self.box = TrainBox(config)
        self.check_box = CheckBox(config)
        self.lock = asyncio.Lock()  # one sandbox of this size at a time, jobs and checks together
        self.weights = config.data / "weights"
        self.weights.mkdir(mode=0o700, exist_ok=True)
        self.enabled = True  # off in tests that look at other things
        self.event = asyncio.Event()
        self.current: tuple[str, str] | None = None
        self.job: asyncio.Task | None = None
        self.worker: asyncio.Task | None = None
        self.points: list[tuple[int, float]] = []

    # Requests

    def _project(self, project_id: str) -> tuple[str, str]:
        return project_id, self.store.project_row(project_id)["name"]

    async def _source(self, project_id: str) -> tuple[str, dict]:
        """The merged commit and its training settings. Called with the project's lock held."""
        project = self._project(project_id)
        try:
            head, found = await asyncio.to_thread(self.git.merged, project, FILES)
            if found != set(FILES):
                raise Rejected("training_missing")
            files = await asyncio.to_thread(self.git.files, project, head, MAX_SOURCE)
            agents.snapshot(files)
        except Changed:
            raise Rejected("repo_changed") from None
        except Unsafe:
            raise Rejected("unsafe_path") from None
        except (TooLarge, agents.Stop):
            raise Rejected("context_limit") from None
        except RepoError:
            raise Rejected("repo_error") from None
        try:
            return head, read_config(files["training.json"][1])
        except ValueError:
            raise Rejected("invalid_training_config") from None

    async def listing(self, project_id: str, before: str | None) -> dict:
        self.store.require_active(project_id)
        if before is not None:
            before = self.runs.load(before)
            if not before or before["project_id"] != project_id:
                raise Rejected("run_not_found")
        reason = device = base = None
        async with self.git.locks[project_id]:
            try:
                device, base = placed((await self._source(project_id))[1])
            except Rejected as refused:
                reason = refused.code
        self.store.require_active(project_id)
        docs, following = self.runs.page(project_id, before)
        active = self.runs.active(project_id)
        return {
            "ready": not reason, "reason": reason, "device": device, "base_model": base,
            "active": self.runs.summary(active) if active else None,
            "runs": [self.runs.summary(doc) for doc in docs], "next": following,
        }  # fmt: skip

    async def train(
        self, project_id: str, run_id: str, cycle_id: str | None = None, wanted: str | None = None
    ) -> tuple[dict, bool]:
        """Automate gives its cycle and the only commit it wants trained."""
        receipt = {"run_id": run_id, "version": 1}
        async with self.git.locks[project_id]:
            if self._known(project_id, run_id, cycle_id):
                return receipt, False
            head, config = await self._source(project_id)
            if wanted and head != wanted:
                raise Rejected("repo_changed")
            tree = await self._tree(project_id, head)
            if self._known(project_id, run_id, cycle_id):  # the project may have changed meanwhile
                return receipt, False
            look = self._equipment(config)
            score = self.score_of(project_id)
            self.runs.add(run_id, project_id, now(), head, config, score, tree, cycle_id, look)
        self.wake()
        return receipt, True

    def _equipment(self, config: dict) -> dict | None:
        """Cheap checks before a request is accepted. Returns the base model's folder as it is now."""
        device, base = placed(config)
        if device == "cuda" and gpu.missing(self.config):
            raise Rejected("gpu_unavailable")
        try:
            return self.models.look(base)[0] if base else None
        except DataError as problem:
            raise Rejected(problem.code) from None

    def _card(self, config: dict) -> Card | None:
        device, base = placed(config)
        return Card(self.models.path(base) if base else None) if device == "cuda" else None

    async def _base(self, config: dict, start: str | None, look: dict | None = None) -> dict:
        """The {model_id, released} of the base model a run or a score depends on.

        start is the first day to validate on. A base released later may have seen it.
        """
        name = placed(config)[1]
        if not name:
            return {"model_id": None, "released": None}
        if look and self.models.look(name)[0] != look:
            raise DataError("model_changed", MESSAGES["model_changed"])
        pinned = await self.models.pin(name)
        if start and not pinned["released"] < start:
            raise DataError("invalid_model", "The base model was released too late for this data.")
        return {"model_id": pinned["id"], "released": pinned["released"]}

    def _same_base(self, doc: dict):
        if doc["model_id"]:
            self.models.verify({"name": doc["base_model"], "id": doc["model_id"]})

    @staticmethod
    def _compared(inputs: str, config: dict, model_id: str | None) -> str:
        """What a score depends on, besides the code. Without a card it reads as in Stage 6."""
        return inputs if placed(config)[0] == "cpu" else f"{inputs} cuda {model_id}"

    def score_of(self, project_id: str) -> dict:
        row = self.store.project_row(project_id)
        return {k: row[k] for k in ("metric", "direction", "margin")}

    async def _tree(self, project_id: str, head: str) -> str:
        try:
            return await asyncio.to_thread(self.git.tree_id, self._project(project_id), head)
        except Changed:
            raise Rejected("repo_changed") from None
        except RepoError:
            raise Rejected("repo_error") from None

    def _known(self, project_id: str, run_id: str, cycle_id: str | None = None) -> bool:
        if known := self.runs.load(run_id):
            if known["project_id"] != project_id:
                raise Rejected("run_id_conflict")
            return True
        self.store.require_active(project_id)
        self.not_reserved(project_id, cycle_id)
        if self.runs.active(project_id):
            raise Rejected("run_busy")
        return False

    def not_reserved(self, project_id: str, cycle_id: str | None = None):
        if self.store.tasks.returning(project_id):
            raise Rejected("project_busy")
        if not cycle_id and self.store.cycles.owner() == project_id:
            raise Rejected("automation_busy")

    # What Automate asks for

    async def today(self, project_id: str) -> dict:
        """The commit that would be trained now and what its score would depend on."""
        async with self.git.locks[project_id]:
            head, config = await self._source(project_id)
            tree = await self._tree(project_id, head)
        return {"head": head, "tree": tree, "score": self.score_of(project_id),
                "comparison": await self._comparable(project_id, config)}  # fmt: skip

    async def _comparable(self, project_id: str, config: dict) -> str:
        if placed(config)[0] == "cuda" and gpu.missing(self.config):
            raise gpu.trouble("gpu_unavailable")
        inputs, start = f"seed {config['settings']['seed']}", None
        if config["data"] == "dated_csv":
            inputs, start = await self.datasets.comparison(project_id)
        return self._compared(inputs, config, (await self._base(config, start))["model_id"])

    async def identity(self, run: dict) -> tuple[str | None, str | None]:
        """The tree and the comparison hash of a run. Works them out for runs of Stage 5."""
        tree, compared = run.get("_tree"), run.get("_comparison")
        if tree and compared:
            return tree, compared
        try:
            tree = tree or await self._tree(run["project_id"], run["head"])
            if run["split"]:
                frozen = await self._thread(self.datasets.verify, run["data_id"], run["split"])
                compared = await self._thread(comparison, frozen, run["split"])
            else:
                compared = f"seed {run['config']['settings']['seed']}"
        except (Rejected, DataError):
            return None, None
        doc = self.runs.load(run["run_id"])
        doc.update(_tree=tree, _comparison=compared)
        self.runs.save(doc, now(), visible=False)
        return tree, compared

    async def check(self, project_id: str, source: Path, before: dict) -> dict | None:
        """Whether this version could be trained. None, or the failure as a tests result."""

        def failed(code: str, text: str, output: str = "") -> dict:
            return {"status": "failed", "exit_code": None, "reason": code, "truncated": False,
                    "output": f"Training check: {text}\n\n{output}".strip()}  # fmt: skip

        size = sum(p.stat().st_size for p in source.rglob("*") if p.is_file())
        if size > MAX_SOURCE:
            return failed("resource_limit", "The project's files are over 16 MiB together.")
        if not all((source / name).is_file() for name in FILES):
            return failed("test_failed", "train.py or training.json is missing.")
        try:
            config = read_config((source / "training.json").read_bytes())
        except ValueError:
            return failed("test_failed", "training.json does not follow the training contract.")
        kept = [(c["data"], c["settings"]["seed"], placed(c)) for c in (config, before)]
        if kept[0] != kept[1]:
            return failed("test_failed", "This change may not touch data, seed, device or base_model "
                          "in training.json.")  # fmt: skip
        while (result := await self._check_once(project_id, source, config)).code == "gpu_busy":
            again = time.monotonic() + BUSY
            while not self.store.cycles.setting()["stopping"] and time.monotonic() < again:
                await asyncio.sleep(min(1, BUSY))
            if self.store.cycles.setting()["stopping"]:
                raise gpu.trouble("gpu_busy")
        if not result.code:
            return None
        if result.code == "disk_full":  # not this change's fault
            raise DataError("disk_full")
        if result.code == "sandbox_error":
            raise SandboxError(result.output or "The training check could not run.")
        text = MESSAGES[result.code]
        if result.code == "timeout":
            text = "Training did not report a first loss within 5 minutes."
        code = result.code if result.code in ("timeout", "resource_limit") else "test_failed"
        return failed(code, text, result.output or "") | {"truncated": result.truncated}

    async def _check_once(self, project_id: str, source: Path, config: dict) -> Result:
        result, start = Result(), None
        with tempfile.TemporaryDirectory(
            dir=self.config.data, prefix="scratch-", ignore_cleanup_errors=True
        ) as folder:
            data = {}
            if config["data"] == "dated_csv":
                part, start = await self.datasets.training_part(project_id, Path(folder))
                data = {PARTS[0]: part}
            base = await self._base(config, start) | {"base_model": placed(config)[1]}
            async with self.lock:
                self._same_base(base)
                staging = Path(folder, "weights")
                try:
                    await self.check_box.check(
                        source, data, config["settings"], staging, result, self._card(config)
                    )
                except DataError as problem:
                    if problem.code != "gpu_busy":
                        raise
                    result.code = problem.code
                self._same_base(base)
        return result

    def _find(self, run_id: str) -> dict:
        doc = self.runs.load(run_id)
        if not doc or not self.store.is_active(doc["project_id"]):
            raise Rejected("run_not_found")
        return doc

    def read(self, run_id: str) -> dict:
        return self.runs.public(self._find(run_id))

    def _replay(self, action_id: str, run_id: str, request: str) -> dict | None:
        known = self.runs.action(action_id)
        if not known:
            return None
        if (known["run_id"], known["request"]) != (run_id, request):
            raise Rejected("action_id_conflict")
        return {"run_id": run_id, "version": known["receipt"]}

    def final(self, run_id: str, action_id: str, version: int) -> tuple[dict, bool]:
        request = f"final {version}"
        if receipt := self._replay(action_id, run_id, request):
            return receipt, False
        doc = self._find(run_id)
        if doc["version"] != version:
            raise Rejected("stale_run")
        self.not_reserved(doc["project_id"])
        if self.runs.active(doc["project_id"]):
            raise Rejected("run_busy")
        if "final" not in actions(doc):
            raise Rejected("action_not_allowed")
        self._equipment(doc["config"])
        at = now()
        doc["final"] = {
            "action_id": action_id, "status": "queued", "created_at": at, "started_at": None,
            "finished_at": None, "value": None, "error": None,
        }  # fmt: skip
        self.runs.save(doc, at, action=(action_id, request), accepted_final=True)
        self.wake()
        return {"run_id": run_id, "version": doc["version"]}, True

    def stop_run(self, run_id: str, action_id: str, target: str) -> tuple[dict, bool]:
        request = f"stop {target}"
        if receipt := self._replay(action_id, run_id, request):
            return receipt, False
        doc = self._find(run_id)
        part = job(doc, target)
        if not part or part["status"] not in STOPPABLE:
            raise Rejected("action_not_allowed")
        at = now()
        if part["status"] == "queued":
            part.update(status="stopped", finished_at=at)
        else:
            part["status"] = "stopping"
        self.runs.save(doc, at, action=(action_id, request))
        if self.job and self.current == (run_id, target):
            self.job.cancel()
        self.wake()
        return {"run_id": run_id, "version": doc["version"]}, True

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
                if found := self.runs.next_job():
                    await self._run(found)
                    continue
            except Busy:
                wait = BUSY
            except Exception as problem:
                log.error("training worker: %s", type(problem).__name__)
                wait = 5
            try:
                async with asyncio.timeout(wait):
                    await self.event.wait()
            except TimeoutError:
                pass

    async def recover(self):
        """End the jobs of an earlier hub and remove what they left."""
        for box in (self.box, self.check_box):
            await asyncio.to_thread(box.sweep)
        await asyncio.to_thread(self._tidy, self.runs.data_ids(), self.runs.publishing())

    def _tidy(self, data_ids: set[str], publishing: set[str]):
        for path in self.weights.glob(".staging-*"):
            if path.name.removeprefix(".staging-") not in publishing:
                path.unlink()
        for path in self.config.data.glob("training-*"):
            shutil.rmtree(path)
        self.datasets.tidy(data_ids)

    async def _run(self, found: tuple[str, str]):
        """Run one phase. A stop may cancel it, stopping the hub cancels both."""
        self.current = found
        self.job = asyncio.create_task(self._turn(*found))
        try:
            await asyncio.wait({self.job})
        except asyncio.CancelledError:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)
            raise
        finally:
            done, self.job, self.current = self.job, None, None
        if not done.cancelled() and done.exception():
            raise done.exception()

    async def _turn(self, run_id: str, target: str):
        doc = self.runs.load(run_id)
        status = job(doc, target)["status"]
        try:
            if status == "stopping":
                await self._end_stop(run_id, target)
            elif target == "final":
                await self._final(run_id, status)
            else:
                await getattr(self, f"_do_{status}")(run_id)
        except Stopped:
            pass  # the next turn finishes the stop
        except Exception as problem:
            failed = self._reason(problem)
            if failed.code == "gpu_busy" and status == "queued":
                raise Busy from None
            log.error("run=%s %s failed: %s (%s)", run_id, status, failed.code,
                      type(problem.__cause__ or problem).__name__)  # fmt: skip
            doc = self.runs.load(run_id)
            part = job(doc, target)
            if part["status"] == "stopping":
                raise  # the worker waits a moment before it tries again
            if part["status"] not in TERMINAL:
                error = {"code": failed.code, "message": failed.message}
                part.update(status="failed", finished_at=now(), error=error)
                self.runs.save(doc, now())

    @staticmethod
    def _reason(problem: Exception) -> Failed:
        if isinstance(problem, Failed):
            return problem
        if isinstance(problem, DataError):
            return Failed(problem.code, problem.message)
        for kind, code in (
            (Changed, "repo_changed"), (Unsafe, "unsafe_path"), (TooLarge, "resource_limit"),
            (RepoError, "repo_error"), (SandboxError, "sandbox_error"),
        ):  # fmt: skip
            if isinstance(problem, kind):
                return Failed(code)
        full = isinstance(problem, OSError) and problem.errno in (28, 122)  # ENOSPC, EDQUOT
        return Failed("disk_full" if full else "internal_error")

    def _fresh(self, run_id: str, target: str = "training") -> dict:
        """The current document, to change and save before the next wait."""
        doc = self.runs.load(run_id)
        if job(doc, target)["status"] in TERMINAL | {"stopping"}:
            raise Stopped
        return doc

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

    @contextmanager
    def _scratch(self):
        with tempfile.TemporaryDirectory(
            dir=self.config.data, prefix="training-", ignore_cleanup_errors=True
        ) as path:
            yield Path(path)

    # Phases

    async def _do_queued(self, run_id: str):
        await self._free(self.runs.load(run_id))
        doc = self._fresh(run_id)
        doc.update(status="preparing", started_at=now())
        self.runs.save(doc, now())

    async def _free(self, doc: dict):
        """A job for the card leaves the queue only when it could start."""
        if doc["device"] == "cuda":
            await gpu.ready(self.config)

    async def _do_preparing(self, run_id: str):
        doc = self._fresh(run_id)
        split = data_id = None
        compared = f"seed {doc['config']['settings']['seed']}"
        with self._scratch() as scratch:
            await self._export(doc, scratch)
            if doc["config"]["data"] == "dated_csv":
                split, data_id = await self.datasets.capture(doc["project_id"], scratch)
                compared = await self._thread(
                    comparison, self.datasets.snapshots / data_id, split
                )
        base = await self._base(doc["config"], split and split["validation_start"], doc.get("_look"))
        compared = self._compared(compared, doc["config"], base["model_id"])
        doc = self._fresh(run_id)
        doc.update(status="training", split=split, data_id=data_id, _comparison=compared, **base)
        self.runs.save(doc, now())

    async def _export(self, doc: dict, scratch: Path) -> Path:
        source = scratch / "project"
        await self._thread(
            self.git.export, self._project(doc["project_id"]), doc["head"], source, MAX_SOURCE
        )
        return source

    async def _data(self, doc: dict, parts: tuple[str, ...]) -> dict[str, Path]:
        if not doc["split"]:
            return {}
        frozen = await self._thread(self.datasets.verify, doc["data_id"], doc["split"])
        return {part: frozen / part for part in parts}

    async def _do_training(self, run_id: str):
        doc = self._fresh(run_id)
        if not doc.get("_publish"):
            try:
                await self._train_once(run_id, doc)
            except BaseException:
                self._drop_staging(run_id)
                raise
            doc = self._fresh(run_id)
        # From here on a restart comes back to this point and never trains again.
        if not await self._thread(self._publish, run_id, doc["_publish"]):
            await self._thread(self._drop_staging, run_id)
            raise Failed("invalid_weights")
        doc = self._fresh(run_id)
        doc.update(status="validating", weights=doc["_publish"], _publish=None)
        self.runs.save(doc, now())

    async def _train_once(self, run_id: str, doc: dict):
        """One attempt. Ends with verified weights in staging and that fact saved."""
        with self._scratch() as scratch:
            source = await self._export(doc, scratch)
            data = await self._data(doc, PARTS[:1])
            self.datasets.need_space(MAX_WEIGHTS)
            doc = self._fresh(run_id)
            doc.update(attempt=doc["attempt"] + 1, metrics_count=0, output=None, truncated=False,
                       _publish=None)  # fmt: skip
            self.runs.save(doc, now())
            result, self.points = Result(), []
            try:
                async with self.lock:
                    self._same_base(doc)
                    await self.box.train(
                        source, data, doc["config"]["settings"], self._staging(run_id), result,
                        lambda step, loss: self.points.append((step, loss)),
                        lambda: self._flush(run_id), self._card(doc["config"]),
                    )  # fmt: skip
            finally:
                self._flush(run_id, result)
        self._fresh(run_id)
        self._same_base(doc)  # first, because a changed base may be why the job failed
        if result.code:
            raise Failed(result.code)
        await self._thread(self._sync)  # the file's name must outlive a power cut too
        doc = self._fresh(run_id)
        doc["_publish"] = {"bytes": result.bytes, "sha256": result.sha256}
        self.runs.save(doc, now(), visible=False)

    def _flush(self, run_id: str, result: Result | None = None):
        """Save the points that arrived since the last time, and at the end the output."""
        points, self.points = self.points, []
        doc = self.runs.load(run_id)
        if result:
            doc.update(output=result.output, truncated=result.truncated,
                       peak_vram_mib=self._peak(doc, result))  # fmt: skip
        if points or result:
            doc["metrics_count"] += len(points)
            self.runs.save(doc, now(), points=points)

    @staticmethod
    def _peak(doc: dict, result: Result) -> int | None:
        found = [peak for peak in (doc["peak_vram_mib"], result.peak_vram_mib) if peak is not None]
        return max(found, default=None)

    def _staging(self, run_id: str) -> Path:
        return self.weights / f".staging-{run_id}"

    def _drop_staging(self, run_id: str):
        path = self._staging(run_id)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    def _sync(self):
        with folder(self.weights) as here:
            os.fsync(here)

    def _publish(self, run_id: str, wanted: dict) -> bool:
        """Put finished weights in place. Safe to repeat. False if they are missing or changed."""
        final, staging = self.weights / run_id, self._staging(run_id)
        try:
            if not os.path.lexists(final):
                if hash_file(staging) != wanted:
                    return False
                with folder(self.weights) as here:
                    rename_new(staging.name, here, final.name, here)
                    os.fsync(here)
            return hash_file(final) == wanted
        except OSError as problem:
            log.error("weights of run=%s: %s", run_id, problem.strerror)
            return False

    async def _do_validating(self, run_id: str):
        result = await self._score(self._fresh(run_id), PARTS[:2], "validation_start")
        doc = self._fresh(run_id)
        doc.update(status="completed", validation=result.score, finished_at=now(),
                   peak_vram_mib=self._peak(doc, result))  # fmt: skip
        self.runs.save(doc, now())
        log.info("run=%s completed", run_id)

    async def _final(self, run_id: str, status: str):
        doc = self._fresh(run_id, "final")
        if status == "queued":
            await self._free(doc)
            doc = self._fresh(run_id, "final")
            doc["final"].update(status="scoring_final", started_at=now())
            self.runs.save(doc, now())
            return
        value = (await self._score(doc, PARTS, "final_start")).score
        doc = self._fresh(run_id, "final")
        doc["final"].update(status="completed", value=value, finished_at=now())
        self.runs.save(doc, now())

    async def _score(self, doc: dict, parts: tuple[str, ...], start: str) -> Result:
        weights = self.weights / doc["run_id"]
        try:
            intact = await self._thread(hash_file, weights) == doc["weights"]
        except OSError:
            intact = False
        if not intact:
            raise Failed("invalid_weights")
        result = Result()
        with self._scratch() as scratch:
            source = await self._export(doc, scratch)
            data = await self._data(doc, parts)
            eval_start = doc["split"] and doc["split"][start]
            settings = doc["config"]["settings"]
            async with self.lock:
                self._same_base(doc)
                await self.box.score(source, data, settings, eval_start, weights, result,
                                     self._card(doc["config"]))  # fmt: skip
        self._same_base(doc)
        if result.code:
            raise Failed(result.code)
        return result

    async def _end_stop(self, run_id: str, target: str):
        doc = self.runs.load(run_id)
        if target == "training":
            wanted = doc.get("_publish")
            if wanted and await self._thread(self._publish, run_id, wanted):
                doc["weights"] = wanted  # finished before the stop
            doc["_publish"] = None
            await self._thread(self._drop_staging, run_id)
        part = job(doc, target)
        part.update(status="stopped", finished_at=now(), error=None)
        self.runs.save(doc, now())
