"""Barrack projects: creating one, and finishing or undoing an interrupted creation.

A pending row reserves the name and color before anything is written to disk. From then on
the disk decides: if the finished repo is in place, the project is registered, otherwise the
staging folder and the row are removed. A failure, a retry and a restart all end that way.
"""

import asyncio
import colorsys
import logging
from itertools import count

from .repos import NameTaken, Repos
from .store import Rejected, Store

log = logging.getLogger("ai_hub")

PALETTE = (
    "#B42318", "#1D4ED8", "#15703A", "#7E22CE", "#A14A00", "#0F6E78",
    "#BE185D", "#4B5563", "#4338CA", "#5B6B0A", "#7C3F1D", "#0B4F71",
)  # fmt: skip
MIN_CONTRAST = 4.5


def contrast_with_white(color: str) -> float:
    def linear(value: int) -> float:
        part = value / 255
        return part / 12.92 if part <= 0.04045 else ((part + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(int(color[i : i + 2], 16)) for i in (1, 3, 5))
    return 1.05 / (0.2126 * red + 0.7152 * green + 0.0722 * blue + 0.05)


def pick_color(used: set[str]) -> str:
    for color in PALETTE:
        if color not in used:
            return color
    for i in count():
        # Golden-angle steps keep neighbouring hues apart.
        hue, light = i * 0.381966 % 1, 0.42 - i % 4 * 0.05
        while True:
            rgb = colorsys.hls_to_rgb(hue, light, 0.65)
            color = "#" + "".join(f"{round(part * 255):02X}" for part in rgb)
            if contrast_with_white(color) >= MIN_CONTRAST:
                break
            light -= 0.02
        if color not in used:
            return color


class Projects:
    def __init__(self, store: Store, repos: Repos, ready=lambda: None):
        self.store = store
        self.repos = repos
        self.ready = ready  # called when a build has been queued
        self.lock = asyncio.Lock()
        self.tasks: set[asyncio.Task] = set()

    def recover(self):
        """At startup. A problem here must not keep the rest of the hub from starting."""
        for project_id, name in self.store.pending_projects():
            try:
                self._record(project_id, self.repos.settle(project_id, name))
            except Exception as problem:
                self._log("recovery", project_id, problem)

    async def create(self, wanted: dict) -> dict:
        # Its own task, so that a closed browser or a stopping server cannot cut it short.
        task = asyncio.create_task(self._create(wanted))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return await asyncio.shield(task)

    async def stop(self):
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _create(self, wanted: dict) -> dict:
        project_id, name = wanted["project_id"], wanted["name"]
        async with self.lock:
            known = self.store.project_request(project_id)
            if known:
                if known != wanted:
                    raise Rejected("project_id_conflict")
                if self.store.is_pending(project_id):
                    await self._settle(project_id, name)
                if project := self.store.created_project(project_id):
                    return project
                # It was undone, so this retry starts over.

            if self.store.name_reserved(name):
                raise Rejected("name_taken")
            await self._attempt("check", project_id, name)
            self.store.reserve_project(wanted, pick_color(self.store.colors()))
            refused = None
            try:
                await self._attempt("build", project_id, name)
            except Rejected as problem:
                refused = problem
            if await self._settle(project_id, name):
                return self.store.created_project(project_id)
            raise refused or Rejected("repo_creation_failed")

    async def _attempt(self, step: str, project_id: str, name: str):
        try:
            return await asyncio.to_thread(getattr(self.repos, step), project_id, name)
        except NameTaken:
            raise Rejected("name_taken") from None
        except Exception as problem:
            self._log(step, project_id, problem)
            raise Rejected("repo_creation_failed") from None

    async def _settle(self, project_id: str, name: str) -> bool:
        """If this raises, the row stays pending for the next retry or restart."""
        placed = await self._attempt("settle", project_id, name)
        self._record(project_id, placed)
        return placed

    def _record(self, project_id: str, placed: bool):
        if placed:
            self.store.finish_project(project_id)
            self.ready()
        else:
            self.store.forget_project(project_id)

    def _log(self, step: str, project_id: str, problem: Exception):
        reason = getattr(problem, "strerror", None) or ""
        log.error("project=%s %s failed: %s %s", project_id, step, type(problem).__name__, reason)
