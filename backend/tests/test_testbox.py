import asyncio
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_hub import testbox
from ai_hub.config import Config
from ai_hub.testbox import OUTPUT, SandboxError, TestBox, user_bus

VENV = Path.home() / ".local/share/ai-hub/test-venv"


class BoxTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.source = self.home / "project"
        (self.source / "tests").mkdir(parents=True)
        config = Config(host="pi.example.ts.net", home=self.home, test_venv=VENV, test_timeout=30)
        self.box = TestBox(config)

    def tearDown(self):
        for _ in range(30):  # systemd forgets an ended scope a moment later
            left = subprocess.run(
                ["systemctl", "--user", "list-units", "--no-legend", f"{self.box.prefix}*"],
                env=user_bus(), capture_output=True, text=True,
            ).stdout  # fmt: skip
            if not left.strip():
                return
            time.sleep(0.1)
        self.fail(left)

    def write(self, body, name="tests/test_a.py", head="import unittest\n"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(head + textwrap.dedent(body))

    def case(self, body, **kwargs):
        lines = textwrap.indent(textwrap.dedent(body).strip(), " " * 8)
        self.write(f"class T(unittest.TestCase):\n    def test_it(self):\n{lines}\n", **kwargs)

    async def expect(self, status, reason):
        result = await self.box.run(self.source)
        self.assertEqual((result["status"], result["reason"]), (status, reason), result["output"])
        return result

    async def test_torch_numpy_and_nested_tests(self):
        self.case("""
            import torch, numpy
            from pkg.model import V
            self.assertEqual(float(torch.ones(3).sum()) + numpy.ones(1)[0], V)
            self.assertFalse(torch.cuda.is_available())
        """)
        self.case("self.assertTrue(True)", name="tests/deep/test_b.py")
        self.write("V = 4\n", name="pkg/model.py", head="")
        result = await self.expect("passed", None)
        self.assertIn("Ran 2 tests", result["output"])
        self.assertEqual((result["exit_code"], result["truncated"]), (0, False))
        self.assertEqual(set(self.box.packages(VENV)), {"torch", "numpy"})

    async def test_isolation(self):
        (self.home / "photo").write_text("private")
        self.case(f"""
            import os, socket, pathlib, tempfile
            for path in ({str(self.home)!r}, {str(Path.home())!r}, "/home", "/run/user", "/mnt",
                         "/dev/nvidia0", "/dev/sda2"):
                self.assertFalse(os.path.exists(path), path)
            with self.assertRaises(OSError):
                socket.create_connection(("1.1.1.1", 53), 2)
            for path in ("/project/x", "/x", "/usr/x", "/dev/x", "/dev/shm/x", "/opt/x",
                         "/opt/venv/x", "/etc/x"):
                with self.assertRaises(OSError, msg=path):
                    pathlib.Path(path).write_text("x")
            self.assertEqual(set(os.environ) - {{"HOME", "PATH", "LANG", "TMPDIR", "PWD", "LC_CTYPE",
                             "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS"}}, set())
            with tempfile.TemporaryDirectory() as folder:
                pathlib.Path(folder, "ok").write_text("x")
        """)
        await self.expect("passed", None)

    async def test_failures(self):
        with self.subTest("nothing"):
            await self.expect("failed", "no_tests")
        with self.subTest("skipped"):
            self.case("self.skipTest('later')")
            await self.expect("failed", "no_tests")
        for name, body in {
            "assertion": "self.fail()",
            "error": "1 / 0",
            "claims success": "import os; print('Ran 1 test'); print('OK'); os._exit(0)",
            "exit": "raise SystemExit(0)",
        }.items():
            with self.subTest(name):
                self.case(body)
                await self.expect("failed", "test_failed")
        with self.subTest("import"):
            self.case("pass")
            self.write("import not_there\n", name="tests/test_b.py")
            result = await self.expect("failed", "test_failed")
            self.assertIn("not_there", result["output"])

    async def test_project_cannot_replace_the_standard_library(self):
        self.write("raise SystemExit('hijacked')\n", name="unittest.py", head="")
        self.write("raise SystemExit('hijacked')\n", name="logging.py", head="")
        self.case("import logging")
        await self.expect("passed", None)

    async def test_noise_is_cut_without_failing(self):
        self.case("print('x' * 3_000_000)")
        result = await self.expect("passed", None)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["output"]), OUTPUT)

    async def test_time(self):
        self.box.config.test_timeout = 1.5
        self.case("import subprocess; subprocess.run(['sleep', '60'], start_new_session=True)")
        result = await self.expect("failed", "timeout")
        self.assertIsNone(result["exit_code"])

    async def test_memory(self):
        self.box.memory, self.box.interval = 200 << 20, 0.1
        self.case("import time; a = bytearray(b'x') * (400 << 20); time.sleep(20)")
        await self.expect("failed", "resource_limit")

    async def test_processes_and_disk(self):
        self.case("""
            import threading, time
            for _ in range(100):
                threading.Thread(target=time.sleep, args=(5,), daemon=True).start()
        """)
        result = await self.expect("failed", "test_failed")
        self.assertIn("can't start new thread", result["output"])
        self.case("""
            import tempfile
            with tempfile.TemporaryFile() as f:
                for _ in range(300):
                    f.write(b"x" * (1 << 20))
        """)
        result = await self.expect("failed", "test_failed")
        self.assertIn("No space left", result["output"])

    async def test_fails_closed(self):
        self.case("pass")
        self.box.config.bwrap = "/usr/bin/false"
        with self.assertRaises(SandboxError):
            await self.box.run(self.source)
        self.box.config.test_venv = self.home / "none"
        with self.assertRaises(SandboxError):
            await self.box.run(self.source)

    async def test_no_project_code_without_limits(self):
        self.case("print('PROJECT CODE RAN')")
        collected = []
        real = self.box._collect

        async def collect(stream):
            collected.append(await real(stream))
            return collected[-1]

        def broken(group):
            raise PermissionError

        for name, change in {
            "processes": patch.object(testbox, "TASKS", "max"),
            "memory": patch.object(testbox, "memory_used", broken),
            "memory reads nothing": patch.object(testbox, "memory_used", lambda group: 0),
        }.items():
            with self.subTest(name), patch.object(self.box, "_collect", collect), change:
                if name == "processes":  # the limit asked for is not the one in force
                    command = self.box.command
                    def unlimited(*args):
                        return [a.replace("TasksMax=max", "TasksMax=99") for a in command(*args)]
                    with patch.object(self.box, "command", unlimited):
                        with self.assertRaises(SandboxError):
                            await self.box.run(self.source)
                else:
                    with self.assertRaises(SandboxError):
                        await self.box.run(self.source)
                self.assertNotIn(b"PROJECT CODE RAN", collected.pop()[0])

    async def test_cancelling_waits_until_the_job_is_gone(self):
        self.case("import time; time.sleep(60)")
        gone, real, watch = [], self.box._gone, self.box._watch
        started = asyncio.Event()

        async def note(group):
            await real(group)
            gone.append(group)

        async def watching(*args):
            started.set()
            return await watch(*args)

        with patch.object(self.box, "_gone", note), patch.object(self.box, "_watch", watching):
            job = asyncio.create_task(self.box.run(self.source))
            await asyncio.wait_for(started.wait(), 20)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.assertEqual(len(gone), 1)
        self.assertIsNotNone(gone[0])

    async def test_a_job_that_ends_at_the_gate(self):
        self.case("pass")
        ready = self.box._ready

        async def killed(process, group, report):
            await ready(process, group, report)
            (group / "cgroup.kill").write_text("1")
            await process.wait()

        with patch.object(self.box, "_ready", killed), self.assertRaises(SandboxError):
            await self.box.run(self.source)
