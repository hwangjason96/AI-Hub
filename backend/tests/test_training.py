import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import unittest
from unittest.mock import patch

from ai_hub import agents, datasets, training
from ai_hub.gitwork import MAIN
from ai_hub.runs import TERMINAL, sample
from ai_hub.testbox import SandboxError
from ai_hub.training import read_config

from .base import new_id
from .test_datasets import days, table
from .test_projects import ProjectCase
from .test_workflow import TaskCase, files

CONFIG = {"data": "dated_csv", "settings": {"seed": 7, "steps": 3}}
SYNTHETIC = {"data": "synthetic", "settings": {"seed": 7}}
WEIGHTS = b"final weights"
CODE = '''
import csv, json

def rows(folder):
    return [r for f in sorted(folder.glob("*.csv")) for r in csv.DictReader(f.open(newline=""))]

def train(settings, data, report, weights):
    found = rows(data / "train")
    mean = sum(float(r["close"]) for r in found) / len(found)
    for step in range(1, settings["steps"] + 1):
        report(step, 1 / step)
    print("rows", len(found), "last", max(r["date"] for r in found))
    weights.write_text(json.dumps(mean))

def score(settings, data, weights, eval_start):
    mean = json.loads(weights.read_text())
    folders = sorted(f.name for f in data.iterdir())
    found = [r for f in folders for r in rows(data / f) if r["date"] >= eval_start]
    return len(folders) * 1000 + len(found) + mean
'''


class Boxed:
    """Stands in for the sandbox: what each phase does is set by the test."""

    def __init__(self, case):
        self.case = case

    async def __call__(self, name, *args):
        self.case.calls.append(name)
        act = self.case.acts.get(name)
        if act:
            await act(*args)

    async def train(self, source, data, settings, staging, result, report, tick, card=None):
        self.case.card = card
        self.case.seen = (sorted(data), settings, (source / "train.py").read_text())
        for step, loss in self.case.losses:
            report(step, loss)
        tick()
        result.output, result.truncated = "said", False
        await self("train", result)
        staging.write_bytes(WEIGHTS)
        result.bytes, result.sha256 = len(WEIGHTS), hashlib.sha256(WEIGHTS).hexdigest()

    async def score(self, source, data, settings, eval_start, weights, result, card=None):
        self.case.seen = (sorted(data), eval_start, weights.read_bytes())
        result.score = 0.25
        await self("score", result)


