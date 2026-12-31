import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_hub.projects import MIN_CONTRAST, PALETTE, contrast_with_white, pick_color
from ai_hub.store import Store

from .base import HubCase, new_id
from .crash_hub import STEPS

BACKEND = Path(__file__).resolve().parents[1]
STAGE_1 = """
CREATE TABLE chats (
    chat_id TEXT PRIMARY KEY, title TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE turns (
    turn_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats, seq INTEGER NOT NULL,
    request_chat_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE (chat_id, seq));
CREATE TABLE results (
    turn_id TEXT NOT NULL REFERENCES turns, model TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'answered', 'failed')),
    text TEXT, code TEXT, message TEXT, reset_at TEXT, PRIMARY KEY (turn_id, model));
CREATE TABLE sessions (
    chat_id TEXT NOT NULL REFERENCES chats, model TEXT NOT NULL, session_id TEXT NOT NULL,
    rev TEXT NOT NULL, last_seq INTEGER NOT NULL, PRIMARY KEY (chat_id, model));
"""


def request(name="Digits", project_id=None, **changes):
    return {
        "project_id": project_id or new_id(),
        "name": name,
        "goal": "Read digits",
        "score": {"metric": "accuracy", "direction": "higher", "margin": 0.5},
    } | changes


def failing(*_args):
    raise OSError(5, "Input/output error")


