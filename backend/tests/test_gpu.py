"""Training on the graphics card: base models, waiting, and the real sandbox if there is a card."""

import asyncio
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_hub import agents, gpu, training
from ai_hub.config import Config
from ai_hub.datasets import DataError
from ai_hub.models import Models
from ai_hub.store import Rejected, Store
from ai_hub.testbox import SandboxError
from ai_hub.trainbox import Card, CheckBox, Result

from .test_automate import AutoCase
from .test_trainbox import TrainBoxCase
from .test_training import CONFIG, TrainingCase

VENV = Path.home() / ".local/share/ai-hub/gpu-venv"
GPU = CONFIG | {"device": "cuda", "base_model": None}
TUNED = CONFIG | {"device": "cuda", "base_model": "Tiny-1"}


def base(root, name="Tiny-1", released="2025-04-28"):
    path = root / name
    path.mkdir(parents=True)
    for file, text in (("config.json", '{"hidden_size":8}'), ("m.safetensors", "weights"),
                       ("released.txt", released + "\n")):  # fmt: skip
        (path / file).write_text(text)
        (path / file).chmod(0o600)
    return path


class ConfigTest(unittest.TestCase):
    def test_device_and_base_model(self):
        def read(**fields):
            return training.placed(training.read_config(json.dumps(CONFIG | fields).encode()))

        self.assertEqual(training.placed(CONFIG), ("cpu", None))
        for device, name in (("cpu", None), ("cuda", None), ("cuda", "Qwen3-8B-4bit")):
            self.assertEqual(read(device=device, base_model=name), (device, name))
        for fields in (
            {"device": "cuda"}, {"base_model": None}, {"device": "cpu", "base_model": "Tiny-1"},
            {"device": "gpu", "base_model": None}, {"device": None, "base_model": None},
            {"device": "cuda", "base_model": "../x"}, {"device": "cuda", "base_model": ""},
            {"device": "cuda", "base_model": "a" * 65}, {"device": "cuda", "base_model": 3},
            {"device": "cuda", "base_model": "Tiny\n"}, {"device": [], "base_model": None},
            {"device": "cuda", "base_model": None, "more": 1},
        ):  # fmt: skip
            with self.subTest(fields), self.assertRaises(ValueError):
                read(**fields)


class ModelsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.store = Store(self.data / "hub.db")
        self.addCleanup(self.store.close)
        self.models = Models(self.data, self.store)

    async def refused(self, code, name="Tiny-1"):
        with self.assertRaises(DataError) as caught:
            await self.models.pin(name)
        self.assertEqual(caught.exception.code, code)

    async def test_a_model_is_read_once_and_then_must_not_change(self):
        path = base(self.models.root)
        first = await self.models.pin("Tiny-1")
        self.assertEqual((len(first["id"]), first["released"]), (64, "2025-04-28"))
        with patch.object(Models, "_hash", side_effect=AssertionError):
            again = Models(self.data, self.store)  # as after a restart
            self.assertEqual(await again.pin("Tiny-1"), first)
        again.verify(first)
        file = path / "m.safetensors"
        times = file.stat()
        file.write_text("WEIGHTS")  # same size, and the old time put back
        os.utime(file, ns=(times.st_atime_ns, times.st_mtime_ns))
        await self.refused("model_changed")
        with self.assertRaises(DataError):
            self.models.verify(first)

    async def test_a_swapped_folder_is_noticed(self):
        path = base(self.models.root)
        await self.models.pin("Tiny-1")
        os.rename(path, self.data / "old")
        base(self.models.root)
        await self.refused("model_changed")

    async def test_a_change_while_it_is_read_is_noticed(self):
        path = base(self.models.root)
        real = Models._hash

        def change(models, *args):
            found = real(models, *args)
            (path / "config.json").write_text("{}")
            return found

        with patch.object(Models, "_hash", change):
            await self.refused("model_changed")
        self.assertIsNone(self.models._saved("Tiny-1"))

    async def test_folders_that_cannot_be_used(self):
        await self.refused("model_missing")

        def link(p):
            (p / "config.json").unlink()
            (p / "config.json").symlink_to("/etc/hostname")

        for number, (change, code) in enumerate((
            (lambda p: (p / "m.safetensors").unlink(), "model_missing"),
            (lambda p: (p / "config.json").unlink(), "model_missing"),
            (lambda p: (p / "released.txt").unlink(), "model_missing"),
            (lambda p: (p / "released.txt").write_text("soon"), "invalid_model"),
            (lambda p: (p / "released.txt").write_text("2025-02-30"), "invalid_model"),
            (lambda p: (p / "released.txt").write_text("2999-01-01"), "invalid_model"),
            (lambda p: (p / "model.py").write_text("x"), "invalid_model"),
            (lambda p: (p / "pytorch_model.bin").write_text("x"), "invalid_model"),
            (lambda p: (p / "more").mkdir(), "invalid_model"),
            (lambda p: (p / "config.json").chmod(0o700), "invalid_model"),
            (lambda p: os.link(p / "config.json", self.data / f"{p.name}.link"), "invalid_model"),
            (link, "invalid_model"),
        )):  # fmt: skip
            with self.subTest(number):
                change(base(self.models.root, f"M{number}"))
                await self.refused(code, f"M{number}")
        (self.models.root / "Linked").symlink_to(self.models.root / "M0")
        await self.refused("invalid_model", "Linked")

    async def test_a_used_folder_that_no_longer_fits_was_changed(self):
        path = base(self.models.root)
        await self.models.pin("Tiny-1")
        (path / "model.py").write_text("x")
        await self.refused("model_changed")
        (path / "model.py").unlink()
        (path / "config.json").unlink()
        await self.refused("model_changed")

    async def test_two_first_uses_read_it_once(self):
        base(self.models.root)
        real, reads = Models._hash, []

        def slow(models, *args):
            reads.append(1)
            time.sleep(0.2)
            return real(models, *args)

        with patch.object(Models, "_hash", slow):
            one, two = await asyncio.gather(self.models.pin("Tiny-1"), self.models.pin("Tiny-1"))
        self.assertEqual((one, reads), (two, [1]))

    async def test_a_file_that_goes_while_it_is_read(self):
        path = base(self.models.root)
        real = Models._hash

        def gone(models, *args):
            (path / "m.safetensors").unlink()
            return real(models, *args)

        with patch.object(Models, "_hash", gone):
            await self.refused("model_changed")

    async def test_what_the_writers_are_told(self):
        base(self.models.root)
        base(self.models.root, "Broken", "soon")
        found = self.models.available()
        self.assertEqual([(m["name"], m["stored_in_4bit"]) for m in found], [("Tiny-1", False)])
        self.assertIn("Tiny-1", agents.card({"torch": "1"}, found))


class Fake:
    """Readings as the helper would print them."""

    def __init__(self, case, lines, last=""):
        script = "import sys,time\n" + "".join(
            f"print({json.dumps(json.dumps(line))}, flush=True); time.sleep({wait})\n"
            for line, wait in lines) + last  # fmt: skip
        path = Path(case.home, "watch.py")
        path.write_text(script)
        patched = patch.object(gpu, "SCRIPT", path)
        patched.start()
        case.addCleanup(patched.stop)


class WatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = folder.name
        self.config = Config(host="pi.example.ts.net", home=Path(folder.name))

    async def watching(self, *lines, last="time.sleep(60)", unit="no such unit"):
        Fake(self, lines, last)
        watch = gpu.Watch(self.config, unit)
        self.addAsyncCleanup(watch.close)
        await watch.start()
        return watch

    def line(self, used=462 << 20, pids=(), card="GPU-1"):
        return {"card": card, "free": (16311 << 20) - used, "used": used, "pids": list(pids)}

    async def refused(self, code, *lines, **more):
        watch = await self.watching(*lines, **more)
        with self.assertRaises(DataError) as caught:
            await watch.free()
        self.assertEqual(caught.exception.code, code)

    async def test_before_a_job(self):
        await self.refused("gpu_busy", (self.line(pids=[os.getpid()]), 0))
        await self.refused("gpu_busy", (self.line(used=3000 << 20), 0))
        await self.refused("gpu_unavailable", last="sys.exit(1)")
        with patch.object(gpu, "FIRST", 0.5):
            await self.refused("gpu_unavailable")
        watch = await self.watching((self.line(pids=[2**22 + 1]), 0))  # already ended
        await watch.free()
        self.assertEqual((watch.idle, watch.peak_mib), (462 << 20, None))

    async def test_during_a_job(self):
        unit = Path("/proc/self/cgroup").read_text().strip().rsplit("/", 1)[1]
        me = os.getpid()
        watch = await self.watching(
            (self.line(), 0.3), (self.line((462 << 20) + gpu.MEMORY, [me]), 0.5),
            (self.line((462 << 20) + gpu.MEMORY + 1, [me]), 0.5), (self.line(), 0), unit=unit,
        )  # fmt: skip
        await watch.free()
        await watch.next(5)
        self.assertIsNone(watch.check())  # exactly the limit is allowed
        await watch.next(5)
        self.assertEqual(watch.check(), "resource_limit")
        self.assertEqual((watch.own, watch.peak_mib), ({me}, (14 << 10) + 1))
        await watch.left()

    async def test_ended_processes_are_waited_for(self):
        ended = 2**22 + 1  # never seen alive, as after a very short job
        watch = await self.watching((self.line(), 0.2), (self.line(pids=[ended]), 0.4), (self.line(5000 << 20, [1]), 0))
        await watch.free()
        await watch.left()
        self.assertEqual((watch.latest["pids"], watch.reason, watch.peak_mib), ([1], None, None))

    async def test_another_card_and_a_stuck_helper(self):
        watch = await self.watching((self.line(), 0.2), (self.line(card="GPU-2"), 0))
        await watch.free()
        await watch.reader
        for part in (lambda: asyncio.to_thread(watch.check), watch.left):
            with self.assertRaises(DataError) as caught:
                await part()
            self.assertEqual(caught.exception.code, "gpu_unavailable")

        async def never():
            await asyncio.sleep(60)

        with (patch.object(gpu, "LATE", 0.1), patch.object(watch.process, "wait", never),
              self.assertLogs("ai_hub", "ERROR")):  # fmt: skip
            async with asyncio.timeout(2):
                await watch.close()

    async def test_someone_else_and_lost_readings(self):
        watch = await self.watching((self.line(), 0.2), (self.line(pids=[1]), 0))
        await watch.free()
        await watch.next(5)
        self.assertEqual(watch.check(), "gpu_busy")
        with patch.object(gpu, "LATE", 0.1):
            await asyncio.sleep(0.2)
            with self.assertRaises(SandboxError):
                watch.check()
            watch.own = {1}
            watch.at = time.monotonic()
            with self.assertRaises(SandboxError):
                await watch.left()
        watch = await self.watching((self.line(), 0), last="sys.exit(1)")
        await watch.free()
        await watch.reader
        with self.assertRaises(DataError) as caught:
            watch.check()
        self.assertEqual(caught.exception.code, "gpu_unavailable")


class Card7:
    """A card that is there and free, unless the test says otherwise."""

    def equip(self):
        self.gone, self.taken, self.looks = False, 0, 0

        async def ready(config):
            self.looks += 1
            if self.gone:
                raise gpu.trouble("gpu_unavailable")
            if self.taken:
                self.taken -= 1
                raise gpu.trouble("gpu_busy")

        for target, name, value in (
            (gpu, "missing", lambda config: self.gone), (gpu, "ready", ready), (training, "BUSY", 0.2),
        ):  # fmt: skip
            patched = patch.object(target, name, value)
            patched.start()
            self.addCleanup(patched.stop)


