"""Runs train() or score() of a project in a sandbox of its own.

Built like the test sandbox, with three differences: results arrive while the job runs, the final
weights come out through a pipe, and a low CPU weight lets the hub and tests go first.
"""

import asyncio
import errno
import hashlib
import json
import os
import select
import subprocess
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import gpu
from .agents import unique
from .run_training import MAX_POINTS, MAX_STEP, number
from .testbox import MEMORY, SandboxError, TestBox, uninterrupted, user_bus

SCRIPT = Path(__file__).with_name("run_training.py")
PROBE = Path(__file__).with_name("gpu_probe.py")
SCRATCH = 512 << 20
MAX_WEIGHTS = 256 << 20
MAX_LINE = 256
MAX_LINES = 2 << 20
CPU_WEIGHT = 10  # of 100 by default
GPU_JOB = 8 << 30  # of memory, with a base model mapped into it


@dataclass
class Result:
    """Filled in while the job runs, so that a stopped job still leaves its output."""

    code: str | None = None
    output: str | None = None
    truncated: bool = False
    bytes: int = 0
    sha256: str = ""
    score: float | None = None
    peak_vram_mib: int | None = None


@dataclass
class Card:
    """A job for the graphics card, with the folder of its base model if it has one."""

    base: Path | None = None


class Protocol:
    """The job's result lines, checked as untrusted input. The first problem decides."""

    def __init__(self, training: bool, report):
        self.training = training
        self.report = report
        self.invalid = "invalid_metrics" if training else "invalid_score"
        self.code: str | None = None
        self.trouble = asyncio.Event()
        self.started = asyncio.Event()
        self.sizes: dict | None = None
        self.exporting = threading.Event()  # the thread that copies the weights waits for it
        self.done = False
        self.score: float | None = None
        self.buffer, self.total, self.count, self.last = b"", 0, 0, 0

    def fail(self, code: str):
        if not self.code:
            self.code = code
            self.trouble.set()
            self.exporting.set()  # nothing to wait for any more

    async def read(self, stream: asyncio.StreamReader):
        while chunk := await stream.read(65536):
            if self.code:
                continue  # only drain
            self.total += len(chunk)
            *lines, self.buffer = (self.buffer + chunk).split(b"\n")
            if self.total > MAX_LINES or len(self.buffer) > MAX_LINE:
                self.fail(self.invalid)
            for line in lines:
                if not self.code:
                    self._line(line)
        if self.buffer and not self.code:
            self.fail(self.invalid)

    def _line(self, line: bytes):
        try:
            if len(line) >= MAX_LINE:
                raise ValueError
            record = json.loads(line.decode(), object_pairs_hook=unique)
            if not isinstance(record, dict):
                raise ValueError
            self._record(record)
        except (ValueError, OverflowError, RecursionError):
            self.fail(self.invalid)

    def _record(self, record: dict):
        fields = set(record)
        if self.sizes is None:
            if fields != {"started"} or not isinstance(record["started"], dict):
                raise ValueError
            self.sizes = record["started"]
            self.started.set()
        elif self.done:
            raise ValueError  # nothing may follow the last record
        elif fields == {"invalid"}:
            known = {"weights": "invalid_weights", "limit": "resource_limit"}
            what = record["invalid"]
            self.fail(known.get(what, self.invalid) if isinstance(what, str) else self.invalid)
        elif not self.training:
            if fields != {"score"}:
                raise ValueError
            self.score, self.done = number(record["score"]), True
        elif self.exporting.is_set():
            if record != {"trained": True} or record["trained"] is not True:
                raise ValueError
            self.done = True
        elif fields == {"export"} and record["export"] is True:
            self.exporting.set()
        else:
            step = record["step"] if fields == {"step", "loss"} else None
            if type(step) is not int or not self.last < step <= MAX_STEP:
                raise ValueError
            if self.count >= MAX_POINTS:
                raise ValueError
            loss = number(record["loss"])
            self.last, self.count = step, self.count + 1
            self.report(step, loss)


