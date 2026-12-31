"""Automate in SQLite: its setting, sessions and cycles.

The setting is one document for the whole hub. What a project must remember between sessions, such
as the time of its last cycle, is kept per project. Finished cycles never change again.
"""

import json

PAGE = 20
SESSIONS = 10
SETTING = {
    "version": 1, "project_id": None, "session_id": None, "stopping": False, "checking": False,
    "next_at": None, "waiting_on": None, "pauses": [],
    "cycle_id": None,  # the one under way
    "verify": False,  # you pressed Resume after paid use, so Claude may be asked once
}  # fmt: skip
MEMORY = {
    "last_start": None, "pending": [], "reviews": [], "failures": [],
}  # fmt: skip
CYCLE = {
    "phase": None, "task_id": None, "run_id": None, "undo_task_id": None, "base": None, "head": None,
    "tag": None, "score": None, "baseline": None, "validation": None, "comparison": None,
    "outcome": None, "summary": None, "pending": [], "calls": {}, "error": None,
}  # fmt: skip
CYCLE_COLUMNS = ("cycle_id", "session_id", "project_id", "number", "started_at", "finished_at")
ANALYSIS = {
    "status": "unavailable", "requested_at": None, "finished_at": None, "text": None, "error": None,
}  # fmt: skip
SESSION_COLUMNS = ("session_id", "project_id", "started_at", "finished_at")

TABLES = """
CREATE TABLE IF NOT EXISTS automation (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS automation_memory (
    project_id TEXT PRIMARY KEY REFERENCES projects, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS automation_sessions (
    session_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cycles (
    cycle_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES automation_sessions,
    project_id TEXT NOT NULL REFERENCES projects,
    number INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS cycles_by_project ON cycles (project_id, started_at);
-- Requests already accepted, for replays.
CREATE TABLE IF NOT EXISTS automation_actions (
    action_id TEXT PRIMARY KEY,
    request TEXT NOT NULL,
    receipt TEXT NOT NULL);
"""


class ActionConflict(Exception):
    """This action ID belongs to a different request."""


def fresh(value):
    return json.loads(json.dumps(value))


class Cycles:
    """Writes run inside the caller's transaction."""

    def __init__(self, store):
        self.store = store
        self.db.executescript(TABLES)

    @property
    def db(self):
        return self.store.db

    # The setting

    def setting(self) -> dict:
        row = self.db.execute("SELECT data FROM automation").fetchone()
        return fresh(SETTING) | (json.loads(row["data"]) if row else {})

    def save_setting(self, setting: dict):
        """The version rises with every change."""
        before = self.setting()
        if setting | {"version": 0} != before | {"version": 0}:
            setting["version"] = before["version"] + 1
            self.db.execute(
                "INSERT OR REPLACE INTO automation VALUES (1, ?)", (json.dumps(setting),)
            )

    def owner(self) -> str | None:
        return self.setting()["project_id"]

    def memory(self, project_id: str) -> dict:
        row = self.db.execute(
            "SELECT data FROM automation_memory WHERE project_id = ?", (project_id,)
        ).fetchone()
        return fresh(MEMORY) | (json.loads(row["data"]) if row else {})

    def save_memory(self, project_id: str, memory: dict):
        self.db.execute(
            "INSERT OR REPLACE INTO automation_memory VALUES (?, ?)",
            (project_id, json.dumps(memory)),
        )

    # Sessions

    @staticmethod
    def _session(row) -> dict:
        data = {"probes": 0, "analysis": fresh(ANALYSIS)} | json.loads(row["data"])
        return {k: row[k] for k in SESSION_COLUMNS} | data

    def session(self, session_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM automation_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return self._session(row) if row else None

    def sessions(self, project_id: str) -> list[dict]:
        return [self._session(row) for row in self.db.execute(
            "SELECT * FROM automation_sessions WHERE project_id = ?"
            " ORDER BY started_at DESC, session_id LIMIT ?", (project_id, SESSIONS))]  # fmt: skip

    def reports(self, status: str) -> list[dict]:
        found = map(self._session, self.db.execute("SELECT * FROM automation_sessions"))
        return sorted((s for s in found if s["analysis"]["status"] == status),
                      key=lambda s: s["analysis"]["requested_at"])  # fmt: skip

    def save_session(self, session: dict):
        data = {k: v for k, v in session.items() if k not in SESSION_COLUMNS}
        self.db.execute(
            "INSERT INTO automation_sessions VALUES (?, ?, ?, ?, ?) ON CONFLICT (session_id)"
            " DO UPDATE SET finished_at = excluded.finished_at, data = excluded.data",
            (*(session[k] for k in SESSION_COLUMNS), json.dumps(data)),
        )

    # Cycles

    @staticmethod
    def _cycle(row) -> dict:
        return {k: row[k] for k in CYCLE_COLUMNS} | fresh(CYCLE) | json.loads(row["data"])

    def load(self, cycle_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM cycles WHERE cycle_id = ?", (cycle_id,)).fetchone()
        return self._cycle(row) if row else None

    def current(self, project_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM cycles WHERE project_id = ? AND finished_at IS NULL", (project_id,)
        ).fetchone()
        return self._cycle(row) if row else None

    def of_session(self, session_id: str) -> list[dict]:
        return [self._cycle(row) for row in self.db.execute(
            "SELECT * FROM cycles WHERE session_id = ? ORDER BY number", (session_id,))]  # fmt: skip

    def finished(self, project_id: str, before: dict | None = None, limit: int = PAGE):
        """(cycles, the cursor for older ones), the latest first."""
        where, values = "", []
        if before:
            where = "AND (started_at < ? OR (started_at = ? AND cycle_id > ?))"
            values = [before["started_at"], before["started_at"], before["cycle_id"]]
        found = [self._cycle(row) for row in self.db.execute(
            f"SELECT * FROM cycles WHERE project_id = ? AND finished_at IS NOT NULL {where}"
            " ORDER BY started_at DESC, cycle_id LIMIT ?",
            (project_id, *values, limit + 1))]  # fmt: skip
        return found[:limit], found[limit - 1]["cycle_id"] if len(found) > limit else None

    def undone_runs(self, project_id: str) -> set[str]:
        """Runs whose version was taken back."""
        docs = map(self._cycle, self.db.execute(
            "SELECT * FROM cycles WHERE project_id = ?", (project_id,)))  # fmt: skip
        return {doc["run_id"] for doc in docs if doc["undo_task_id"]}

    def save(self, cycle: dict):
        data = {k: v for k, v in cycle.items() if k not in CYCLE_COLUMNS}
        self.db.execute(
            "INSERT INTO cycles VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (cycle_id)"
            " DO UPDATE SET finished_at = excluded.finished_at, data = excluded.data",
            (*(cycle[k] for k in CYCLE_COLUMNS), json.dumps(data)),
        )

    # Receipts

    def replay(self, action_id: str, request: str) -> dict | None:
        """The receipt of a request accepted earlier. Refuses the same ID for another request."""
        row = self.db.execute(
            "SELECT * FROM automation_actions WHERE action_id = ?", (action_id,)
        ).fetchone()
        if not row:
            return None
        if row["request"] != request:
            raise ActionConflict
        return json.loads(row["receipt"])

    def accept(self, action_id: str, request: str, receipt: dict):
        self.db.execute(
            "INSERT INTO automation_actions VALUES (?, ?, ?)",
            (action_id, request, json.dumps(receipt)),
        )