class RunTest(Card7, TrainingCase):
    async def asyncSetUp(self):
        self.equip()
        await super().asyncSetUp()

    async def test_a_run_with_a_base_model(self):
        base(self.config.data / "models")
        project_id = await self.ready(config=TUNED)

        async def peak(result):
            result.peak_vram_mib = 9000 + len(self.calls)

        self.acts = {"train": peak, "score": peak}
        run_id = await self.started(project_id)
        doc = await self.until(run_id, "completed")
        self.assertEqual((doc["device"], doc["base_model"], doc["released"]), ("cuda", "Tiny-1", "2025-04-28"))
        self.assertEqual((len(doc["model_id"]), doc["peak_vram_mib"]), (64, 9002))
        self.assertEqual(self.card.base, self.config.data / "models/Tiny-1")
        self.assertNotIn("_look", doc)
        _, listed = await self.get(f"/api/projects/{project_id}/runs")
        self.assertEqual((listed["device"], listed["base_model"]), ("cuda", "Tiny-1"))
        self.assertEqual((listed["runs"][0]["device"], listed["runs"][0]["base_model"]), ("cuda", "Tiny-1"))
        saved = self.hub.store.runs.load(run_id)["_comparison"]
        today = await self.hub.training.today(project_id)
        self.assertEqual(saved, today["comparison"])
        self.assertTrue(saved.endswith(f" cuda {doc['model_id']}"))
        # The final month is scored with the same bytes or not at all.
        (self.config.data / "models/Tiny-1/config.json").write_text("{}")
        body = {"action_id": "0" * 8 + "-0000-4000-8000-" + "0" * 12, "version": doc["version"]}
        status, found = await self.call("POST", f"/api/runs/{run_id}/final", json=body)
        self.assertEqual((status, found["error"]["code"]), (409, "model_changed"))

    async def test_a_cpu_run_reads_as_before(self):
        project_id = await self.ready()
        doc = await self.until(await self.started(project_id), "completed")
        self.assertEqual((doc["device"], doc["base_model"], doc["model_id"], doc["peak_vram_mib"], self.card),
                         ("cpu", None, None, None, None))  # fmt: skip
        self.assertEqual(self.looks, 0)
        self.assertNotIn("cuda", self.hub.store.runs.load(doc["run_id"])["_comparison"])

    async def test_requests_that_are_refused(self):
        project_id = await self.ready(config=TUNED)
        for prepare, code in (
            (lambda: None, "model_missing"),
            (lambda: base(self.config.data / "models", released="soon"), "invalid_model"),
            (lambda: setattr(self, "gone", True), "gpu_unavailable"),
        ):  # fmt: skip
            prepare()
            status, found = await self.train(project_id)
            self.assertEqual((status, found["error"]["code"]), (409, code))
        _, listed = await self.get(f"/api/projects/{project_id}/runs")
        self.assertEqual((listed["ready"], listed["runs"]), (True, []))

    async def test_a_base_from_after_the_validation_month_began(self):
        base(self.config.data / "models", released="2026-11-01")
        doc = await self.until(await self.started(await self.ready(config=TUNED)), "failed")
        self.assertEqual((doc["error"]["code"], self.calls), ("invalid_model", []))
        self.assertNotIn("2026", doc["error"]["message"])

    async def test_a_base_changed_during_training_spoils_the_run(self):
        path = base(self.config.data / "models")

        async def change(result):
            (path / "m.safetensors").write_text("other")

        self.acts["train"] = change
        doc = await self.until(await self.started(await self.ready(config=TUNED)), "failed")
        self.assertEqual((doc["error"]["code"], doc["weights"]), ("model_changed", None))
        self.assertEqual(list((self.config.data / "weights").iterdir()), [])

    async def test_a_changed_base_is_to_blame_for_the_failure_it_causes(self):
        path = base(self.config.data / "models")

        async def spoil(result):
            (path / "m.safetensors").write_text("other")
            result.code = "training_failed"

        self.acts["train"] = spoil
        doc = await self.until(await self.started(await self.ready(config=TUNED)), "failed")
        self.assertEqual(doc["error"]["code"], "model_changed")

    async def test_a_busy_card_keeps_the_run_in_the_queue(self):
        self.taken = 10**9
        project_id = await self.ready(config=GPU)
        run_id = await self.started(project_id)
        await asyncio.sleep(0.7)
        doc = await self.run_doc(run_id)
        self.assertEqual((doc["status"], doc["started_at"], doc["error"]), ("queued", None, None))
        self.assertGreater(self.looks, 1)
        self.taken = 0
        self.assertEqual((await self.until(run_id, "completed"))["validation"], 0.25)

    async def test_a_busy_card_and_stop(self):
        self.taken = 10**9
        run_id = await self.started(await self.ready(config=GPU))
        await asyncio.sleep(0.3)
        status, _ = await self.stop(run_id)
        self.assertEqual((status, (await self.run_doc(run_id))["status"]), (202, "stopped"))


