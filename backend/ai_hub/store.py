"""SQLite storage. Every method is one transaction, called from the event loop."""

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

from .config import MODELS
from .cycles import Cycles
from .runs import Runs
from .tasks import Tasks
from .usage import UNKNOWN

MAX_TURNS = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id TEXT PRIMARY KEY, title TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS turns (
    turn_id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES chats,
    seq INTEGER NOT NULL,
    request_chat_id TEXT,
    prompt TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (chat_id, seq));
CREATE TABLE IF NOT EXISTS results (
    turn_id TEXT NOT NULL REFERENCES turns,
    model TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'answered', 'failed')),
    text TEXT, code TEXT, message TEXT, reset_at TEXT,
    PRIMARY KEY (turn_id, model));
-- The CLI session holding every prompt up to last_seq. rev names its saved state.
CREATE TABLE IF NOT EXISTS sessions (
    chat_id TEXT NOT NULL REFERENCES chats,
    model TEXT NOT NULL,
    session_id TEXT NOT NULL,
    rev TEXT NOT NULL,
    last_seq INTEGER NOT NULL,
    PRIMARY KEY (chat_id, model));
-- A row, pending or archived too, reserves its name and color.
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    color TEXT NOT NULL UNIQUE,
    goal TEXT NOT NULL,
    metric TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('higher', 'lower')),
    margin REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'ready')),
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL);
-- The last reading of each account's limits.
CREATE TABLE IF NOT EXISTS usage (model TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects,
    type TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL);
