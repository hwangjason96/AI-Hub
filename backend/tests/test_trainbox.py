import asyncio
import os
import subprocess
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_hub import testbox, trainbox
from ai_hub.config import Config
from ai_hub.testbox import SandboxError, user_bus
from ai_hub.trainbox import CheckBox, Result, TrainBox

from .test_testbox import VENV

SAVE = "weights.write_bytes(b'w')\n"


class TrainBoxCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.source, self.staging = self.home / "project", self.home / "staging"
        self.source.mkdir()
        self.data = {}
        for name in ("train", "validation"):
            self.data[name] = self.home / "frozen" / name
            self.data[name].mkdir(parents=True)
            (self.data[name] / "A.csv").write_text(name)
        self.config = Config(host="pi.example.ts.net", home=self.home, test_venv=VENV,
                             train_timeout=30, score_timeout=30)  # fmt: skip
        self.box = TrainBox(self.config)
        self.points = []

    def tearDown(self):
        for _ in range(30):
            left = subprocess.run(
                ["systemctl", "--user", "list-units", "--no-legend", f"{self.box.prefix}*"],
                env=user_bus(), capture_output=True, text=True,
            ).stdout  # fmt: skip
            if not left.strip():
                return
            time.sleep(0.1)
        self.fail(left)

    def write(self, train="", score="return 1.0", top=""):
        def body(text):
            return textwrap.indent(textwrap.dedent(text).strip() or "pass", "    ")

        (self.source / "train.py").write_text(
            f"{textwrap.dedent(top)}\ndef train(settings, data, report, weights):\n{body(train)}\n"
            f"\ndef score(settings, data, weights, eval_start):\n{body(score)}\n"
        )

    async def train(self, **settings):
        result = Result()
        self.points.clear()
        await self.box.train(
            self.source, {"train": self.data["train"]}, {"seed": 1} | settings, self.staging,
            result, lambda *point: self.points.append(point), None,
        )  # fmt: skip
        return result

    async def score(self, eval_start="2026-11-01"):
        result = Result()
        weights = self.home / "weights"
        weights.write_bytes(b"final")
        await self.box.score(self.source, self.data, {"seed": 1}, eval_start, weights, result)
        self.assertEqual(weights.read_bytes(), b"final")
        return result

    async def expect(self, code, body):
        self.write(body)
        result = await self.train()
        self.assertEqual(result.code, code, result.output)
        return result