class AutomateTest(Card7, AutoCase):
    async def asyncSetUp(self):
        self.equip()
        await super().asyncSetUp()

    async def test_the_loop_on_the_card(self):
        base(self.config.data / "models")
        project_id = await self.trainable(config=TUNED)
        self.scores = [0.5, 0.9]
        await self.on(project_id)
        _, second = await self.cycles(project_id, 2)
        self.assertEqual((second["comparison"], self.card.base.name), ("better", "Tiny-1"))
        await self.off(project_id)
        self.assertIn('"base_model": "Tiny-1"', self.prompts("plan")[0].split("earlier cycles")[1][:3000])
        self.assertIn("Training on the graphics card", self.prompts("compute")[0])

    async def test_another_device_or_base_is_refused_and_a_new_one_gets_a_baseline(self):
        base(self.config.data / "models")
        project_id = await self.trainable(config=GPU)
        check = self.hub.training.check
        folder = self.config.data / "candidate"
        folder.mkdir()
        (folder / "train.py").write_text("")
        for config in (CONFIG, TUNED):
            (folder / "training.json").write_text(json.dumps(config))
            found = await check(project_id, folder, GPU)
            self.assertEqual((found["reason"], self.checked), ("test_failed", 0))
        (folder / "training.json").write_text(json.dumps(CONFIG | {"device": "cpu", "base_model": None}))
        self.assertIsNone(await check(project_id, folder, CONFIG))  # the same in other words
        before = await self.hub.training.today(project_id)
        self.commit(config=TUNED)
        after = await self.hub.training.today(project_id)
        self.assertNotEqual(before["comparison"], after["comparison"])

    async def test_a_card_taken_by_something_else_is_waited_for(self):
        project_id = await self.trainable(config=GPU)
        self.checks = [gpu.trouble("gpu_busy"), "gpu_busy", None]
        busy = []

        async def taken(result):
            if len(busy) < 2:
                busy.append(1)
                raise gpu.trouble("gpu_busy")

        self.acts["train"] = taken
        await self.on(project_id)
        first, second = await self.cycles(project_id, 2)
        self.assertEqual((first["outcome"], second["outcome"]), ("baseline", "kept"))
        self.assertEqual((len(busy), self.checked), (2, 3))
        self.assertEqual(second["calls"], {"gpt": 2, "gemini": 2, "claude": 1})

    async def test_a_card_that_fails_pauses_without_an_undo(self):
        project_id = await self.trainable(config=GPU)

        async def lost(result):
            raise gpu.trouble("gpu_unavailable")

        self.acts["train"] = lost
        await self.on(project_id)
        found = await self.paused(project_id, "gpu_unavailable")
        self.assertEqual((found["current"]["phase"], found["cycles"]), ("baseline", []))
        self.acts = {}
        await self.press(project_id, "resume")
        await self.cycles(project_id, 1)
        self.checks = [gpu.trouble("gpu_unavailable"), None]
        found = await self.paused(project_id, "gpu_unavailable")
        self.acts["train"] = lost
        await self.press(project_id, "resume")
        found = await self.when(project_id, lambda f: f["setting"]["pauses"] and f["current"]["phase"] == "train")
        self.assertIsNone(found["current"]["undo_task_id"])
        self.acts = {}
        await self.press(project_id, "resume")
        self.assertEqual((await self.cycles(project_id, 2))[1]["outcome"], "kept")

    async def test_every_refusal_at_the_start_of_training_pauses(self):
        project_id = await self.trainable(config=GPU)
        for code in ("gpu_unavailable", "model_missing", "invalid_model", "model_changed"):
            with patch.object(self.hub.training, "train", side_effect=Rejected(code)):
                await (self.press(project_id, "resume") if self.hub.store.cycles.setting()["project_id"]
                       else self.on(project_id))  # fmt: skip
                found = await self.paused(project_id, code)
            self.assertEqual(found["setting"]["pauses"][0]["message"], training.MESSAGES[code])

    async def test_a_quota_pause_does_not_hold_up_a_busy_card_again(self):
        project_id = await self.trainable(config=GPU)

        async def taken(result):
            self.acts["train"] = nothing
            self.hub.automate.hold("weekly_cap", "gpt", None, "2999-01-01T00:00:00Z")
            raise gpu.trouble("gpu_busy")

        async def nothing(result):
            pass

        await self.on(project_id)
        await self.cycles(project_id, 1)
        self.acts["train"] = taken
        _, second = await self.cycles(project_id, 2)
        self.assertEqual(second["outcome"], "kept")
        self.assertEqual(self.hub.store.cycles.setting()["pauses"][0]["code"], "weekly_cap")

    async def test_off_while_the_check_waits_for_the_card(self):
        project_id = await self.trainable(config=GPU)
        self.checks = ["gpu_busy"]
        await self.on(project_id)
        for _ in range(500):
            if self.checked > 1:
                break
            await asyncio.sleep(0.02)
        found = await self.off(project_id)
        task = await self.task(found["cycles"][0]["task_id"])
        self.assertEqual((found["cycles"][0]["outcome"], task["status"], task["automatic"]),
                         ("handed_off", "paused", False))  # fmt: skip
        checked = self.checked
        await asyncio.sleep(0.5)
        self.assertEqual(self.checked, checked)


