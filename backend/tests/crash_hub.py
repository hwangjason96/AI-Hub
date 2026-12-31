"""Creates a project and dies without any cleanup, as in a power cut, at the given step.

Usage: python -m tests.crash_hub HOME STEP REQUEST_JSON
"""

import asyncio
import json
import os
import sys
from pathlib import Path

from ai_hub.app import Hub
from ai_hub.config import Config

STEPS = {
    # step: (object on the hub, method, die before or after it runs)
    "before reserving": ("store", "reserve_project", "before"),
    "after reserving": ("store", "reserve_project", "after"),
    "empty staging folder": ("repos", "_init", "before"),
    "after git init": ("repos", "_init", "after"),
    "after marker": ("repos", "_mark", "after"),
    "after verify": ("repos", "_verify", "after"),
    "before rename": ("repos", "_place", "before"),
    "after rename": ("repos", "_place", "after"),
    "before registering": ("store", "finish_project", "before"),
    "inside registering": ("db", None, None),
    "after registering": ("store", "finish_project", "after"),
}


class DyingDb:
    """Dies after the project is marked ready but before its task is added."""

    def __init__(self, db):
        self.db = db

    def execute(self, sql, *args):
        if sql.startswith("INSERT INTO tasks"):
            os._exit(9)
        return self.db.execute(sql, *args)

    def __enter__(self):
        return self.db.__enter__()

    def __exit__(self, *args):
        return self.db.__exit__(*args)


def arm(hub, step):
    where, method, when = STEPS[step]
    if where == "db":
        hub.store.db = DyingDb(hub.store.db)
        return
    target = hub.store if where == "store" else hub.projects.repos
    real = getattr(target, method)

    def dying(*args):
        if when == "after":
            real(*args)
        os._exit(9)

    setattr(target, method, dying)


async def main(home, step, request):
    hub = Hub(Config(host="pi.example.ts.net", home=Path(home)))
    arm(hub, step)
    await hub.projects.create(json.loads(request))


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