class JobTest(TrainBoxCase):
    async def test_a_network_trains_and_reloads(self):
        self.write(
            """
            torch.manual_seed(settings["seed"])
            net = torch.nn.Linear(1, 1)
            step = torch.optim.SGD(net.parameters(), 0.1)
            for number in range(1, 6):
                loss = ((net(torch.ones(4, 1)) - 2) ** 2).mean()
                step.zero_grad(); loss.backward(); step.step()
                report(number * 10, loss.item())
            torch.save(net.state_dict(), weights)
            """,
            "net = torch.load(weights, map_location='cpu', weights_only=True)\n"
            "return float(net['weight'] + net['bias'])",
            "import torch",
        )
        result = await self.train()
        self.assertEqual(result.code, None, result.output)
        self.assertEqual([p[0] for p in self.points], [10, 20, 30, 40, 50])
        self.assertLess(self.points[-1][1], self.points[0][1])
        self.assertEqual(self.staging.stat().st_size, result.bytes)
        (self.home / "weights").write_bytes(b"")
        scored = Result()
        await self.box.score(self.source, {}, {"seed": 1}, None, self.staging, scored)
        self.assertAlmostEqual(scored.score, 2, delta=0.5)

    async def test_isolation(self):
        look = f"""
            import os, pathlib, socket
            for path in ({str(self.home)!r}, {str(Path.home())!r}, "/home", "/run/user", "/mnt",
                         "/dev/nvidia0", "/dev/nvidiactl", "/dev/sda2"):
                assert not os.path.exists(path), path
            try:
                socket.create_connection(("1.1.1.1", 53), 2)
            except OSError:
                pass
            else:
                raise AssertionError
            for path in ("/project/x", "/x", "/data/x", "/data/train/x", "/data/train/A.csv",
                         "/opt/x", "/dev/shm/x", "/etc/x", "/weights"):
                try:
                    pathlib.Path(path).open("a")
                except OSError:
                    continue
                raise AssertionError(path)
            """
        self.write(
            look + """
            assert os.listdir(data) == ["train"] and settings == {"seed": 1, "deep": [1]}
            assert (data / "train/A.csv").read_text() == "train"
            print("said")
            report(1, 2)
            weights.write_bytes(b"w")
            """,
            look + """
            assert sorted(os.listdir(data)) == ["train", "validation"]
            assert weights.read_bytes() == b"final" and eval_start == "2026-11-01"
            return 3
            """,
        )  # fmt: skip
        result = await self.train(deep=[1])
        self.assertEqual((result.code, result.output), (None, "said\n"))
        self.assertEqual((self.points, result.bytes), ([(1, 2.0)], 1))
        result = await self.score()
        self.assertEqual((result.code, result.score, result.output), (None, 3.0, None))

    async def test_streams_larger_than_a_pipe(self):
        self.write("""
            import os
            for step in range(1, 10_001):
                report(step, 0.123456789)
            print("x" * 3_000_000)
            weights.write_bytes(os.urandom(1 << 20) * 60)
        """)
        result = await self.train()
        self.assertEqual((result.code, result.bytes, len(self.points)), (None, 60 << 20, 10_000))
        self.assertEqual((result.truncated, len(result.output)), (True, 64 << 10))


class BadJobTest(TrainBoxCase):
    async def test_invalid_reports(self):
        for report in ("0, 1.0", "1, float('nan')", "1, float('inf')", "True, 1.0", "1, True",
                       "1.0, 1.0", "2**53, 1.0", "1, 10**400", "1, '2'"):  # fmt: skip
            with self.subTest(report):
                await self.expect("invalid_metrics", f"""
                    try:
                        report({report})
                    except ValueError:
                        pass  # hiding it does not help
                    report(5, 1.0); {SAVE}""")  # fmt: skip
        with self.subTest("order"):
            await self.expect("invalid_metrics", f"report(2, 1.0); report(2, 1.0); {SAVE}")
            self.assertEqual(self.points, [(2, 1.0)])
        with self.subTest("too many"):
            await self.expect("invalid_metrics",
                              f"for n in range(10_001): report(n + 1, 1.0)\n{SAVE}")  # fmt: skip
        with self.subTest("none"):
            await self.expect("invalid_metrics", SAVE)

    async def test_project_code_writing_to_the_result_pipe(self):
        find = """
            import os
            pipes = [f for f in range(3, 40) if os.path.exists(f"/proc/self/fd/{f}")
                     and os.readlink(f"/proc/self/fd/{f}").startswith("pipe")]
            report(1, 1.0)
            """
        for name, line, code in (
            ("junk", b"hello\\n", "invalid_metrics"), ("long", b"1" * 400, "invalid_metrics"),
            ("extra field", b'{"step":2,"loss":1,"x":1}\\n', "invalid_metrics"),
            ("twice", b'{"step":2,"step":3,"loss":1}\\n', "invalid_metrics"),
            ("done early", b'{"trained":true}\\n', "invalid_metrics"),
            ("no end", b'{"step":2', "invalid_metrics"),
            ("odd value", b'{"invalid":[]}\\n', "invalid_metrics"),
        ):
            with self.subTest(name):
                await self.expect(code, find + f"""
            os.write(pipes[0], {line!r}.replace(b"\\\\n", b"\\n"))
            os._exit(0)""")  # fmt: skip
        with self.subTest("weights too early"):
            with patch.object(trainbox.threading.Event, "wait", lambda *_: False):
                await self.expect("invalid_weights", find + """
            import time
            os.write(pipes[1], b"early"); time.sleep(20)""")  # fmt: skip

    async def test_invalid_weights(self):
        for name, body in {
            "missing": "", "empty": "weights.touch()", "link": "weights.symlink_to('/project/train.py')",
            "folder": "weights.mkdir()", "beside": SAVE + "(weights.parent / 'old').touch()",
            "two names": SAVE + "import os; os.link(weights, '/out/b'); os.remove('/out/b'); "
                         "os.link(weights, '/out/c')",
        }.items():  # fmt: skip
            with self.subTest(name):
                await self.expect("invalid_weights", f"report(1, 1.0)\n{body}")
        self.box.weights = 1 << 20
        with self.subTest("too large"):
            await self.expect("invalid_weights", "report(1, 1.0); weights.write_bytes(bytes(2 << 20))")