class ProjectCase(HubCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.networks = self.config.networks
        # Never the real folder.
        self.assertTrue(self.networks.is_relative_to(self.home))
        self.assertNotEqual(self.networks, Path.home() / "networks")

    @property
    def repos(self):
        return self.hub.projects.repos

    @property
    def db(self):
        return self.hub.store.db

    async def restart(self):
        await self.shut()
        await self.boot()

    async def create(self, body):
        return await self.call("POST", "/api/projects", json=body)

    async def made(self, name="Digits", **changes):
        status, project = await self.create(request(name, **changes))
        self.assertEqual(status, 201, project)
        return project

    async def archive(self, project_id, body="{}"):
        return await self.call(
            "POST", f"/api/projects/{project_id}/archive", data=body,
            headers={"Content-Type": "application/json"},
        )  # fmt: skip

    async def listed(self):
        status, body = await self.get("/api/projects")
        self.assertEqual(status, 200)
        return body["projects"]

    def assertError(self, reply, status, code):
        self.assertEqual((reply[0], reply[1]["error"]["code"]), (status, code))
        self.assertEqual(self.headers["Cache-Control"], "no-store")

    def count(self, table):
        return self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def entries(self):
        """What ~/networks holds, and what is left in .staging."""
        if not self.networks.exists():
            return [], []
        found = sorted(os.listdir(self.networks))
        staging = self.networks / ".staging"
        return [n for n in found if n != ".staging"], (
            os.listdir(staging) if staging.exists() else []
        )

    def assertClean(self):
        self.assertEqual(self.entries(), ([], []))
        self.assertEqual((self.count("projects"), self.count("tasks")), (0, 0))

    def assertOneProject(self, project_id, name="Digits"):
        self.assertEqual(self.entries(), ([name], []))
        self.assertEqual((self.count("projects"), self.count("tasks")), (1, 1))
        marker = self.networks / name / ".git/ai-hub-project-id"
        self.assertEqual(marker.read_text().strip(), project_id)
        self.git(name, "fsck")

    def git(self, name, *args, check=True):
        return subprocess.run(
            ["git", "-C", str(self.networks / name), *args],
            capture_output=True, text=True, check=check,
        )  # fmt: skip


class ContractTest(ProjectCase):
    async def test_create_read_list_and_reopen_after_restart(self):
        self.assertEqual(await self.listed(), [])
        body = request("digits-1", goal="\u3000 Read\n digits \n")
        body["score"] = {"metric": " loss ", "direction": "lower", "margin": 0.01}
        status, project = await self.create(body)
        self.assertEqual(status, 201)
        summary = {
            "project_id": body["project_id"], "name": "digits-1", "letter": "D",
            "color": PALETTE[0],
        }  # fmt: skip
        self.assertEqual(project, summary | {
            "goal": "Read\n digits",
            "score": {"metric": "loss", "direction": "lower", "margin": 0.01},
            "current_task": project["current_task"],
        })  # fmt: skip
        task = project["current_task"]
        self.assertEqual((task["type"], task["text"], task["status"], task["version"]),
                         ("build", "Read\n digits", "queued", 1))  # fmt: skip
        await self.restart()
        self.assertEqual(await self.listed(), [summary])
        self.assertEqual(await self.get(f"/api/projects/{body['project_id']}"), (200, project))
        self.assertOneProject(body["project_id"], "digits-1")

    async def test_repo_has_no_commit_or_identity_and_needs_none(self):
        # The test home has no Git identity. Hostile settings must not leak in either.
        with patch.dict(os.environ, GIT_DIR="/nonexistent/x", GIT_WORK_TREE="/nonexistent"):
            project = await self.made()
        self.assertOneProject(project["project_id"])
        self.assertNotEqual(self.git("Digits", "rev-parse", "HEAD", check=False).returncode, 0)
        self.assertEqual(self.git("Digits", "symbolic-ref", "HEAD").stdout, "refs/heads/main\n")
        self.assertEqual(self.git("Digits", "status", "--porcelain").stdout, "")
        self.assertNotIn("user", (self.networks / "Digits/.git/config").read_text())
        self.assertEqual(self.networks.stat().st_mode & 0o777, 0o700)

    async def test_invalid_requests(self):
        ok = request()
        score = ok["score"]
        bad = [
            b"", b"{", b"[]", b"null", b"\xff", "[" * 100_000,
            json.dumps(ok)[:-1] + ', "name": "Twice"}',
            json.dumps(ok).replace('"accuracy"', '"accuracy", "metric": "x"'),
            json.dumps(ok).replace("Read digits", "\\ud800"),
            *(json.dumps(ok | change) for change in (
                {"extra": 1}, {"project_id": "x"}, {"project_id": None},
                {"project_id": new_id().upper()},
                *({"name": n} for n in (None, 1, "", "  ", "1a", "-a", "a b", "a/b", "..", ".git",
                                        "a.b", "é", "a\nb", "a\0", "!" * 65)),
                *({"goal": g} for g in (None, 1, "", " \n\u2003", " " * 20_000, ["x"])),
                {"score": None}, {"score": []}, {"score": score | {"extra": 1}},
                {"score": {"metric": "x", "direction": "lower"}},
                *({"score": score | {"metric": m}} for m in (None, 1, "", " ")),
                *({"score": score | {"direction": d}} for d in (None, "up", "Higher", " lower", [])),
                *({"score": score | {"margin": m}}
                  for m in (None, True, False, "1", -1, -0.1, [], float("nan"), float("inf"),
                            10**400)),
                # Invalid comes before too long.
                {"goal": "a" * 16_001, "extra": 1}, {"name": "a" * 65, "goal": " "},
            )),
            json.dumps(ok).replace("0.5", "1e999"),
            json.dumps({k: v for k, v in ok.items() if k != "goal"}),
        ]  # fmt: skip
        for body in bad:
            with self.subTest(body[:120]):
                reply = await self.call(
                    "POST", "/api/projects", data=body, headers={"Content-Type": "application/json"}
                )
                self.assertError(reply, 400, "invalid_request")
        self.assertFalse(self.networks.exists())
        self.assertClean()

    async def test_lengths_count_trimmed_code_points(self):
        score = {"metric": "é" * 128, "direction": "higher", "margin": 0}
        body = request(" " + "a" * 64 + "\n", goal="  " + "😀" * 16_000 + "  ", score=score)
        status, project = await self.create(body)
        self.assertEqual((status, len(project["name"])), (201, 64))
        self.assertEqual(project["score"]["margin"], 0)
        for change in (
            {"name": "a" * 65}, {"goal": "a" * 16_001}, {"score": score | {"metric": "a" * 129}},
        ):  # fmt: skip
            self.assertError(await self.create(request("b") | change), 413, "project_too_long")
        with patch("ai_hub.app.MAX_BODY", 1000):
            reply = await self.create(request(goal="a" * 1001))
            self.assertError(reply, 413, "project_too_long")

    async def test_access_routes_and_media_type(self):
        known = (await self.made())["project_id"]
        evil = {"Origin": "https://evil.example"}
        for method, path in (
            ("GET", "/api/projects"), ("POST", "/api/projects"),
            ("GET", f"/api/projects/{known}"), ("POST", f"/api/projects/{known}/archive"),
        ):  # fmt: skip
            self.assertError(await self.call(method, path, headers=evil), 403, "forbidden")
            if method == "POST":
                self.assertError(await self.call(method, path, drop=["Origin"]), 403, "forbidden")
                reply = await self.call(
                    method, path, data="{}", headers={"Content-Type": "text/plain"}
                )
                self.assertError(reply, 415, "unsupported_media_type")
        for method, path in (
            ("GET", "/api/projects/"), ("DELETE", "/api/projects"), ("PUT", "/api/projects"),
            ("POST", f"/api/projects/{known}"), ("DELETE", f"/api/projects/{known}"),
            ("GET", f"/api/projects/{known}/archive"), ("POST", f"/api/projects/{known}/x"),
        ):  # fmt: skip
            with self.subTest(method=method, path=path):
                self.assertError(await self.call(method, path), 404, "not_found")
        self.assertError(await self.get("/api/projects/nope"), 400, "invalid_request")
        self.assertError(await self.archive("nope"), 400, "invalid_request")
        for body in ("", "[]", "null", '{"a":1}'):
            self.assertError(await self.archive(known, body), 400, "invalid_request")
        self.assertError(await self.get(f"/api/projects/{new_id()}"), 404, "project_not_found")
        self.assertError(await self.archive(new_id()), 404, "project_not_found")
        self.assertEqual(len(await self.listed()), 1)

    async def test_replay_and_conflict(self):
        body = request("Digits", goal=" goal ")
        replies = await asyncio.gather(*(self.create(body) for _ in range(12)))
        self.assertEqual({r[0] for r in replies}, {201})
        self.assertTrue(all(r[1] == replies[0][1] for r in replies))
        self.assertOneProject(body["project_id"])
        score = body["score"]
        for change in ({"name": "digits"}, {"name": "Other"}, {"goal": "Goal"},
                       {"score": score | {"metric": "Accuracy"}},
                       {"score": score | {"direction": "lower"}},
                       {"score": score | {"margin": 0.51}}):  # fmt: skip
            self.assertError(await self.create(body | change), 409, "project_id_conflict")
        # Compared after trimming, and by value.
        self.assertEqual((await self.create(body | {"goal": "goal\n"}))[0], 201)
        whole = request("Whole", score=score | {"margin": 1})
        first = await self.create(whole)
        whole["score"]["margin"] = 1.0
        self.assertEqual(await self.create(whole), first)
        self.assertEqual((self.count("projects"), self.count("tasks")), (2, 2))

    async def test_names_are_unique_ignoring_case(self):
        await self.made("Digits")
        self.assertError(await self.create(request("dIGITS")), 409, "name_taken")
        replies = await asyncio.gather(*(self.create(request(n)) for n in ("abc", "ABC", "aBc")))
        self.assertEqual(sorted(r[0] for r in replies), [201, 409, 409])
        (self.networks / "Mine").mkdir()
        (self.networks / "Mine/file").write_text("keep")
        (self.networks / "notes").write_text("keep")
        (self.networks / "gone").symlink_to("/nonexistent")
        for name in ("mine", "NOTES", "Gone"):
            self.assertError(await self.create(request(name)), 409, "name_taken")
        self.assertEqual((self.networks / "Mine/file").read_text(), "keep")
        self.assertEqual(self.count("projects"), 2)

    async def test_sorted_with_distinct_colors_for_matching_initials(self):
        for name in ("beta", "Alpha", "alto", "Bravo", "a1"):
            await self.made(name)
        await self.restart()
        await self.made("Able")
        listed = await self.listed()
        self.assertEqual(
            [p["name"] for p in listed], ["a1", "Able", "Alpha", "alto", "beta", "Bravo"]
        )
        self.assertEqual({p["letter"] for p in listed}, {"A", "B"})
        self.assertEqual(len({p["color"] for p in listed}), 6)

    async def test_archive_hides_but_keeps_everything(self):
        body = request()
        _, project = await self.create(body)
        (self.networks / "Digits/model.py").write_text("keep")
        self.assertError(await self.archive(project["project_id"]), 409, "project_busy")
        await self.call("POST", f"/api/tasks/{project['current_task']['task_id']}/actions",
                        json={"action_id": new_id(), "version": 1, "action": "cancel"})  # fmt: skip
        for _ in range(2):
            self.assertEqual(await self.archive(project["project_id"]), (200, {"archived": True}))
        for _ in range(2):
            self.assertEqual(await self.listed(), [])
            self.assertError(
                await self.get(f"/api/projects/{project['project_id']}"), 404, "project_not_found"
            )
            self.assertEqual(await self.create(body), (201, project))
            self.assertError(await self.create(request("DIGITS")), 409, "name_taken")
            await self.restart()
        self.assertEqual((self.networks / "Digits/model.py").read_text(), "keep")
        self.assertOneProject(project["project_id"])
        self.assertNotEqual((await self.made("Dogs"))["color"], project["color"])


class FailureTest(ProjectCase):
    async def test_failure_before_rename_undoes_everything(self):
        for step in ("_init", "_mark", "_verify", "_place"):
            with self.subTest(step):
                body = request()
                with patch.object(self.repos, step, failing), self.assertLogs("ai_hub", "ERROR"):
                    self.assertError(await self.create(body), 500, "repo_creation_failed")
                self.assertClean()
        # The name and the color are free again.
        self.assertEqual((await self.made())["color"], PALETTE[0])

    async def test_failing_after_each_step_and_then_retrying(self):
        for step in ("_init", "_mark", "_verify"):
            with self.subTest(step):
                body, real = request(step.strip("_")), getattr(self.repos, step)

                def late(*args, real=real):
                    real(*args)
                    failing()

                with patch.object(self.repos, step, late), self.assertLogs("ai_hub", "ERROR"):
                    self.assertError(await self.create(body), 500, "repo_creation_failed")
                self.assertEqual(self.entries()[1], [])
                self.assertEqual((await self.create(body))[0], 201)

    async def test_broken_git(self):
        fake = self.home / "git"
        fake.write_text("#!/bin/sh\nexit 1\n")
        fake.chmod(0o755)
        lies = self.home / "lying-git"
        lies.write_text("#!/bin/sh\nmkdir -p .git\n")  # succeeds without making a repo
        lies.chmod(0o755)
        slow = self.home / "slow-git"
        slow.write_text("#!/bin/sh\nexec sleep 30\n")
        slow.chmod(0o755)
        for git in (fake, lies, slow, self.home / "missing"):
            with (
                self.subTest(git.name), patch.object(self.repos, "git", str(git)),
                patch("ai_hub.repos.GIT_TIMEOUT", 0.5), self.assertLogs("ai_hub", "ERROR"),
            ):  # fmt: skip
                self.assertError(await self.create(request()), 500, "repo_creation_failed")
                self.assertClean()

    async def test_reserving_fails(self):
        body = request()
        with (
            patch.object(self.hub.store, "reserve_project", failing),
            self.assertLogs("ai_hub", "ERROR"),
        ):
            self.assertError(await self.create(body), 500, "internal_error")
        self.assertClean()
        self.assertEqual((await self.create(body))[0], 201)

    async def test_registering_fails_then_retry_or_restart_finishes(self):
        for name, restart in (("retry", False), ("restart", True)):
            with self.subTest(name):
                body = request(name)
                with (
                    patch.object(self.hub.store, "finish_project", failing),
                    self.assertLogs("ai_hub", "ERROR"),
                ):
                    self.assertError(await self.create(body), 500, "internal_error")
                # The repo is finished, so it stays, and nobody can see or take it yet.
                self.assertIn(name, self.entries()[0])
                self.assertNotIn(name, [p["name"] for p in await self.listed()])
                path = f"/api/projects/{body['project_id']}"
                self.assertError(await self.get(path), 404, "project_not_found")
                self.assertError(await self.archive(body["project_id"]), 404, "project_not_found")
                self.assertError(await self.create(request(name)), 409, "name_taken")
                reply = await self.create(body | {"goal": "other"})
                self.assertError(reply, 409, "project_id_conflict")
                if restart:
                    await self.restart()
                    self.assertEqual((await self.get(path))[0], 200)
                self.assertEqual((await self.create(body))[0], 201)
        self.assertEqual((self.count("projects"), self.count("tasks")), (2, 2))

    async def test_cleanup_fails_then_retry_or_restart_cleans(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                body = request(f"r{restart}")
                with (
                    patch.object(self.repos, "_mark", failing),
                    patch.object(self.repos, "_discard", failing),
                    self.assertLogs("ai_hub", "ERROR"),
                ):
                    self.assertError(await self.create(body), 500, "repo_creation_failed")
                self.assertEqual(self.entries()[1], [body["project_id"]])
                self.assertTrue(self.hub.store.is_pending(body["project_id"]))
                if restart:
                    await self.restart()
                    self.assertFalse(self.hub.store.project_request(body["project_id"]))
                    self.assertEqual(self.entries()[1], [])
                self.assertEqual((await self.create(body))[0], 201)
                self.assertEqual(self.entries()[1], [])

    async def test_never_overwrites_a_folder_that_appears_during_creation(self):
        real = self.repos._place

        def raced(project_id, staging, name, root):
            (self.networks / name).mkdir()  # empty, which a plain rename would replace
            real(project_id, staging, name, root)

        with patch.object(self.repos, "_place", raced):
            self.assertError(await self.create(request()), 409, "name_taken")
        self.assertEqual(self.entries(), (["Digits"], []))
        self.assertEqual(os.listdir(self.networks / "Digits"), [])
        self.assertEqual(self.count("projects"), 0)

    async def test_symlinks_are_refused(self):
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "photo").write_text("keep")
        self.networks.symlink_to(outside)
        with self.assertLogs("ai_hub", "ERROR"):
            self.assertError(await self.create(request()), 500, "repo_creation_failed")
        self.networks.unlink()
        self.networks.mkdir()
        (self.networks / ".staging").symlink_to(outside)
        with self.assertLogs("ai_hub", "ERROR"):
            self.assertError(await self.create(request()), 500, "repo_creation_failed")
        (self.networks / ".staging").unlink()

        # Swapped in halfway: the staging folder itself, then .git inside it.
        for step, path in (("_init", "."), ("_mark", ".git")):
            real = getattr(self.repos, step)
            body = request()

            def swapped(*args, real=real, path=path, body=body):
                place = self.networks / ".staging" / body["project_id"] / path
                place.rename(self.home / f"moved-{body['project_id']}")
                place.symlink_to(outside)
                real(*args)

            with (
                self.subTest(step), patch.object(self.repos, step, swapped),
                self.assertLogs("ai_hub", "ERROR"),
            ):  # fmt: skip
                self.assertError(await self.create(body), 500, "repo_creation_failed")
                self.assertEqual(os.listdir(outside), ["photo"])
                self.assertEqual(self.entries()[0], [])
            link = self.networks / ".staging" / body["project_id"]
            if path == ".":  # not a folder of ours, so it is left for you to remove
                self.assertTrue(link.is_symlink())
                link.unlink()
            self.assertFalse(os.path.lexists(link))
            await self.restart()
            self.assertClean()

    async def test_symlinked_folders_stop_recovery_without_harm(self):
        body = request()
        with (
            patch.object(self.repos, "_mark", failing),
            patch.object(self.repos, "_discard", failing), self.assertLogs("ai_hub", "ERROR"),
        ):  # fmt: skip
            await self.create(body)
        real = self.home / "elsewhere"
        self.networks.rename(real)
        self.networks.symlink_to(real)
        with self.assertLogs("ai_hub", "ERROR"):
            await self.restart()  # the hub still starts
        self.assertEqual((await self.get("/api/chats"))[0], 200)
        self.assertEqual(os.listdir(real / ".staging"), [body["project_id"]])
        self.networks.unlink()
        real.rename(self.networks)
        await self.restart()
        self.assertClean()

    async def test_only_its_own_unfinished_folder_is_deleted(self):
        await self.made("First")
        staging = self.networks / ".staging"
        body = request()
        for name in ("keep-me", body["project_id"]):
            (staging / name).mkdir()
            (staging / name / "file").write_text("keep")
        with self.assertLogs("ai_hub", "ERROR"):
            self.assertError(await self.create(body), 500, "repo_creation_failed")
        await self.restart()
        self.assertEqual(sorted(self.entries()[1]), sorted(["keep-me", body["project_id"]]))
        self.assertTrue((staging / body["project_id"] / "file").exists())


class CrashTest(ProjectCase):
    async def crash(self, step, body):
        await self.shut()
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "tests.crash_hub", str(self.home), step, json.dumps(body),
            cwd=BACKEND,
        )  # fmt: skip
        self.assertEqual(await process.wait(), 9)

    async def test_killed_at_every_step_then_restarted(self):
        finished = {"after rename", "before registering", "inside registering", "after registering"}
        done = 0
        for number, step in enumerate(STEPS):
            with self.subTest(step):
                body = request(f"net{number}")
                await self.crash(step, body)
                with sqlite3.connect(self.config.data / "hub.db") as db:
                    row = db.execute(
                        "SELECT status FROM projects WHERE project_id = ?", (body["project_id"],)
                    ).fetchone()
                db.close()
                expected = {"before reserving": None, "after registering": ("ready",)}
                self.assertEqual(row, expected.get(step, ("pending",)))
                self.assertEqual(body["name"] in self.entries()[0], step in finished)

                await self.boot()
                path = f"/api/projects/{body['project_id']}"
                self.assertEqual(self.entries()[1], [])
                if step in finished:
                    self.assertEqual((await self.get(path))[0], 200)
                else:
                    self.assertError(await self.get(path), 404, "project_not_found")
                    self.assertIsNone(self.hub.store.project_request(body["project_id"]))
                    self.assertNotIn(body["name"], self.entries()[0])
                # The browser's retry ends with exactly one repo, task and circle.
                self.assertEqual((await self.create(body))[0], 201)
                done += 1
                self.assertEqual((self.count("projects"), self.count("tasks")), (done, done))
                self.assertEqual(len(self.entries()[0]), done)
                marker = self.networks / body["name"] / ".git/ai-hub-project-id"
                self.assertEqual(marker.read_text().strip(), body["project_id"])
        colors = [p["color"] for p in await self.listed()]
        self.assertEqual(len(set(colors)), done)

    async def test_crash_then_someone_elses_folder_at_the_name(self):
        body = request()
        await self.crash("before rename", body)
        (self.networks / "Digits/.git").mkdir(parents=True)
        (self.networks / "Digits/.git/ai-hub-project-id").write_text(new_id())
        await self.boot()
        self.assertEqual(self.entries(), (["Digits"], []))
        self.assertEqual(self.count("projects"), 0)
        self.assertError(await self.create(body), 409, "name_taken")


