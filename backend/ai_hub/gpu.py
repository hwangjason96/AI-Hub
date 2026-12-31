"""The graphics card: whether it can be used, and what is on it while a job runs."""

import asyncio
import json
import logging
import time
from pathlib import Path

from .config import Config
from .datasets import DataError
from .testbox import SandboxError, uninterrupted

log = logging.getLogger("ai_hub")
DEVICES = ("/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm")
DRIVER = ("/sys/module/nvidia", "/sys/module/nvidia_uvm")  # without these CUDA finds no card
SCRIPT = Path(__file__).with_name("gpu_watch.py")
MEMORY = 14 << 30  # bytes of video memory for one job
LATE = 5.0  # seconds without a reading until the job is stopped
FIRST = 20.0  # seconds until the first reading, which starts the driver
MESSAGES = {
    "gpu_unavailable": "The graphics card or its environment on the Pi cannot be used.",
    "gpu_busy": "Another program is using the graphics card.",
}
ENVIRONMENT = {
    "CUDA_VISIBLE_DEVICES": "0", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
    "HF_HOME": "/tmp/hf", "TOKENIZERS_PARALLELISM": "false", "USE_HUB_KERNELS": "0", "TQDM_DISABLE": "1",
}  # fmt: skip


def trouble(code: str) -> DataError:
    return DataError(code, MESSAGES[code])


def missing(config: Config) -> bool:
    """A cheap look, without starting the driver."""
    needed = [*DEVICES, *DRIVER, config.gpu_venv / "bin/python"]
    return not all(Path(path).exists() for path in needed)


def belongs(pid: int, unit: str) -> bool | None:
    """Whether a process is in the job's scope. None if it has ended."""
    try:
        return unit in Path("/proc", str(pid), "cgroup").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None


class Watch:
    """Readings of the card from a helper process, as long as one job runs."""

    def __init__(self, config: Config, unit: str):
        self.config, self.unit = config, unit
        self.process = self.reader = None
        self.fresh = asyncio.Condition()
        self.latest, self.at, self.ended = {}, 0.0, False
        self.own: set[int] = set()
        self.card = self.idle = self.peak = None  # idle is set when the job may start
        self.leaving, self.reason = False, None

    async def start(self, *args: str):
        self.process = await asyncio.create_subprocess_exec(
            self.config.gpu_python, "-I", "-B", str(SCRIPT), *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            while line := await self.process.stdout.readline():
                reading = json.loads(line)
                if self.card not in (None, reading["card"]):
                    return  # another card than before: as good as none
                self.card = reading["card"]
                if self.idle is not None:
                    self._take(reading)
                async with self.fresh:
                    self.latest, self.at = reading, time.monotonic()
                    self.fresh.notify_all()
        finally:
            async with self.fresh:
                self.ended = True
                self.fresh.notify_all()

    async def next(self, seconds: float) -> dict | None:
        """A reading newer than the last one seen, or None if none comes in time."""
        before = self.at
        try:
            async with asyncio.timeout(seconds), self.fresh:
                await self.fresh.wait_for(lambda: self.at > before or self.ended)
        except TimeoutError:
            return None
        return self.latest if self.at > before else None

    def _foreign(self, reading: dict) -> bool:
        found = False
        for pid in reading["pids"]:
            inside = belongs(pid, self.unit)
            if inside:
                self.own.add(pid)
            elif inside is False and pid not in self.own:
                found = True
        return found

    def _take(self, reading: dict):
        """Every reading of a job counts, also one that comes just before it ends."""
        if self.leaving:
            return  # who comes now is no trouble for this job
        self.peak = max(self.peak or 0, reading["used"] - self.idle)
        foreign = self._foreign(reading)
        if not self.reason:
            self.reason = "gpu_busy" if foreign else "resource_limit" if self.peak > MEMORY else None

    @property
    def peak_mib(self) -> int | None:
        return None if self.peak is None else -(-self.peak >> 20)

    async def free(self):
        """Refuses unless a job can start on the card now."""
        reading = await self.next(FIRST)
        if not reading:
            raise trouble("gpu_unavailable")
        if self._foreign(reading) or reading["free"] < MEMORY:
            raise trouble("gpu_busy")
        self.idle = reading["used"]

    def check(self) -> str | None:
        """Called every second of a job. Returns why it must stop."""
        if self.ended:  # the helper stops when the driver gives it an error
            raise trouble("gpu_unavailable")
        if time.monotonic() - self.at > LATE:
            raise SandboxError("the graphics card cannot be watched")
        return self.reason

    async def left(self):
        """Wait until nothing of the job is on the card."""
        self.leaving = True
        deadline = time.monotonic() + 20
        while (seconds := deadline - time.monotonic()) > 0:
            reading = await self.next(min(LATE, seconds))
            if not reading:
                break
            # A process that has ended but is still listed is taken for one of the job.
            if all(belongs(pid, self.unit) is False and pid not in self.own for pid in reading["pids"]):
                return
        if self.ended:
            raise trouble("gpu_unavailable")
        raise SandboxError("the graphics card was not released")

    async def close(self):
        if self.process:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
            try:
                async with asyncio.timeout(LATE):
                    await self.process.wait()
            except TimeoutError:  # stuck in the driver, where not even a kill reaches it
                log.error("the graphics card's helper does not end")
                self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)


async def ready(config: Config):
    """Refuses with gpu_unavailable or gpu_busy unless a job could start now."""
    if missing(config):
        raise trouble("gpu_unavailable")
    watch = Watch(config, "no job")
    try:
        await watch.start("once")
        await watch.free()
    finally:
        await uninterrupted(watch.close())