class FailedJobTest(TrainBoxCase):
    async def test_failures(self):
        for name, body in {
            "error": "1 / 0", "exit": "raise SystemExit(0)", "returns": f"report(1, 1.0); {SAVE}return 1",
            "leaves": "import os; report(1, 1.0); os._exit(0)",
        }.items():  # fmt: skip
            with self.subTest(name):
                result = await self.expect("training_failed", body)
                if name == "error":
                    self.assertIn("ZeroDivisionError", result.output)
        self.write(top="import not_there")
        self.assertIn("not_there", (await self.train()).output)
        for body, code in {
            "1 / 0": "scoring_failed", "return None": "invalid_score", "return True": "invalid_score",
            "return float('nan')": "invalid_score", "import os; os._exit(0)": "invalid_score",
        }.items():  # fmt: skip
            with self.subTest(body):
                self.write(score="print('held-out'); " + body)
                result = await self.score()
                self.assertEqual((result.code, result.output, result.score), (code, None, None))

    async def test_limits(self):
        with self.subTest("time"):
            self.config.train_timeout = 1.5
            await self.expect("timeout", """
                import subprocess
                report(1, 1.0)
                subprocess.run(["sleep", "60"], start_new_session=True)""")
            self.assertEqual(self.points, [(1, 1.0)])
            self.config.train_timeout = 30
        with self.subTest("threads"):
            await self.expect("resource_limit", """
                import threading, time
                for _ in range(100):
                    threading.Thread(target=time.sleep, args=(5,), daemon=True).start()""")
        with self.subTest("scratch"):
            self.box.scratch = 1 << 20
            await self.expect("resource_limit", "open('/tmp/x', 'wb').write(bytes(2 << 20))")
        with self.subTest("memory"):
            self.box.memory, self.box.interval = 200 << 20, 0.1
            await self.expect("resource_limit", "a = bytearray(b'x') * (400 << 20)\nimport time; time.sleep(20)")

    async def test_a_leftover_thread_does_not_hold_the_slot(self):
        self.write(f"""
            import threading, time
            threading.Thread(target=time.sleep, args=(60,)).start()
            report(1, 1.0); {SAVE}""")
        began = time.monotonic()
        self.assertIsNone((await self.train()).code)
        self.assertLess(time.monotonic() - began, 20)