class TogetherTest(ProjectCase):
    async def test_chat_runs_and_answers_during_a_slow_create(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real = self.repos._init

        def slow(repo):
            entered.set()
            release.wait(20)
            real(repo)

        body = request()
        with patch.object(self.repos, "_init", slow):
            creating = asyncio.create_task(self.create(body))
            self.assertTrue(await asyncio.to_thread(entered.wait, 10))
            retry = asyncio.create_task(self.create(body))
            _, results = await self.ask("cedar")
            self.assertEqual({r["status"] for r in results.values()}, {"answered"})
            self.assertEqual(await self.listed(), [])
            self.assertError(
                await self.get(f"/api/projects/{body['project_id']}"), 404, "project_not_found"
            )
            self.assertFalse(creating.done() or retry.done())
            release.set()
            first, second = await creating, await retry
        self.assertEqual((first[0], second), (201, first))
        self.assertOneProject(body["project_id"])

    async def test_closed_browser_does_not_stop_a_create(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real = self.repos._init

        def slow(repo):
            entered.set()
            release.wait(20)
            real(repo)

        body = request()
        with patch.object(self.repos, "_init", slow):
            creating = asyncio.create_task(self.create(body))
            await asyncio.to_thread(entered.wait, 10)
            creating.cancel()
            await asyncio.gather(creating, return_exceptions=True)
            release.set()
            await self.shut()  # a normal stop lets it finish
        await self.boot()
        self.assertEqual((await self.get(f"/api/projects/{body['project_id']}"))[0], 200)
        self.assertOneProject(body["project_id"])

    async def test_stage_1_database_is_kept(self):
        chat, turn = new_id(), new_id()
        await self.shut()
        path = self.config.data / "hub.db"
        for file in path.parent.glob("hub.db*"):
            file.unlink()
        old = sqlite3.connect(path)
        old.executescript(STAGE_1)
        old.execute("INSERT INTO chats VALUES (?, 'Old', '2026-12-30T00:00:00Z')", (chat,))
        old.execute("INSERT INTO turns VALUES (?, ?, 1, NULL, 'Old', '2026-12-30T00:00:00Z')",
                    (turn, chat))  # fmt: skip
        old.executemany(
            "INSERT INTO results (turn_id, model, status, text) VALUES (?, ?, 'answered', ?)",
            [(turn, m, f"from {m}") for m in ("claude", "gpt", "gemini")],
        )
        old.commit()
        old.close()
        for _ in range(2):
            await self.boot()
            _, body = await self.get(f"/api/chats/{chat}")
            self.assertEqual(body["turns"][0]["results"]["gpt"],
                             {"status": "answered", "text": "from gpt"})  # fmt: skip
            self.assertEqual(len((await self.get("/api/chats"))[1]["chats"]), 1)
            self.assertEqual((await self.send("Old", turn_id=turn))[0], 200)
            await self.create(request())
            await self.shut()
        await self.boot()
        self.assertEqual((await self.send("follow-up", chat))[0], 202)
        await self.settled(chat)


class ColorTest(unittest.TestCase):
    def test_colors_are_unique_and_readable(self):
        used = set()
        for _ in range(500):
            color = pick_color(used)
            self.assertRegex(color, r"^#[0-9A-F]{6}$")
            self.assertNotIn(color, used)
            self.assertGreaterEqual(contrast_with_white(color), MIN_CONTRAST)
            used.add(color)
        self.assertTrue(set(PALETTE) <= used)
        self.assertAlmostEqual(contrast_with_white("#767676"), 4.54, places=2)

    def test_a_task_is_never_added_twice(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        body = request()
        store.reserve_project(body, "#000000")
        store.finish_project(body["project_id"])
        store.finish_project(body["project_id"])
        store.forget_project(body["project_id"])  # only pending rows can be forgotten
        self.assertEqual(store.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)
        self.assertIsNotNone(store.created_project(body["project_id"]))
