"""Runs a project's tests in a sandbox without network, logins or your files.

systemd limits the number of processes, bubblewrap isolates, and the hub watches memory
because this Pi's kernel has no memory control: a short spike can pass the limit.
"""

import asyncio
import hashlib
import json
import logging
import os
import signal
import subprocess
import time
import uuid
from pathlib import Path

from .config import Config

log = logging.getLogger("ai_hub")

TASKS = 64
WRITABLE = 256 << 20
MEMORY = 2 << 30
OUTPUT = 64 << 10
CGROUPS = Path("/sys/fs/cgroup")
SCRIPT = Path(__file__).with_name("run_tests.py")


class SandboxError(Exception):
    pass


def user_bus() -> dict[str, str]:
    run = f"/run/user/{os.getuid()}"
    return {
        "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": run,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={run}/bus",
    }  # fmt: skip


async def uninterrupted(cleanup):
    """Finish this cleanup even if cancelled meanwhile, and only then pass the cancellation on."""
    running, cancelled = asyncio.ensure_future(cleanup), None
    while not running.done():
        try:
            await asyncio.shield(running)
        except asyncio.CancelledError as problem:
            cancelled = problem
        except Exception:
            pass  # raised below
    result = running.result()
    if cancelled:
        raise cancelled
    return result


def memory_used(group: Path) -> int:
    """Summed PSS of every process in the scope."""
    total = 0
    for pid in (group / "cgroup.procs").read_text().split():
        try:
            for line in Path("/proc", pid, "smaps_rollup").read_text().splitlines():
                if line.startswith("Pss:"):
                    total += int(line.split()[1]) << 10
        except (FileNotFoundError, ProcessLookupError):
            pass  # it has just ended
    return total