class GateTest(TrainBoxCase):
    async def test_no_project_code_without_limits(self):
        self.write(top="print('PROJECT CODE RAN')")
        command = self.box._command

        def swap(old, new):
            def changed(*args):
                return [a.replace(old, new) for a in command(*args)]

            return patch.object(self.box, "_command", changed)

        def broken(group):
            raise PermissionError

        for name, change in {
            "threads": swap("TasksMax=64", "TasksMax=99"),
            "cpu": swap("CPUWeight=10", "CPUWeight=50"),
            "scratch": swap(str(trainbox.SCRATCH), str(2 * trainbox.SCRATCH)),
            "memory": patch.object(testbox, "memory_used", broken),
            "memory reads nothing": patch.object(testbox, "memory_used", lambda group: 0),
            "sandbox": patch.object(self.config, "bwrap", "/usr/bin/false"),
            "environment": patch.object(self.config, "test_venv", self.home / "none"),
        }.items():
            with self.subTest(name), change:
                result = Result()
                with self.assertRaises(SandboxError):
                    await self.box.train(self.source, {}, {}, self.staging, result, None, None)
                self.assertNotIn("PROJECT CODE RAN", result.output or "")

    async def test_cancelling_keeps_the_output_and_ends_the_job(self):
        self.write("print('so far', flush=True); report(1, 1.0)\nimport time; time.sleep(60)")
        result = Result()
        job = asyncio.create_task(self.box.train(
            self.source, {}, {}, self.staging, result, lambda *p: self.points.append(p), None))  # fmt: skip
        while not self.points:
            await asyncio.sleep(0.02)
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertEqual(result.output, "so far\n")

    async def test_cancelling_at_any_moment_leaves_nothing(self):
        """Also while the job starts, and twice while it is being cleaned up."""
        self.write("report(1, 1.0); weights.write_bytes(bytes(5 << 20))\nimport time; time.sleep(0.3)")

        def pipes():
            links = []
            for name in os.listdir("/proc/self/fd"):
                try:
                    links.append(os.readlink(f"/proc/self/fd/{name}"))
                except FileNotFoundError:
                    pass
            return sum(link.startswith("pipe") for link in links)

        ended, real = [], self.box._gone

        async def gone(group):
            await asyncio.sleep(0.05)
            await real(group)
            ended.append(1)

        before = pipes()
        with patch.object(self.box, "_gone", gone):
            for number in range(24):
                with self.subTest(number):
                    ended.clear()
                    job = asyncio.create_task(self.box.train(
                        self.source, {}, {}, self.staging, Result(), lambda *_: None, None))  # fmt: skip
                    await asyncio.sleep(number * 0.03)
                    job.cancel()
                    await asyncio.sleep(0.02)
                    job.cancel()
                    await asyncio.wait({job})
                    self.assertTrue(job.cancelled() or number > 12, job)
                    self.assertTrue(ended or number == 0)
                    self.assertEqual(pipes(), before)
                    self.assertFalse([t for t in threading.enumerate() if "_copy" in str(t)])

    async def test_the_check_ends_at_the_first_loss(self):
        self.config.check_timeout = 2
        for body, code in (
            ("report(1, 1.0)\nimport time; time.sleep(60)", None),
            ("report(1, float('nan'))", "invalid_metrics"),
            ("print('why'); raise ValueError", "training_failed"),
            ("import time; time.sleep(60)", "timeout"),
        ):  # fmt: skip
            with self.subTest(code=code):
                self.write(body)
                box, result = CheckBox(self.config), Result()
                self.assertNotEqual(box.prefix, self.box.prefix)
                began = time.monotonic()
                await box.check(self.source, {"train": self.data["train"]}, {}, self.staging, result)
                self.assertEqual(result.code, code, result.output)
                self.assertLess(time.monotonic() - began, 15)

    async def test_the_output_of_a_broken_sandbox_is_not_shown(self):
        self.write()
        result = Result()
        with self.assertRaises(SandboxError):
            await self.box.train(self.source, {"train": self.home / "not-there"}, {}, self.staging,
                                 result, None, None)  # fmt: skip
        self.assertIsNone(result.output)

    async def test_the_sweep_fails_closed(self):
        self.box.sweep()
        unit = f"{self.box.prefix}left.scope"
        left = subprocess.Popen(
            ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={unit}",
             "sleep", "30"], env=user_bus())  # fmt: skip
        time.sleep(0.5)
        with patch.object(testbox.TestBox, "sweep", lambda self: None):
            with self.assertRaises(SandboxError):
                self.box.sweep()
        await asyncio.to_thread(self.box.sweep)
        self.assertNotEqual(await asyncio.to_thread(left.wait, 5), 0)