class TrainBox(TestBox):
    kind = "train"
    first_loss = False  # stop at the first loss: a check that training can start

    def __init__(self, config):
        super().__init__(config)
        self.memory = 3 * MEMORY
        self.gpu_memory = GPU_JOB
        self.scratch = SCRATCH
        self.weights = MAX_WEIGHTS

    def sweep(self):
        """Stop jobs left over from a hub that died, and see that none is left."""
        super().sweep()
        left = subprocess.run(
            ["systemctl", "--user", "list-units", "--all", "--no-legend", "--plain",
             f"{self.prefix}*"],
            env=user_bus(), capture_output=True, text=True, timeout=20,
        )  # fmt: skip
        if left.returncode or left.stdout.strip():
            raise SandboxError("an old training job is still there")

    def _limits(self):
        return super()._limits() | {"cpu.weight": str(CPU_WEIGHT)}

    async def train(self, project, data, settings, staging: Path, result, report, tick, card=None):
        """Fills in the result. The weights are in staging if it has no code."""
        seconds = self.config.train_timeout
        await self._job(project, data, settings, None, None, staging, result, report, tick, seconds, card)

    async def score(self, project, data, settings, eval_start, weights: Path, result, card=None):
        seconds = self.config.score_timeout
        await self._job(
            project, data, settings, eval_start, weights, None, result, None, None, seconds, card
        )

    async def _job(self, *args):
        try:
            await self._launch(*args)
        except OSError as problem:
            raise SandboxError("the training job failed") from problem

    async def _launch(self, *args):
        *_, card = args
        unit = f"{self.prefix}{uuid.uuid4().hex}.scope"
        if not card:
            return await self._sandboxed(unit, None, *args)
        if gpu.missing(self.config):
            raise gpu.trouble("gpu_unavailable")
        watch = gpu.Watch(self.config, unit)
        try:
            await watch.start()
            await watch.free()
            await self._sandboxed(unit, watch, *args)
        finally:
            await uninterrupted(watch.close())
        result = args[6]
        if result.code in ("training_failed", "scoring_failed") and not await self._works():
            raise gpu.trouble("gpu_unavailable")

    def _for_card(self, base: Path | None) -> dict:
        """What the sandbox shows of the graphics card, and nothing more."""
        mounts = [part for path in gpu.DRIVER for part in ("--ro-bind", path, path)]
        if base:
            mounts += ["--ro-bind", str(base), "/model"]
        return {"mounts": mounts, "venv": self.config.gpu_venv, "devices": gpu.DEVICES,
                "environment": gpu.ENVIRONMENT}  # fmt: skip

    async def _works(self) -> bool:
        """Whether the card still calculates, tried without any project code."""
        unit = f"{self.prefix}{uuid.uuid4().hex}.scope"
        shown = self._for_card(None)
        command = self._command(
            unit, PROBE.parent, PROBE, [], ["--size", str(self.scratch), "--tmpfs", "/tmp", *shown.pop("mounts")],
            **shown,
        )  # fmt: skip
        process = await asyncio.create_subprocess_exec(
            *command, env=user_bus(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )  # fmt: skip
        try:
            async with asyncio.timeout(60):
                return await process.wait() == 0
        except TimeoutError:
            return False
        finally:
            self._kill(process, None)
            await uninterrupted(self._forget(unit))
            await uninterrupted(process.wait())

    async def _sandboxed(
        self, unit, watch, project, data, settings, eval_start, weights, staging, result, report,
        tick, seconds, card,
    ):  # fmt: skip
        if not card and not (self.config.test_venv / "bin/python").exists():
            raise SandboxError("no test environment")
        training = staging is not None
        writable = {"/tmp": self.scratch} | ({"/out": self.weights} if training else {})
        mounts = ["--dir", "/data"]
        for path, size in writable.items():
            mounts += ["--size", str(size), "--tmpfs", path]
        for name, folder in data.items():
            mounts += ["--ro-bind", str(folder), f"/data/{name}"]
        if weights:
            mounts += ["--ro-bind", str(weights), "/weights"]

        shown = self._for_card(card.base) if card else {"mounts": []}
        mounts += shown.pop("mounts")

        proto, stop_copy = Protocol(training, report), threading.Event()
        if self.first_loss:
            proto.report = lambda step, loss: proto.trouble.set()
        ours, theirs, released = [], [], False
        process = group = stopped = None
        reading = {}
        try:
            for mine in (0, 1, 0):  # results, gate, weights
                pair = os.pipe()
                ours.append(pair[mine])
                theirs.append(pair[1 - mine])
            given = {
                "phase": "train" if training else "score", "settings": settings,
                "eval_start": eval_start, "writable": list(writable), "report": theirs[0],
                "gate": theirs[1], "weights_out": theirs[2] if training else None,
                "gpu": bool(card), "base": bool(card and card.base),
            }  # fmt: skip
            command = self._command(
                unit, project, SCRIPT, [json.dumps(given)], mounts,
                ("-p", f"CPUWeight={CPU_WEIGHT}"), **shown,
            )  # fmt: skip
            process = await asyncio.create_subprocess_exec(
                *command, pass_fds=theirs, env=user_bus(), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )  # fmt: skip
            if not training:
                os.close(ours[2])
        except BaseException:
            for fd in ours:
                os.close(fd)
            await uninterrupted(self._forget(unit))
            raise
        finally:
            for fd in theirs:
                os.close(fd)
        results, release, weights_in = ours
        try:
            reading["output"] = asyncio.create_task(self._collect(process.stdout))
            if training:
                reading["weights"] = asyncio.create_task(asyncio.to_thread(
                    self._copy, weights_in, staging, proto, stop_copy, asyncio.get_running_loop()
                ))  # fmt: skip
            stream = asyncio.StreamReader()
            await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(stream), os.fdopen(results, "rb", buffering=0)
            )
            reading["lines"] = asyncio.create_task(proto.read(stream))
            group = await self._group(process, unit)
            await self._at_gate(process, group, proto, writable)
            os.write(release, b"g")
            released = True
            stopped = await self._watch(
                process, group, seconds, proto.trouble, tick, self.gpu_memory if card else None,
                watch and watch.check,
            )
        finally:
            os.close(release)
            unused = None if released else unit
            await uninterrupted(self._end_all(process, group, reading, stop_copy, proto, unused))
            # Before the gate opens, the output is the sandbox's own and may name private folders.
            if training and released:
                output, result.truncated = reading["output"].result()
                result.output = output.decode(errors="replace")
            if watch:
                try:
                    await uninterrupted(watch.left())
                finally:
                    result.peak_vram_mib = watch.peak_mib if released else None
        stopped = stopped or (watch and watch.reason)  # seen just before the end
        reading["lines"].result()
        if training:
            result.bytes, result.sha256 = reading["weights"].result()
        result.score = proto.score
        if self.first_loss and proto.count and not proto.code and not stopped:
            return
        result.code = stopped or self._judge(proto, process.returncode, training, result.bytes)

    async def check(self, project, data, settings, staging: Path, result, card=None):
        """Whether training reports a first loss in time."""
        seconds = self.config.check_timeout
        await self._job(project, data, settings, None, None, staging, result, None, None, seconds, card)

    async def _end_all(self, process, group, reading: dict, stop_copy, proto: Protocol, unused):
        """Afterwards no process, reader or thread of this job is left."""
        self._kill(process, group)
        await process.wait()
        try:
            await self._gone(group)
        finally:
            # Everything that held the pipes is gone, so they end by themselves.
            _, late = await asyncio.wait(reading.values(), timeout=20)
            stop_copy.set()
            proto.exporting.set()
            for task in late:
                if task is not reading.get("weights"):  # a thread, which sees stop_copy
                    task.cancel()
            await asyncio.gather(*late, return_exceptions=True)
            if unused:
                await self._forget(unused)
        if late:
            raise SandboxError("the training job's pipes did not end")

    @staticmethod
    def _judge(proto: Protocol, code: int, training: bool, size: int) -> str | None:
        if proto.code:
            return proto.code
        if code:
            return "training_failed" if training else "scoring_failed"
        if training and not proto.count:
            return "invalid_metrics"
        if not proto.done:
            return "training_failed" if training else "invalid_score"
        return "invalid_weights" if training and not size else None

    async def _at_gate(self, process, group: Path, proto: Protocol, writable: dict):
        ended = asyncio.ensure_future(process.wait())
        ready = asyncio.ensure_future(proto.started.wait())
        try:
            await asyncio.wait({ended, ready}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
            if not ready.done():
                raise SandboxError("the sandbox did not start")
        finally:
            ended.cancel()
            ready.cancel()
        sizes = proto.sizes
        if set(sizes) != set(writable) or any(
            type(size) is not int or not 0 < size <= writable[path] for path, size in sizes.items()
        ):
            raise SandboxError("the scratch limits are not in force")
        await self._measurable(group)

    def _copy(self, source: int, target: Path, proto: Protocol, stop, loop) -> tuple[int, str]:
        """In a thread: the weights pipe to a new private file. Always reads to the end."""
        total, hashed, failed = 0, hashlib.sha256(), False

        def fail(code):
            nonlocal failed
            failed = True
            loop.call_soon_threadsafe(proto.fail, code)

        try:
            target.unlink(missing_ok=True)
            out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
            with open(out, "wb") as file:
                while not stop.is_set():
                    if not select.select([source], [], [], 0.5)[0]:
                        continue
                    chunk = os.read(source, 1 << 20)
                    if not chunk:
                        break
                    if failed:
                        continue
                    # Its record was written first, so it can be only moments behind.
                    if not total and not proto.exporting.wait(5):
                        fail("invalid_weights")
                        continue
                    total += len(chunk)
                    if total > self.weights:
                        fail("invalid_weights")
                        continue
                    hashed.update(chunk)
                    file.write(chunk)
                if not failed:
                    file.flush()
                    os.fsync(file.fileno())
        except OSError as problem:
            fail("disk_full" if problem.errno in (errno.ENOSPC, errno.EDQUOT) else "sandbox_error")
        finally:
            os.close(source)
        return total, hashed.hexdigest()


class CheckBox(TrainBox):
    kind = "check"
    first_loss = True