class TestBox:
    kind = "test"

    def __init__(self, config: Config):
        self.config = config
        # Named after the data folder, so that two hubs never touch each other's jobs.
        owner = hashlib.sha256(str(config.data).encode()).hexdigest()[:10]
        self.prefix = f"ai-hub-{self.kind}-{owner}-"
        self.memory = MEMORY
        self.interval = 1.0

    def sweep(self):
        """Stop jobs left over from a hub that died."""
        subprocess.run(
            ["systemctl", "--user", "stop", f"{self.prefix}*.scope"], env=user_bus(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )  # fmt: skip

    @staticmethod
    def packages(venv: Path, wanted=("torch", "numpy")) -> dict[str, str]:
        found = {}
        for info in venv.glob("lib/python3*/site-packages/*.dist-info"):
            name, version = info.name.removesuffix(".dist-info").split("-", 1)
            if name in wanted:
                found[name] = version
        return found

    def command(self, unit: str, project: Path, report: int, gate: int) -> list[str]:
        return self._command(
            unit, project, SCRIPT, [str(report), str(gate), "/project"],
            ["--size", str(WRITABLE), "--tmpfs", "/tmp"],
        )  # fmt: skip

    def _limits(self) -> dict[str, str]:
        """What must be read back from the scope's cgroup before project code runs."""
        return {"pids.max": str(TASKS)}

    def _command(
        self, unit: str, project: Path, script: Path, args: list[str], mounts: list[str],
        properties=(), venv: Path | None = None, devices=(), environment={},
    ) -> list[str]:  # fmt: skip
        card = [part for path in devices for part in ("--dev-bind", path, path)]
        cmd = [
            "systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
            "-p", f"TasksMax={TASKS}", *properties, "--",
            self.config.bwrap, "--unshare-all", "--die-with-parent", "--new-session",
            "--clearenv", "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
            "--symlink", "usr/lib", "/lib",
            "--proc", "/proc", "--dev", "/dev", *card, "--remount-ro", "/dev", *mounts,
            "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--ro-bind-try", "/etc/localtime", "/etc/localtime",
            "--ro-bind", str(venv or self.config.test_venv), "/opt/venv",
            "--ro-bind", str(script), f"/opt/{script.name}",
            "--ro-bind", str(project), "/project", "--chdir", "/project",
            "--remount-ro", "/",
        ]  # fmt: skip
        for key, value in {
            "HOME": "/tmp", "PATH": "/usr/bin", "LANG": "C.UTF-8", "TMPDIR": "/tmp",
            "OMP_NUM_THREADS": "4", "OPENBLAS_NUM_THREADS": "4", **environment,
        }.items():  # fmt: skip
            cmd += ["--setenv", key, value]
        return cmd + ["--", "/opt/venv/bin/python", "-I", "-B", f"/opt/{script.name}", *args]

    async def run(self, project: Path) -> dict:
        """The tests object of the API, without head."""
        try:
            return await self._run(project)
        except OSError as problem:
            raise SandboxError("the test job failed") from problem

    async def _run(self, project: Path) -> dict:
        if not (self.config.test_venv / "bin/python").exists():
            raise SandboxError("no test environment")
        unit = f"{self.prefix}{uuid.uuid4().hex}.scope"
        process, group, released = None, None, False
        report, write = os.pipe()
        try:
            gate, release = os.pipe()
        except OSError:
            os.close(report)
            os.close(write)
            raise
        os.set_blocking(report, False)
        try:
            try:
                process = await asyncio.create_subprocess_exec(
                    *self.command(unit, project, write, gate), pass_fds=(write, gate),
                    env=user_bus(), stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )  # fmt: skip
            except asyncio.CancelledError:
                await uninterrupted(self._forget(unit))
                raise
            finally:
                os.close(write)
                os.close(gate)
            reading = asyncio.create_task(self._collect(process.stdout))
            try:
                group = await self._group(process, unit)
                await self._ready(process, group, report)
                os.write(release, b"g")
                released = True
                stopped = await self._watch(process, group)
            finally:
                unused = None if released else unit
                output, truncated = await uninterrupted(self._end(process, group, reading, unused))
            return self._result(process.returncode, stopped, self._read(report), output, truncated)
        finally:
            os.close(report)
            os.close(release)

    async def _end(self, process, group: Path | None, reading, unused) -> tuple[bytes, bool]:
        self._kill(process, group)
        await process.wait()
        output = await reading
        await self._gone(group)
        if unused:
            await self._forget(unused)
        return output

    async def _forget(self, unit: str):
        """A job killed while systemd was registering it can leave an empty scope behind."""

        def stop():
            subprocess.run(
                ["systemctl", "--user", "stop", unit], env=user_bus(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )  # fmt: skip

        try:
            await asyncio.to_thread(stop)
        except (OSError, subprocess.SubprocessError):
            pass  # the sweep at the next start removes it

    async def _collect(self, stream) -> tuple[bytes, bool]:
        kept, truncated = bytearray(), False
        while chunk := await stream.read(65536):
            room = OUTPUT - len(kept)
            kept += chunk[:room]
            truncated |= len(chunk) > room
        return bytes(kept), truncated

    async def _group(self, process, unit: str) -> Path:
        """The scope's cgroup, once its limits are seen to be in force."""
        for _ in range(500):
            if process.returncode is not None:
                raise SandboxError("the sandbox did not start")
            try:
                path = Path("/proc", str(process.pid), "cgroup").read_text().strip().split(":", 2)[2]
                if path.endswith("/" + unit):
                    group = CGROUPS / path.lstrip("/")
                    wanted = self._limits()
                    if {name: (group / name).read_text().strip() for name in wanted} == wanted:
                        return group
            except (OSError, IndexError):
                pass
            await asyncio.sleep(0.01)
        raise SandboxError("the limits are not in force")

    async def _ready(self, process, group: Path, report: int):
        """Wait for the test script, held at its gate, and see that memory can be measured."""
        for _ in range(3000):
            if said := self._read(report):
                if said != b"started\n":
                    raise SandboxError("the sandbox did not start")
                return await self._measurable(group)
            if process.returncode is not None:
                break
            await asyncio.sleep(0.01)
        raise SandboxError("the sandbox did not start")

    @staticmethod
    async def _measurable(group: Path):
        try:
            if await asyncio.to_thread(memory_used, group) > 0:
                return
        except (OSError, ValueError) as problem:
            raise SandboxError("memory cannot be watched") from problem
        raise SandboxError("memory cannot be watched")

    async def _watch(
        self, process, group: Path, seconds: float | None = None, trouble=None, tick=None,
        memory: int | None = None, more=None,
    ) -> str | None:  # fmt: skip
        """Wait for the end, or for the trouble event. Returns the limit that was passed, if any."""
        deadline = time.monotonic() + (seconds or self.config.test_timeout)
        waiting = {asyncio.ensure_future(process.wait())}
        if trouble:
            waiting.add(asyncio.ensure_future(trouble.wait()))
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return "timeout"
                done, _ = await asyncio.wait(
                    waiting, timeout=min(self.interval, left), return_when=asyncio.FIRST_COMPLETED
                )
                if tick:
                    tick()
                if done:
                    return None
                try:
                    used = await asyncio.to_thread(memory_used, group)
                except FileNotFoundError:
                    continue  # the scope is ending
                except (OSError, ValueError) as problem:
                    raise SandboxError("memory cannot be watched") from problem
                if used > (memory or self.memory):
                    return "resource_limit"
                if more and (reason := more()):
                    return reason
        finally:
            for one in waiting:
                one.cancel()

    @staticmethod
    def _kill(process, group: Path | None):
        try:
            if group:
                (group / "cgroup.kill").write_text("1")
        except OSError:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    @staticmethod
    async def _gone(group: Path | None):
        for _ in range(500):
            try:
                if not group or not (group / "cgroup.procs").read_text().strip():
                    return
            except OSError:
                return
            await asyncio.sleep(0.01)
        raise SandboxError("the test job did not end")

    @staticmethod
    def _read(report: int) -> bytes:
        try:
            return os.read(report, 65536)
        except BlockingIOError:
            return b""

    @staticmethod
    def _result(code, stopped, report, output, truncated) -> dict:
        reason = stopped
        if not reason:
            try:
                counts = json.loads(report)
                numbers = [counts[k] for k in ("ran", "skipped", "failures", "errors",
                                               "unexpected")]  # fmt: skip
                if any(type(n) is not int or n < 0 for n in numbers):
                    raise ValueError
                ran, skipped, *bad = numbers
                if any(bad) or code != 0:
                    reason = "test_failed"
                elif ran - skipped < 1:
                    reason = "no_tests"
            except (IndexError, ValueError, KeyError, TypeError):
                reason = "test_failed"
        return {
            "status": "failed" if reason else "passed",
            "exit_code": code if code is not None and code >= 0 and not stopped else None,
            "output": output.decode(errors="replace"),
            "truncated": truncated,
            "reason": reason,
        }