class TrainingCase(ProjectCase):
    trains = True
    real_box = False

    async def asyncSetUp(self):
        self.calls, self.acts, self.losses = [], {}, [(1, 2.0), (2, 1.0)]
        clock = patch.object(datasets, "today", lambda: "2026-12-31")
        clock.start()
        self.addCleanup(clock.stop)
        await super().asyncSetUp()

    async def boot(self):
        await super().boot()
        if not self.real_box:
            box = Boxed(self)
            self.hub.training.box.train, self.hub.training.box.score = box.train, box.score

    def commit(self, name="Digits", config=CONFIG, code=CODE, **more):
        repo = self.networks / name
        wanted = {"training.json": config, "train.py": code, **more}
        for path in [path for path, text in wanted.items() if text is None]:
            if (repo / path).is_file():
                (repo / path).unlink()
            if (repo / path).parent != repo:
                (repo / path).parent.rmdir()
            del wanted[path]
        for path, text in wanted.items():
            text = text if isinstance(text, (str, bytes)) else json.dumps(text)
            (repo / path).parent.mkdir(exist_ok=True)
            (repo / path).write_bytes(text if isinstance(text, bytes) else text.encode())
        self.git(name, "add", "-A")
        self.git(name, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
        return self.git(name, "rev-parse", "main").stdout.strip()

    def supply(self, project_id, dates=None, name="SPY.csv", value=1.0):
        folder = self.config.data / "datasets" / project_id
        (folder / name).write_text(table(dates or days("2026-09-01", 121), value))

    async def ready(self, name="Digits", config=CONFIG, **kwargs):
        """A merged project with data. Its unused build is cancelled."""
        project = await self.made(name)
        project_id, task = project["project_id"], project["current_task"]
        await self.call("POST", f"/api/tasks/{task['task_id']}/actions", json={
            "action_id": new_id(), "version": task["version"], "action": "cancel"})  # fmt: skip
        self.head = self.commit(name, config, **kwargs)
        self.supply(project_id)
        return project_id

    async def train(self, project_id, run_id=None):
        return await self.call(
            "POST", f"/api/projects/{project_id}/runs", json={"run_id": run_id or new_id()}
        )

    async def started(self, project_id):
        status, receipt = await self.train(project_id)
        self.assertEqual((status, receipt["version"]), (202, 1), receipt)
        return receipt["run_id"]

    async def run_doc(self, run_id):
        status, doc = await self.get(f"/api/runs/{run_id}")
        self.assertEqual(status, 200, doc)
        return doc

    async def until(self, run_id, *wanted, final=False):
        for _ in range(3000):
            doc = await self.run_doc(run_id)
            status = (doc["final"] or {}).get("status") if final else doc["status"]
            if status in wanted:
                return doc
            if status in TERMINAL:
                break
            await asyncio.sleep(0.01)
        self.fail(f"{status} {doc['error']} {doc['output']}, not {wanted}")

    async def stop(self, run_id, target="training", action_id=None):
        body = {"action_id": action_id or new_id(), "target": target}
        return await self.call("POST", f"/api/runs/{run_id}/stop", json=body)

    async def final(self, doc, action_id=None, version=None):
        body = {"action_id": action_id or new_id(), "version": version or doc["version"]}
        return await self.call("POST", f"/api/runs/{doc['run_id']}/final", json=body)

    async def runs(self, project_id, query=""):
        return await self.get(f"/api/projects/{project_id}/runs{query}")

    async def hang(self, *_):
        await asyncio.sleep(60)

    def assertTidy(self, *weights):
        self.assertEqual(list(self.config.data.glob("training-*")), [])
        self.assertEqual(sorted(os.listdir(self.config.data / "weights")), sorted(weights))


class RealRunTest(TrainingCase):
    real_box = True

    async def test_train_reopen_and_score_the_final_month(self):
        project_id = await self.ready()
        status, listed = await self.runs(project_id)
        self.assertEqual((status, listed), (200, {"ready": True, "reason": None, "active": None, "device": "cpu", "base_model": None,
                                                  "runs": [], "next": None}))  # fmt: skip
        run_id = await self.started(project_id)
        doc = await self.until(run_id, "completed")
        self.assertEqual(doc["split"], {"validation_start": "2026-11-01",
                                        "final_start": "2026-12-01", "end": "2027-01-01"})  # fmt: skip
        self.assertEqual([p["step"] for p in doc["metrics"]], [1, 2, 3])
        self.assertEqual((doc["metrics_count"], doc["attempt"], doc["device"]), (3, 1, "cpu"))
        self.assertEqual((doc["output"], doc["truncated"]), ("rows 61 last 2026-10-31\n", False))
        self.assertEqual(doc["validation"], 2031)  # two folders, November's 30 rows, mean 1
        self.assertEqual((doc["head"], doc["config"]), (self.head, CONFIG))
        self.assertEqual(doc["score"], {"metric": "accuracy", "direction": "higher", "margin": 0.5})
        self.assertEqual((doc["final"], doc["prior_finals"], doc["actions"]), (None, 0, ["final"]))
        self.assertEqual(doc["weights"], {
            "bytes": 3, "sha256": hashlib.sha256(b"1.0").hexdigest()})  # fmt: skip
        self.assertEqual(set(doc), {
            "run_id", "project_id", "version", "created_at", "updated_at", "started_at",
            "finished_at", "status", "head", "config", "score", "device", "split", "data_id",
            "attempt", "metrics", "metrics_count", "output", "truncated", "weights", "validation",
            "final", "prior_finals", "error", "actions", "cycle_id", "base_model",
            "model_id", "released", "peak_vram_mib"})  # fmt: skip

        # Neither a later merge, nor new data, nor a restart changes what the run is scored on.
        self.commit(code="def score(*_): return -1\n")
        self.supply(project_id, days("2026-10-01", 91), value=9.0)
        await self.restart()
        self.assertEqual(await self.run_doc(run_id), doc)
        status, receipt = await self.final(doc)
        self.assertEqual((status, receipt), (202, {"run_id": run_id, "version": doc["version"] + 1}))
        after = await self.until(run_id, "completed", final=True)
        self.assertEqual(after["final"]["value"], 3031)  # three folders, December's 30 rows
        self.assertEqual(after["actions"], [])
        for field in ("status", "metrics", "validation", "weights", "data_id", "finished_at"):
            self.assertEqual(after[field], doc[field])
        self.assertTidy(run_id)

    async def test_synthetic(self):
        code = '''
def train(settings, data, report, weights):
    assert not list(data.iterdir())
    report(1, 0.5)
    weights.write_text("w")
def score(settings, data, weights, eval_start):
    assert eval_start is None and not list(data.iterdir())
    return 4
'''
        project_id = await self.ready(config=SYNTHETIC, code=code)
        doc = await self.until(await self.started(project_id), "completed")
        self.assertEqual((doc["validation"], doc["split"], doc["data_id"]), (4.0, None, None))
        self.assertEqual(doc["actions"], [])
        self.assertError(await self.final(doc), 409, "action_not_allowed")


class RunTest(TrainingCase):
    async def test_what_each_phase_is_given(self):
        project_id = await self.ready()
        seen = []

        async def note(_):
            seen.append(self.seen)

        self.acts = {"train": note, "score": note}
        doc = await self.until(await self.started(project_id), "completed")
        await self.final(doc)
        doc = await self.until(doc["run_id"], "completed", final=True)
        self.assertEqual(seen, [
            (["train"], CONFIG["settings"], CODE),
            (["train", "validation"], "2026-11-01", WEIGHTS),
            (["final", "train", "validation"], "2026-12-01", WEIGHTS)])  # fmt: skip
        self.assertEqual(doc["metrics"], [{"step": 1, "loss": 2.0}, {"step": 2, "loss": 1.0}])

    async def test_failures_end_the_run(self):
        project_id = await self.ready()

        def code(name):
            async def act(result):
                result.code = name

            return act

        async def broken(_):
            raise SandboxError("x")

        async def surprise(_):
            raise KeyError("secret")

        for phase, act, want in (
            ("train", code("invalid_metrics"), "invalid_metrics"), ("train", broken, "sandbox_error"),
            ("train", surprise, "internal_error"), ("score", code("invalid_score"), "invalid_score"),
            ("score", code("timeout"), "timeout"),
        ):  # fmt: skip
            with self.subTest(phase=phase, want=want):
                self.acts = {phase: act}
                doc = await self.until(await self.started(project_id), "failed")
                self.assertEqual(doc["error"], {"code": want, "message": training.MESSAGES[want]})
                self.assertEqual(doc["output"], "said")
                self.assertEqual((doc["metrics_count"], doc["validation"]), (2, None))
                self.assertEqual(doc["weights"] is None, phase == "train")
                self.assertEqual(list(self.config.data.glob("weights/.*")), [])
                self.assertEqual(doc["actions"], [])
        self.acts = {}
        doc = await self.until(await self.started(project_id), "completed")
        self.acts = {"score": code("scoring_failed")}
        await self.final(doc)
        after = await self.until(doc["run_id"], "failed", final=True)
        self.assertEqual((after["status"], after["error"], after["actions"]), ("completed", None, []))
        self.assertEqual(after["final"]["error"]["code"], "scoring_failed")
        (self.config.data / "datasets" / project_id / "SPY.csv").unlink()
        doc = await self.until(await self.started(project_id), "failed")
        self.assertEqual((doc["error"]["code"], doc["attempt"]), ("data_missing", 0))
        self.assertNotIn(str(self.home), doc["error"]["message"])

    async def test_weights_and_data_must_be_unchanged(self):
        project_id = await self.ready()
        for name, want in (("weights", "invalid_weights"), ("snapshots", "data_changed")):
            with self.subTest(name):
                doc = await self.until(await self.started(project_id), "completed")
                path = self.config.data / name / (
                    doc["run_id"] if name == "weights" else f"{doc['data_id']}/final/SPY.csv")  # fmt: skip
                path.write_text("changed")
                await self.final(doc)
                after = await self.until(doc["run_id"], "failed", final=True)
                self.assertEqual(after["final"]["error"]["code"], want)

    async def test_the_pinned_commit_must_still_be_there(self):
        project_id = await self.ready()
        self.acts = {"train": self.hang}
        first = await self.started(await self.ready("Other"))
        run_id = await self.started(project_id)
        (self.networks / "Digits").rename(self.networks / "away")
        await self.until(first, "training")
        await self.stop(first)
        self.assertEqual((await self.until(run_id, "failed"))["error"]["code"], "repo_changed")

    async def test_finals_count_for_every_run_of_the_same_month(self):
        project_id = await self.ready()
        first, second = [
            await self.until(await self.started(project_id), "completed") for _ in range(2)
        ]
        await self.final(second)  # not in the order they were made
        second = await self.until(second["run_id"], "completed", final=True)
        changed = await self.run_doc(first["run_id"])
        self.assertEqual((changed["prior_finals"], second["prior_finals"]), (1, 0))
        self.assertEqual(changed["version"], first["version"] + 1)
        self.assertError(await self.final(first), 409, "stale_run")
        self.supply(project_id, days("2026-08-01", 91))  # October is the final month now
        third = await self.until(await self.started(project_id), "completed")
        self.assertEqual((third["split"]["final_start"], third["prior_finals"]), ("2026-10-01", 0))
        await self.final(changed)
        await self.until(first["run_id"], "completed", final=True)
        self.assertEqual((await self.run_doc(second["run_id"]))["prior_finals"], 1)
        self.assertEqual((await self.run_doc(third["run_id"]))["version"], third["version"])

    async def test_jobs_run_one_at_a_time_in_order(self):
        going, most = [], []
        release = asyncio.Event()

        async def note(_):
            going.append(1)
            most.append(len(going))
            await release.wait()
            going.pop()

        projects = [await self.ready(f"net{n}") for n in range(3)]
        done = await self.until(await self.started(projects[0]), "completed")
        self.acts = {"train": note, "score": note}
        second = await self.started(projects[1])
        await self.until(second, "training")
        await self.final(done)
        third = await self.started(projects[2])
        self.assertEqual((await self.run_doc(third))["status"], "queued")
        release.set()
        await self.until(third, "completed")
        ends = [
            (await self.run_doc(second))["finished_at"],
            (await self.run_doc(done["run_id"]))["final"]["finished_at"],
            (await self.run_doc(third))["finished_at"],
        ]
        self.assertEqual(ends, sorted(ends))
        self.assertEqual(max(most), 1)

    async def test_long_series_are_sampled(self):
        self.losses = [(n, float(n % 7)) for n in range(1, 5001)]
        self.losses[1234] = (1235, 99.0)
        self.losses[3210] = (3211, -5.0)
        doc = await self.until(await self.started(await self.ready()), "completed")
        self.assertEqual(doc["metrics_count"], 5000)
        steps = [p["step"] for p in doc["metrics"]]
        self.assertLessEqual(len(steps), 1000)
        self.assertEqual((steps[0], steps[-1], steps), (1, 5000, sorted(set(steps))))
        self.assertTrue({1235, 3211} <= set(steps))
        flat = [{"step": n, "loss": 1.0} for n in range(1, 1002)]
        self.assertEqual([p["step"] for p in sample(flat)][:3], [1, 2, 4])
        self.assertEqual(sample(flat[:1000]), flat[:1000])


class StopTest(TrainingCase):
    async def test_stop_in_every_state(self):
        project_id = await self.ready()
        other = await self.ready("Other")
        self.acts = {"train": self.hang}
        first, queued = await self.started(project_id), await self.started(other)
        doc = await self.until(first, "training")
        while not doc["metrics_count"]:
            doc = await self.run_doc(first)
        status, receipt = await self.stop(queued)
        self.assertEqual((status, receipt), (202, {"run_id": queued, "version": 2}))
        self.assertEqual((await self.run_doc(queued))["status"], "stopped")
        action = new_id()
        status, receipt = await self.stop(first, action_id=action)
        self.assertEqual(status, 202)
        doc = await self.until(first, "stopped")
        self.assertEqual((doc["metrics_count"], doc["output"], doc["weights"], doc["error"]),
                         (2, "said", None, None))  # fmt: skip
        self.assertIsNotNone(doc["finished_at"])
        self.assertEqual(await self.stop(first, action_id=action), (200, receipt))
        self.assertError(await self.stop(first), 409, "action_not_allowed")
        self.assertTidy()

        self.acts = {"score": self.hang}
        validating = await self.started(project_id)
        await self.until(validating, "validating")
        await self.stop(validating)
        doc = await self.until(validating, "stopped")
        self.assertEqual((doc["validation"], doc["weights"]["bytes"]), (None, len(WEIGHTS)))
        self.assertEqual(doc["actions"], [])

        self.acts = {}
        doc = await self.until(await self.started(project_id), "completed")
        self.acts = {"score": self.hang}
        await self.final(doc)
        await self.until(doc["run_id"], "scoring_final", final=True)
        self.assertError(await self.stop(doc["run_id"]), 409, "action_not_allowed")
        await self.stop(doc["run_id"], "final")
        after = await self.until(doc["run_id"], "stopped", final=True)
        self.assertEqual((after["status"], after["validation"], after["actions"]),
                         ("completed", 0.25, []))  # fmt: skip

    async def test_stop_while_data_is_read(self):
        project_id, entered = await self.ready(), asyncio.Event()

        async def capture(*_):
            entered.set()
            await self.hang()

        with patch.object(self.hub.datasets, "capture", capture):
            run_id = await self.started(project_id)
            await asyncio.wait_for(entered.wait(), 5)
            self.assertEqual((await self.run_doc(run_id))["status"], "preparing")
            await self.stop(run_id)
            doc = await self.until(run_id, "stopped")
        self.assertEqual((doc["attempt"], doc["split"]), (0, None))
        self.assertTidy()

    async def test_a_stop_wins_over_a_late_result(self):
        project_id = await self.ready()

        async def stopped_meanwhile(_):
            """The stop arrives, and the job still ends by itself."""
            job, self.hub.training.job = self.hub.training.job, None
            await self.stop(self.run_id)
            self.hub.training.job = job

        for phase in ("train", "score"):
            with self.subTest(phase):
                self.acts = {phase: stopped_meanwhile}
                self.run_id = new_id()
                await self.train(project_id, self.run_id)
                doc = await self.until(self.run_id, "stopped")
                self.assertEqual((doc["validation"], doc["error"]), (None, None))
        self.assertEqual(self.calls, ["train", "train", "score"])  # nothing after the first stop


class RestartTest(TrainingCase):
    async def test_restart_after_every_save(self):
        """The hub dies right after each saved change, and the run still ends the same."""
        project_id = await self.ready()
        reference = await self.until(await self.started(project_id), "completed")
        await self.final(reference)
        reference = await self.until(reference["run_id"], "completed", final=True)
        real = type(self.hub.store.runs).save
        number, finished = 0, False
        while not finished:
            number += 1
            with self.subTest(save=number):
                self.calls.clear()
                count, reached = 0, asyncio.Event()

                def save(runs, *args, **kwargs):
                    nonlocal count
                    real(runs, *args, **kwargs)
                    count += 1
                    if count == number:
                        reached.set()
                        if self.hub.training.job:
                            self.hub.training.job.cancel()
                        self.hub.training.worker.cancel()

                with patch.object(type(self.hub.store.runs), "save", save):
                    run_id = await self.started(project_id)
                    waiting = asyncio.create_task(self.until(run_id, "completed"))
                    await asyncio.wait({waiting, asyncio.create_task(reached.wait())},
                                       return_when=asyncio.FIRST_COMPLETED)  # fmt: skip
                    finished = not reached.is_set()
                    waiting.cancel()
                    await self.restart()
                doc = await self.until(run_id, "completed")
                for field in ("metrics", "metrics_count", "validation", "weights", "output", "split"):
                    self.assertEqual(doc[field], reference[field], field)
                self.assertLessEqual(self.calls.count("train"), 2)
                self.assertLessEqual(doc["attempt"], 2)
        self.assertGreater(number, 6)
        self.assertEqual(list(self.config.data.glob("weights/.staging-*")), [])

    async def test_an_interrupted_training_starts_a_fresh_series(self):
        project_id = await self.ready()
        self.acts = {"train": self.hang}
        run_id = await self.started(project_id)
        while not (await self.run_doc(run_id))["metrics_count"]:
            await asyncio.sleep(0.01)
        self.supply(project_id, value=5.0)  # the frozen copy is what counts
        before = await self.run_doc(run_id)
        await self.shut()
        self.acts, self.losses = {}, [(1, 7.0)]
        await self.boot()
        doc = await self.until(run_id, "completed")
        self.assertEqual((doc["attempt"], doc["metrics"]), (2, [{"step": 1, "loss": 7.0}]))
        self.assertEqual(doc["data_id"], before["data_id"])
        kept = self.db.execute("SELECT count(*) FROM run_points WHERE attempt = 1").fetchone()[0]
        self.assertEqual(kept, 2)

    async def test_published_weights_are_not_trained_again(self):
        project_id = await self.ready()
        self.acts = {"score": self.hang}
        run_id = await self.started(project_id)
        await self.until(run_id, "validating")
        await self.shut()
        self.acts = {}
        await self.boot()
        doc = await self.until(run_id, "completed")
        self.assertEqual((doc["attempt"], self.calls.count("train")), (1, 1))
        self.acts = {"score": self.hang}
        await self.final(doc)
        await self.until(run_id, "scoring_final", final=True)
        await self.shut()
        self.acts = {}
        await self.boot()
        doc = await self.until(run_id, "completed", final=True)
        self.assertEqual((doc["final"]["value"], self.calls.count("train")), (0.25, 1))

    async def test_an_accepted_stop_is_finished_first(self):
        project_id, other = await self.ready(), await self.ready("Other")
        self.acts = {"train": self.hang}
        run_id = await self.started(project_id)
        await self.until(run_id, "training")
        waiting = await self.started(other)
        self.hub.training.worker.cancel()
        await asyncio.sleep(0)
        await self.stop(run_id)
        await self.shut()
        self.acts = {}
        await self.boot()
        self.assertEqual((await self.until(run_id, "stopped"))["weights"], None)
        await self.until(waiting, "completed")

    async def test_nothing_starts_while_an_old_job_may_be_left(self):
        project_id = await self.ready()
        self.acts = {"train": self.hang}
        run_id = await self.started(project_id)
        await self.until(run_id, "training")
        await self.shut()
        (self.config.data / "training-left").mkdir()
        (self.config.data / "snapshots/unused").mkdir()
        (self.config.data / "weights" / f".staging-{new_id()}").write_text("left")
        (self.config.data / "preview-left").mkdir()

        def broken(_):
            raise SandboxError("left")

        self.calls.clear()
        with patch.object(training.TrainBox, "sweep", broken):
            await self.boot()
            await asyncio.sleep(0.2)
            self.assertEqual(self.calls, [])
        self.acts = {}
        await self.restart()
        doc = await self.until(run_id, "completed")
        self.assertTidy(run_id)
        self.assertEqual(os.listdir(self.config.data / "snapshots"), [doc["data_id"]])
        self.assertEqual(list(self.config.data.glob("preview-*")), [])

    async def test_lost_or_changed_weights_are_not_trained_again(self):
        project_id = await self.ready()
        for name, spoil in {
            "changed": lambda path: path.write_text("changed"), "gone": lambda path: path.unlink(),
            "link": lambda path: (path.unlink(), path.symlink_to("/etc/hostname")),
            "folder": lambda path: (path.unlink(), path.mkdir()),
        }.items():  # fmt: skip
            with self.subTest(name):
                self.calls.clear()
                reached = asyncio.Event()

                def publish(*_):
                    self.hub.training.worker.get_loop().call_soon_threadsafe(reached.set)
                    raise asyncio.CancelledError  # the hub dies before the weights are moved

                with patch.object(self.hub.training, "_publish", publish):
                    run_id = await self.started(project_id)
                    await asyncio.wait_for(reached.wait(), 10)
                    await self.shut()
                spoil(self.config.data / "weights" / f".staging-{run_id}")
                await self.boot()
                doc = await self.until(run_id, "failed")
                self.assertEqual((doc["error"]["code"], doc["attempt"]), ("invalid_weights", 1))
                self.assertEqual(self.calls, ["train"])
                self.assertEqual(list(self.config.data.glob("weights/.*")), [])

    async def test_a_stop_that_cannot_be_finished_waits(self):
        project_id, turns = await self.ready(), []
        self.acts = {"train": self.hang}
        run_id = await self.started(project_id)
        await self.until(run_id, "training")

        async def broken(*_):
            turns.append(1)
            raise OSError(5, "x")

        with patch.object(self.hub.training, "_end_stop", broken):
            await self.stop(run_id)
            await asyncio.sleep(0.3)
        self.assertEqual(len(turns), 1)
        await self.restart()
        await self.until(run_id, "stopped")


class RequestTest(TrainingCase):
    async def test_replay_and_conflicts(self):
        project_id, other = await self.ready(), await self.ready("Other")
        run_id = new_id()
        self.assertEqual(await self.train(project_id, run_id), (202, {"run_id": run_id, "version": 1}))
        self.assertEqual(await self.train(project_id, run_id), (200, {"run_id": run_id, "version": 1}))
        self.assertError(await self.train(other, run_id), 409, "run_id_conflict")
        doc = await self.until(run_id, "completed")
        action = new_id()
        status, receipt = await self.final(doc, action)
        self.assertEqual(status, 202)
        await self.until(run_id, "completed", final=True)
        self.assertEqual(await self.final(doc, action), (200, receipt))
        self.assertError(await self.final(doc, action, 1), 409, "action_id_conflict")
        self.assertError(await self.stop(run_id, "final", action), 409, "action_id_conflict")
        self.assertEqual((await self.archive(project_id))[0], 200)
        self.assertEqual(await self.train(project_id, run_id), (200, {"run_id": run_id, "version": 1}))
        self.assertEqual(await self.final(doc, action), (200, receipt))
        self.assertError(await self.get(f"/api/runs/{run_id}"), 404, "run_not_found")
        self.assertError(await self.runs(project_id), 404, "project_not_found")
        self.assertError(await self.train(project_id), 404, "project_not_found")
        self.assertTrue((self.config.data / "weights" / run_id).exists())

    async def test_simultaneous_requests_make_one_run(self):
        project_id, run_id = await self.ready(), new_id()
        self.acts = {"train": self.hang}
        replies = await asyncio.gather(*(self.train(project_id, run_id) for _ in range(4)))
        self.assertEqual(sorted(status for status, _ in replies), [200, 200, 200, 202])
        other = await self.ready("Other")
        replies = await asyncio.gather(*(self.train(other) for _ in range(4)))
        self.assertEqual(sorted(status for status, _ in replies), [202, 409, 409, 409])
        self.assertEqual(self.count("runs"), 2)

    async def test_busy(self):
        project_id = await self.ready()
        done = await self.until(await self.started(project_id), "completed")
        self.acts = {"train": self.hang}
        run_id = await self.started(project_id)
        await self.until(run_id, "training")
        self.assertError(await self.train(project_id), 409, "run_busy")
        self.assertError(await self.final(done), 409, "run_busy")
        self.assertEqual((await self.run_doc(done["run_id"]))["actions"], ["final"])
        self.assertError(await self.archive(project_id), 409, "project_busy")
        _, listed = await self.runs(project_id)
        self.assertEqual(listed["active"]["run_id"], run_id)
        self.assertEqual(listed["active"]["actions"], ["stop"])
        self.assertEqual(set(listed["active"]), {
            "run_id", "project_id", "version", "created_at", "head", "status", "validation",
            "final", "actions", "cycle_id", "device", "base_model"})  # fmt: skip

    async def test_what_cannot_be_trained(self):
        project = await self.made()
        project_id = project["project_id"]
        self.supply(project_id)

        async def refused(code, status=409):
            self.assertError(await self.train(project_id), status, code)
            _, listed = await self.runs(project_id)
            self.assertEqual((listed["ready"], listed["reason"]["code"]), (False, code))
            self.assertTrue(listed["reason"]["message"])

        await refused("training_missing")  # nothing is merged
        repo = self.networks / "Digits"
        for name, change, code in (
            ("no config", {"config": None}, "training_missing"),
            ("no code", {"config": CONFIG, "code": None}, "training_missing"),
            ("folder for config", {"config": None, "training.json/a.json": "{}"}, "training_missing"),
            ("folder for code", {"training.json/a.json": None, "config": CONFIG, "code": None,
                                 "train.py/a.py": "x"}, "training_missing"),
            ("long text", {"train.py/a.py": None, "big__py": "x" * 70_000}, "context_limit"),
            ("large", {"big__py": b"\0" * (17 << 20)}, "context_limit"),
        ):
            with self.subTest(name):
                self.commit(**{k.replace("__", "."): v for k, v in change.items()})
                await refused(code)
        with self.subTest("config"):
            self.commit(config={"data": "x", "settings": {}}, **{"big.py": None})
            await refused("invalid_training_config")
        self.commit()
        self.assertTrue((await self.runs(project_id))[1]["ready"])
        with self.subTest("edited by hand"):
            (repo / "note").write_text("mine")
            await refused("repo_changed")
            (repo / "note").unlink()
        with self.subTest("link"):
            (repo / "link").symlink_to("train.py")
            self.commit()
            await refused("unsafe_path")
            (repo / "link").unlink()
            self.commit()

        def broken(*_, **__):
            raise subprocess.CalledProcessError(128, "git")

        with self.subTest("git"), patch.object(self.hub.training.git, "run", broken):
            await refused("repo_error", 500)
        self.assertEqual(self.count("runs"), 0)

    async def test_pages(self):
        project_id = await self.ready()
        done = await self.until(await self.started(project_id), "completed")
        ids = [done["run_id"]]
        for number in range(44):
            ids.append(new_id())
            at = f"2030-01-01T00:00:{number // 2:02}.000000Z"  # two at each moment
            self.hub.store.runs.add(ids[-1], project_id, at, "0" * 40, CONFIG, {})
        self.db.execute("UPDATE runs SET status = 'stopped' WHERE status = 'queued'")
        seen, before = [], ""
        for size in (20, 20, 5):
            _, listed = await self.runs(project_id, before)
            self.assertEqual(len(listed["runs"]), size)
            seen += [(r["created_at"], r["run_id"]) for r in listed["runs"]]
            before = f"?before={listed['next']}"
        self.assertIsNone(listed["next"])
        self.assertEqual({r for _, r in seen}, set(ids))
        self.assertEqual(seen, sorted(sorted(seen, key=lambda r: r[1]), key=lambda r: r[0],
                                      reverse=True))  # fmt: skip
        other = await self.ready("Other")
        self.assertError(await self.runs(other, f"?before={ids[0]}"), 404, "run_not_found")
        self.assertError(await self.runs(project_id, f"?before={new_id()}"), 404, "run_not_found")

    async def test_invalid_requests(self):
        project_id = await self.ready()
        done = await self.until(await self.started(project_id), "completed")
        run, act = f"/api/runs/{done['run_id']}", new_id()
        for method, path, body in (
            ("GET", f"/api/projects/{project_id}/runs?before=x", None),
            ("GET", f"/api/projects/{project_id}/runs?after={act}", None),
            ("GET", f"/api/projects/{project_id}/runs?before={act}&before={act}", None),
            ("GET", "/api/projects/x/runs", None), ("GET", "/api/runs/x", None),
            ("GET", f"{run}?x=1", None), ("POST", f"/api/projects/{project_id}/runs", {}),
            ("POST", f"/api/projects/{project_id}/runs", {"run_id": "x"}),
            ("POST", f"/api/projects/{project_id}/runs?x=1", {"run_id": act}),
            ("POST", f"/api/projects/{project_id}/runs", {"run_id": act, "x": 1}),
            ("POST", f"{run}/final", {"action_id": act}),
            ("POST", f"{run}/final", {"action_id": act, "version": True}),
            ("POST", f"{run}/final", {"action_id": act, "version": 0}),
            ("POST", f"{run}/stop", {"action_id": act, "target": "all"}),
            ("POST", f"{run}/stop", {"action_id": act, "target": ["final"]}),
            ("POST", f"{run}/stop", {"action_id": act, "target": "final", "version": 1}),
        ):
            with self.subTest(path=path, body=body):
                kwargs = {"json": body} if body is not None else {}
                self.assertError(await self.call(method, path, **kwargs), 400, "invalid_request")
        for method, path in (("POST", run), ("GET", f"{run}/final"), ("PUT", f"{run}/stop"),
                             ("DELETE", f"/api/projects/{project_id}/runs")):  # fmt: skip
            self.assertError(await self.call(method, path), 404, "not_found")
        self.assertError(await self.get(f"/api/runs/{new_id()}"), 404, "run_not_found")
        self.assertError(await self.call("POST", f"{run}/stop", data="{}"), 415,
                         "unsupported_media_type")  # fmt: skip
        self.assertError(await self.stop(new_id()), 404, "run_not_found")

    async def test_a_merge_and_train_take_turns(self):
        project_id = await self.ready()
        async with self.hub.training.git.locks[project_id]:
            waiting = asyncio.create_task(self.train(project_id))
            await asyncio.sleep(0.1)
            self.assertFalse(waiting.done())
        self.assertEqual((await waiting)[0], 202)

    async def test_a_stage_4_database_and_data_folders(self):
        project_id = await self.ready()
        await self.shut()
        db = sqlite3.connect(self.config.data / "hub.db")
        for name in ("run_actions", "run_points", "runs"):
            db.execute(f"DROP TABLE {name}")
        db.close()
        folder = self.config.data / "datasets" / project_id
        (folder / "SPY.csv").unlink()
        folder.rmdir()
        await self.boot()
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.supply(project_id)
        await self.until(await self.started(project_id), "completed")


class BarrackTest(TaskCase):
    """What models are told, and training beside a Barrack task."""

    trains = True

    async def test_instructions_carry_the_contract_and_training_rows_only(self):
        with patch.object(datasets, "today", lambda: "2026-12-31"):
            project_id, build = await self.project()
            await self.merged(build)
            folder = self.config.data / "datasets" / project_id
            text = table(days("2026-09-01", 61), 1.5)
            text += "".join(f"{d},HELDOUT\n" for d in days("2026-11-01", 60))
            (folder / "SPY.csv").write_text(text)
            (folder / "SECRETNEW.csv").write_text(table(days("2026-12-01", 3)))
            self.asked.clear()
            _, receipt = await self.modify(project_id)
            await self.merged(receipt["task_id"])
        steps = {step: prompt for _, step, prompt in self.asked}
        self.assertEqual(set(steps), {"plan", "critique", "compute", "visual", "audit"})
        for step, prompt in steps.items():
            with self.subTest(step):
                self.assertIn("def score(settings, data, weights, eval_start)", prompt)
                self.assertNotIn("HELDOUT", prompt)
                self.assertNotIn("SECRETNEW", prompt)
                self.assertNotIn("2026-12", prompt)
                self.assertEqual("SPY.csv" in prompt, step != "critique")
                self.assertEqual('["2026-09-01", "1.5"]' in prompt, step != "critique")
        self.assertIn("training contract", agents.TRAINING_AUDIT)

    async def test_unusable_data_does_not_stop_a_task(self):
        project_id, build = await self.project()
        await self.merged(build)
        (self.config.data / "datasets" / project_id / "notes.txt").write_text("x")
        self.asked.clear()
        _, receipt = await self.modify(project_id)
        await self.merged(receipt["task_id"])
        self.assertIn("cannot be read", self.asked[0][2])

    async def test_training_and_a_task_side_by_side(self):
        box = Boxed(self)
        self.calls, self.losses = [], [(1, 1.0)]
        self.hub.training.box.train, self.hub.training.box.score = box.train, box.score
        release = asyncio.Event()

        async def wait(_):
            await release.wait()

        self.acts = {"train": wait}
        project_id, build = await self.project()
        self.script["compute"] = [json.dumps({"files": [
            {"path": "train.py", "text": CODE}, {"path": "training.json", "text": json.dumps(SYNTHETIC)}]}),
            files(model__py="V = 1\n")]  # fmt: skip
        await self.merged(build)
        merged = self.rev("main")
        run_id = new_id()
        status, _ = await self.call("POST", f"/api/projects/{project_id}/runs", json={"run_id": run_id})
        self.assertEqual(status, 202)
        _, receipt = await self.modify(project_id)
        done = await self.merged(receipt["task_id"])
        _, run = await self.get(f"/api/runs/{run_id}")
        self.assertEqual((run["status"], run["head"]), ("training", merged))
        self.assertNotEqual(done["head"], merged)
        self.assertEqual(self.rev(MAIN), done["head"])
        release.set()
        while run["status"] != "completed":
            _, run = await self.get(f"/api/runs/{run_id}")


class ConfigTest(unittest.TestCase):
    def test_training_json(self):
        def settings(**more):
            return json.dumps({"data": "synthetic", "settings": {"seed": 1, **more}}).encode()

        nested = [1]
        for _ in range(6):
            nested = [nested]
        for good in (settings(), settings(a=nested), settings(name="é", x=1.5, y=None, z=True)):
            self.assertEqual(read_config(good), json.loads(good))
        for bad in (
            b"", b"[]", b"{}", b"\xff", settings(a=[nested]), settings(a="x" * 17000),
            settings(a=float("nan")), settings(a=1).replace(b"1}", b"1e999}"),
            settings(a="\ud800"), settings(**{"\ud800": 1}), settings(seed=True), settings(seed=-1),
            settings(seed=2**32), settings(seed=1.0), b"[" * 5000,
            b'{"data":"synthetic","settings":{"seed":1},"x":1}',
            b'{"data":"csv","settings":{"seed":1}}', b'{"data":"synthetic","settings":[]}',
            b'{"data":"synthetic","settings":{"seed":1,"seed":2}}',
        ):  # fmt: skip
            with self.subTest(bad[:60]), self.assertRaises(ValueError):
                read_config(bad)