"""


class Rejected(Exception):
    """A request the contract refuses; code is the API error code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Store:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        if "created" not in {r[1] for r in self.db.execute("PRAGMA table_info(projects)")}:
            self.db.execute("ALTER TABLE projects ADD COLUMN created TEXT")
        self.changed = lambda: None  # called after a task or run was saved
        self.tasks = Tasks(self)
        self.runs = Runs(self)
        self.cycles = Cycles(self)

    def close(self):
        self.db.close()

    def _begin(self):
        # `with self.db` commits or rolls back; this takes the write lock first.
        self.db.execute("BEGIN IMMEDIATE")

    def usage(self) -> dict:
        found = {r["model"]: json.loads(r["data"]) for r in self.db.execute("SELECT * FROM usage")}
        return {model: found.get(model, UNKNOWN) for model in MODELS}

    def save_usage(self, model: str, reading: dict):
        """An unusable reading keeps the last good figures and their time, but not their status.

        Paid use stays on record until a reading with figures says that it is over.
        """
        if not reading["weekly"]:
            old = self.usage()[model]
            keep = {"weekly": old["weekly"], "five_hour": reading["five_hour"] or old["five_hour"]}
            if reading["status"] == "unknown":
                keep["observed_at"] = old["observed_at"]
            if old["status"] == "overage" and reading["status"] in ("unknown", "limit_reached"):
                keep |= {"status": old["status"], "message": old["message"]}
            reading = reading | keep
        self.db.execute("INSERT OR REPLACE INTO usage VALUES (?, ?)", (model, json.dumps(reading)))
        self.changed()

    def accept(self, turn_id: str, chat_id: str | None, prompt: str) -> tuple[str, bool]:
        """Record a turn. Returns (chat_id, is_new)."""
        with self.db:
            self._begin()
            known = self.db.execute(
                "SELECT chat_id, request_chat_id, prompt FROM turns WHERE turn_id = ?",
                (turn_id,),
            ).fetchone()
            if known:
                if (known["request_chat_id"], known["prompt"]) != (chat_id, prompt):
                    raise Rejected("turn_id_conflict")
                return known["chat_id"], False

            created = now()
            seq = 1
            if chat_id is None:
                target = str(uuid.uuid4())
                title = " ".join(prompt.split())[:60]
                self.db.execute(
                    "INSERT INTO chats VALUES (?, ?, ?)", (target, title, created)
                )
            else:
                target = chat_id
                if not self._chat(chat_id):
                    raise Rejected("chat_not_found")
                if self.db.execute(
                    "SELECT 1 FROM results JOIN turns USING (turn_id)"
                    " WHERE chat_id = ? AND status = 'pending'",
                    (chat_id,),
                ).fetchone():
                    raise Rejected("chat_busy")
                seq += self.db.execute(
                    "SELECT count(*) FROM turns WHERE chat_id = ?", (chat_id,)
                ).fetchone()[0]
                if seq > MAX_TURNS:
                    raise Rejected("chat_full")
                self.db.execute(
                    "UPDATE chats SET updated_at = ? WHERE chat_id = ?", (created, chat_id)
                )
            self.db.execute(
                "INSERT INTO turns VALUES (?, ?, ?, ?, ?, ?)",
                (turn_id, target, seq, chat_id, prompt, created),
            )
            self.db.executemany(
                "INSERT INTO results (turn_id, model, status) VALUES (?, ?, 'pending')",
                [(turn_id, m) for m in MODELS],
            )
            return target, True

    def _chat(self, chat_id: str):
        return self.db.execute(
            "SELECT chat_id, updated_at, title FROM chats WHERE chat_id = ?", (chat_id,)
        ).fetchone()

    def chats(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT chat_id, updated_at, title FROM chats ORDER BY updated_at DESC, chat_id"
        )
        return [dict(r) for r in rows]

    def snapshot(self, chat_id: str) -> dict:
        chat = self._chat(chat_id)
        if not chat:
            raise Rejected("chat_not_found")
        turns: dict[str, dict] = {}
        for r in self.db.execute(
            "SELECT t.prompt, t.created_at, r.* FROM turns t JOIN results r USING (turn_id)"
            " WHERE chat_id = ? ORDER BY seq",
            (chat_id,),
        ):
            turn = turns.setdefault(
                r["turn_id"],
                {
                    "turn_id": r["turn_id"],
                    "prompt": r["prompt"],
                    "created_at": r["created_at"],
                    "results": dict.fromkeys(MODELS),
                },
            )
            result = {"status": r["status"]}
            if r["status"] == "answered":
                result["text"] = r["text"]
            elif r["status"] == "failed":
                result.update(
                    code=r["code"], message=r["message"], reset_at=r["reset_at"]
                )
            turn["results"][r["model"]] = result
        return {**dict(chat), "turns": list(turns.values())}

    def session(self, chat_id: str, model: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM sessions WHERE chat_id = ? AND model = ?", (chat_id, model)
        ).fetchone()
        return dict(row) if row else None

    def prompts(self, turn_id: str, after_seq: int) -> tuple[int, list[str]]:
        """This turn's seq, and the prompts after after_seq up to and including it."""
        chat_id, seq = self.db.execute(
            "SELECT chat_id, seq FROM turns WHERE turn_id = ?", (turn_id,)
        ).fetchone()
        rows = self.db.execute(
            "SELECT prompt FROM turns WHERE chat_id = ? AND seq > ? AND seq <= ? ORDER BY seq",
            (chat_id, after_seq, seq),
        )
        return seq, [r[0] for r in rows]

    def answer(self, turn_id, model, text, *, chat_id, session_id, rev, seq):
        """Save an answer together with the session state that produced it."""
        with self.db:
            self._begin()
            changed = self.db.execute(
                "UPDATE results SET status = 'answered', text = ?"
                " WHERE turn_id = ? AND model = ? AND status = 'pending'",
                (text, turn_id, model),
            ).rowcount
            if changed:
                self.db.execute(
                    "INSERT OR REPLACE INTO sessions VALUES (?, ?, ?, ?, ?)",
                    (chat_id, model, session_id, rev, seq),
                )

    def fail(self, turn_id, model, code, message, reset_at=None):
        self.db.execute(
            "UPDATE results SET status = 'failed', code = ?, message = ?, reset_at = ?"
            " WHERE turn_id = ? AND model = ? AND status = 'pending'",
            (code, message, reset_at, turn_id, model),
        )

    def interrupt(self, model: str, message: str):
        self.db.execute(
            "UPDATE results SET status = 'failed', code = 'interrupted', message = ?"
            " WHERE status = 'pending' AND model = ?",
            (message, model),
        )

    # Projects

    def _project(self, project_id: str, where: str = "1"):
        return self.db.execute(
            f"SELECT * FROM projects WHERE project_id = ? AND {where}", (project_id,)
        ).fetchone()

    def project_request(self, project_id: str) -> dict | None:
        """The create request behind a project, in any state."""
        row = self._project(project_id)
        if not row:
            return None
        return {
            "project_id": row["project_id"],
            "name": row["name"],
            "goal": row["goal"],
            "score": {k: row[k] for k in ("metric", "direction", "margin")},
        }

    def is_pending(self, project_id: str) -> bool:
        return self._project(project_id, "status = 'pending'") is not None

    def pending_projects(self) -> list[tuple[str, str]]:
        rows = self.db.execute("SELECT project_id, name FROM projects WHERE status = 'pending'")
        return [tuple(r) for r in rows]

    def name_reserved(self, name: str) -> bool:
        found = self.db.execute("SELECT 1 FROM projects WHERE name = ?", (name,)).fetchone()
        return found is not None

    def colors(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT color FROM projects")}

    def reserve_project(self, wanted: dict, color: str):
        score = wanted["score"]
        self.db.execute(
            "INSERT INTO projects (project_id, name, color, goal, metric, direction, margin,"
            " status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (
                wanted["project_id"], wanted["name"], color, wanted["goal"],
                score["metric"], score["direction"], score["margin"], now(),
            ),
        )  # fmt: skip

    def finish_project(self, project_id: str):
        """Mark a pending project ready and queue its build."""
        with self.db:
            self._begin()
            changed = self.db.execute(
                "UPDATE projects SET status = 'ready' WHERE project_id = ? AND status = 'pending'",
                (project_id,),
            ).rowcount
            if changed:
                goal = self._project(project_id)["goal"]
                self.tasks.add(project_id, "build", goal, now())
                self.db.execute(
                    "UPDATE projects SET created = ? WHERE project_id = ?",
                    (json.dumps(self._full(project_id)), project_id),
                )

    def forget_project(self, project_id: str):
        self.db.execute(
            "DELETE FROM projects WHERE project_id = ? AND status = 'pending'", (project_id,)
        )

    def created_project(self, project_id: str) -> dict | None:
        """The reply to a create request, the same on every replay, archived or not."""
        row = self._project(project_id, "status = 'ready'")
        if not row:
            return None
        return json.loads(row["created"]) if row["created"] else self._full(project_id)

    def _full(self, project_id: str) -> dict:
        row = self._project(project_id)
        return {
            **self._summary(row),
            "goal": row["goal"],
            "score": {k: row[k] for k in ("metric", "direction", "margin")},
            "current_task": self.tasks.public(self.tasks.latest(project_id)),
        }

    def project_row(self, project_id: str) -> dict:
        return dict(self._project(project_id))

    def is_active(self, project_id: str) -> bool:
        return self._project(project_id, "status = 'ready' AND NOT archived") is not None

    def require_active(self, project_id: str):
        if not self.is_active(project_id):
            raise Rejected("project_not_found")

    @staticmethod
    def _summary(row) -> dict:
        return {
            "project_id": row["project_id"],
            "name": row["name"],
            "letter": row["name"][0].upper(),
            "color": row["color"],
        }

    def projects(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM projects WHERE status = 'ready' AND NOT archived ORDER BY name"
        )
        return [self._summary(r) for r in rows]

    def active_project(self, project_id: str) -> dict:
        self.require_active(project_id)
        return self._full(project_id)

    def archive_project(self, project_id: str):
        if self.is_active(project_id) and (
            self.tasks.busy(project_id)
            or self.runs.active(project_id)
            or self.cycles.owner() == project_id
        ):
            raise Rejected("project_busy")
        changed = self.db.execute(
            "UPDATE projects SET archived = 1 WHERE project_id = ? AND status = 'ready'",
            (project_id,),
        ).rowcount
        if not changed:
            raise Rejected("project_not_found")
