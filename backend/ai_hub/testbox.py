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
    def __init__(self, config: Config):
        self.config = config
        # Named after the data folder, so that two hubs never touch each other's jobs.
        owner = hashlib.sha256(str(config.data).encode()).hexdigest()[:10]
        self.prefix = f"ai-hub-test-{owner}-"
        self.memory = MEMORY
        self.interval = 1.0

    def sweep(self):
        """Stop jobs left over from a hub that died."""
        subprocess.run(
            ["systemctl", "--user", "stop", f"{self.prefix}*.scope"], env=user_bus(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )  # fmt: skip

    def packages(self) -> dict[str, str]:
        found = {}
        for info in self.config.test_venv.glob("lib/python3*/site-packages/*.dist-info"):
            name, version = info.name.removesuffix(".dist-info").split("-", 1)
            if name in ("torch", "numpy"):
                found[name] = version
        return found

    def command(self, unit: str, project: Path, report: int) -> list[str]:
        cmd = [
            "systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
            "-p", f"TasksMax={TASKS}", "--",
            self.config.bwrap, "--unshare-all", "--die-with-parent", "--new-session",
            "--clearenv", "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
            "--symlink", "usr/lib", "/lib",
            "--proc", "/proc", "--dev", "/dev", "--remount-ro", "/dev",
            "--size", str(WRITABLE), "--tmpfs", "/tmp",
            "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--ro-bind-try", "/etc/localtime", "/etc/localtime",
            "--ro-bind", str(self.config.test_venv), "/opt/venv",
            "--ro-bind", str(SCRIPT), "/opt/run_tests.py",
            "--ro-bind", str(project), "/project", "--chdir", "/project",
            "--remount-ro", "/",
        ]  # fmt: skip
        for key, value in {
            "HOME": "/tmp", "PATH": "/usr/bin", "LANG": "C.UTF-8", "TMPDIR": "/tmp",
            "OMP_NUM_THREADS": "4", "OPENBLAS_NUM_THREADS": "4",
        }.items():  # fmt: skip
            cmd += ["--setenv", key, value]
        return cmd + ["--", "/opt/venv/bin/python", "-I", "-B", "/opt/run_tests.py",
                      str(report), "/project"]  # fmt: skip

    async def run(self, project: Path) -> dict:
        """The tests object of the API, without head."""
        if not (self.config.test_venv / "bin/python").exists():
            raise SandboxError("no test environment")
        unit = f"{self.prefix}{uuid.uuid4().hex}.scope"
        read, write = os.pipe()
        os.set_blocking(read, False)
        process = group = None
        try:
            process = await asyncio.create_subprocess_exec(
                *self.command(unit, project, write), pass_fds=(write,), env=user_bus(),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, start_new_session=True,
            )  # fmt: skip
            os.close(write)
            write = None
            reading = asyncio.create_task(self._collect(process.stdout))
            try:
                group = await self._group(process, unit)
                stopped = await self._watch(process, group)
            finally:
                self._kill(process, group)
                await process.wait()
                output, truncated = await reading
            await self._gone(group)
            return self._result(process.returncode, stopped, self._report(read), output, truncated)
        finally:
            os.close(read)
            if write is not None:
                os.close(write)

    async def _collect(self, stream) -> tuple[bytes, bool]:
        kept, truncated = bytearray(), False
        while chunk := await stream.read(65536):
            room = OUTPUT - len(kept)
            kept += chunk[:room]
            truncated |= len(chunk) > room
        return bytes(kept), truncated

    async def _group(self, process, unit: str) -> Path | None:
        """The scope's cgroup, once its limit is seen to be in force. None if it ended first."""
        for _ in range(500):
            if process.returncode is not None:
                return None
            try:
                path = Path("/proc", str(process.pid), "cgroup").read_text().strip().split(":", 2)[2]
                if path.endswith("/" + unit):
                    group = CGROUPS / path.lstrip("/")
                    if (group / "pids.max").read_text().strip() == str(TASKS):
                        return group
            except (OSError, IndexError):
                pass
            await asyncio.sleep(0.01)
        raise SandboxError("the process limit is not in force")

    async def _watch(self, process, group: Path | None) -> str | None:
        """Wait for the end. Returns the limit that was passed, if any."""
        deadline = time.monotonic() + self.config.test_timeout
        waiting = asyncio.ensure_future(process.wait())
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return "timeout"
                await asyncio.wait({waiting}, timeout=min(self.interval, left))
                if waiting.done():
                    return None
                try:
                    used = await asyncio.to_thread(memory_used, group)
                except FileNotFoundError:
                    continue  # the scope is ending
                except (OSError, ValueError) as problem:
                    raise SandboxError("memory cannot be watched") from problem
                if used > self.memory:
                    return "resource_limit"
        finally:
            waiting.cancel()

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
    def _report(read: int) -> list[bytes]:
        try:
            return os.read(read, 65536).splitlines()
        except BlockingIOError:
            return []

    @staticmethod
    def _result(code, stopped, report, output, truncated) -> dict:
        if not stopped and report[:1] != [b"started"]:
            raise SandboxError("the sandbox did not start")
        reason = stopped
        if not reason:
            try:
                counts = json.loads(report[1])
                numbers = [counts[k] for k in ("ran", "skipped", "failures", "errors",
                                               "unexpected")]  # fmt: skip
                if len(report) != 2 or any(type(n) is not int or n < 0 for n in numbers):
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