@unittest.skipIf(gpu.missing(Config(host="pi.example.ts.net", gpu_venv=VENV)), "no graphics card")
class RealCardTest(TrainBoxCase):
    def setUp(self):
        super().setUp()
        self.config.gpu_venv = VENV

    async def on_card(self, box=None, card=None, call="train"):
        result, box = Result(), box or self.box
        given = [self.source, {"train": self.data["train"]}, {"seed": 1}]
        if call == "check":
            await box.check(*given, self.staging, result, card or Card())
        else:
            await box.train(*given, self.staging, result, lambda *p: self.points.append(p), None, card or Card())
        return result

    def program(self, body):
        (self.source / "train.py").write_text(
            "import os, time, torch\n"
            "def train(settings, data, report, weights, device='cpu', base_model=None):\n"
            + "".join(f"    {line}\n" for line in body.strip().splitlines())
            + "    torch.save({'w': w.detach().cpu()}, weights)\n"
            "def score(settings, data, weights, eval_start, device='cpu', base_model=None):\n"
            "    w = torch.load(weights, map_location='cpu', weights_only=True)['w'].to(device)\n"
            "    return w.sum().item()\n"
        )

    async def card_is_free(self):
        await gpu.ready(self.config)

    async def soon_free(self):
        """Without the watch of a job nobody waits until the driver has let go."""
        for _ in range(20):
            try:
                return await self.card_is_free()
            except DataError:
                await asyncio.sleep(0.2)
        self.fail("not free")

    async def test_train_reload_and_score_on_the_card(self):
        model = base(self.home / "models")
        self.program("""
w = torch.zeros(1000, device=device, requires_grad=True)
opt = torch.optim.SGD([w], 0.1)
for step in range(1, 101):
    loss = ((w - 1) ** 2).sum(); opt.zero_grad(); loss.backward(); opt.step(); report(step, loss.item())
print(device, sorted(os.listdir(base_model)), sorted(p for p in os.listdir('/dev') if 'nv' in p), sorted(os.listdir('/sys/module')))
try: open(base_model / 'config.json', 'a')
except OSError as e: print('read-only', e.errno)
print(open('/proc/self/oom_score_adj').read().strip(), os.path.exists('/home'), os.environ['HF_HUB_OFFLINE'])
time.sleep(2.5)""")
        result = await self.on_card(card=Card(model))
        self.assertIsNone(result.code, result.output)
        self.assertIn("['nvidia', 'nvidia_uvm']\n", result.output)
        for said in ("cuda:0 ['config.json', 'm.safetensors', 'released.txt'] ['nvidia-uvm', 'nvidia0', 'nvidiactl']",
                     "read-only 30", "1000 False 1"):  # fmt: skip
            self.assertIn(said, result.output)
        self.assertEqual(len(self.points), 100)
        self.assertGreater(result.peak_vram_mib, 50)
        scored = Result()
        await self.box.score(self.source, {}, {"seed": 1}, None, self.staging, scored, Card(model))
        self.assertAlmostEqual(scored.score, 1000, 1)
        await self.card_is_free()

    async def test_limits_failures_and_the_check(self):
        for body, code in (
            ("w = [torch.zeros(1 << 28, device=device) for _ in range(20)]", "resource_limit"),
            ("w = torch.zeros(1 << 28, device=device); time.sleep(20)", "resource_limit"),
            ("w = torch.zeros(1, device=device); raise ValueError('mine')", "training_failed"),
        ):  # fmt: skip
            with self.subTest(body), patch.object(gpu, "MEMORY", 1000 << 20 if "sleep" in body else gpu.MEMORY):
                self.program(body)
                self.assertEqual((await self.on_card()).code, code)
        self.program("report(1, torch.ones(1, device=device).item()); w = 1; time.sleep(60)")
        self.assertIsNone((await self.on_card(CheckBox(self.config), call="check")).code)
        await self.card_is_free()

    async def test_a_reading_just_before_the_first_loss_counts(self):
        self.program("w = torch.zeros(1 << 28, device=device); time.sleep(1.2); report(1, 1.0); time.sleep(60)")
        box = CheckBox(self.config)
        box.interval = 50  # so that only the end of the job looks at the readings
        with patch.object(gpu, "MEMORY", 500 << 20):
            self.assertEqual((await self.on_card(box, call="check")).code, "resource_limit")

    async def test_a_helper_that_ends_during_a_job(self):
        self.program("print('kept', flush=True); report(1, 1.0); w = torch.zeros(9, device=device); time.sleep(60)")
        real, results = gpu.Watch.free, []

        async def free(watch):
            await real(watch)
            asyncio.get_running_loop().call_later(6, watch.process.kill)

        given = Result()
        with patch.object(gpu.Watch, "free", free), self.assertRaises(DataError) as caught:
            await self.box.train(self.source, {"train": self.data["train"]}, {"seed": 1}, self.staging, given,
                                 lambda *p: results.append(p), None, Card())  # fmt: skip
        self.assertEqual((caught.exception.code, "kept" in given.output), ("gpu_unavailable", True))
        await self.soon_free()

    async def test_a_failure_with_a_lost_card_is_not_the_projects(self):
        self.program("raise ValueError")
        with patch.object(type(self.box), "_works", return_value=False):
            with self.assertRaises(DataError) as caught:
                await self.on_card()
        self.assertEqual(caught.exception.code, "gpu_unavailable")

    async def test_a_stop_frees_the_card_and_a_foreign_program_is_left_alone(self):
        self.program("w = torch.zeros(1 << 28, device=device); report(1, 1.0); time.sleep(60)")
        job = asyncio.create_task(self.on_card())
        while not self.points:
            await asyncio.sleep(0.1)
            self.assertFalse(job.done(), job)
        await asyncio.sleep(1)
        job.cancel()
        await asyncio.wait({job})
        self.assertTrue(job.cancelled())
        await self.card_is_free()
        other = subprocess.Popen(
            [VENV / "bin/python", "-c", "import torch,time; x=torch.zeros(9,device='cuda'); print(1,flush=True); time.sleep(60)"],
            stdout=subprocess.PIPE)  # fmt: skip
        try:
            await asyncio.to_thread(other.stdout.readline)
            with self.assertRaises(DataError) as caught:
                await self.on_card()
            self.assertEqual(caught.exception.code, "gpu_busy")
            self.assertIsNone(other.poll())
        finally:
            other.kill()
            other.wait()
            other.stdout.close()
        await self.soon_free()


if __name__ == "__main__":
    unittest.main()
