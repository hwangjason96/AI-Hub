"""Barrack tasks in SQLite: the snapshot of the API, plus what the hub needs to resume.

A task is one document. Fields starting with "_" stay private. Every visible change goes
through save(), which raises the version.
"""

import json
import uuid

TERMINAL = {"merged", "rejected", "discarded", "cancelled", "failed"}
WAITING_FOR_SLOT = {"not_started", "queued", "paused"}
CALLS = 11  # before any handoff or vote adds to it
MAX_ROUNDS = 2
ACTIONS = ("start", "cancel", "approve", "reject", "fix", "merge", "discard", "wait", "resume")

COLUMNS = ("task_id", "project_id", "type", "text", "status", "created_at", "updated_at", "version")
EMPTY = {
    "step": None, "round": 0, "calls": 0, "call_limit": CALLS, "steps": [], "waiting_on": None, "plan": None,
    "critique": None, "base": None, "head": None, "diff": None, "tests": None, "audit": None,
    "tag": None, "error": None, "cycle_id": None, "automatic": False,
}  # fmt: skip

RECORD = {"crossing": None, "proposal": None, "vote": None}  # added in Stage 4

TABLES = """
-- Decisions already accepted, for replays.
CREATE TABLE IF NOT EXISTS actions (
    action_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks,
    version INTEGER NOT NULL,
    action TEXT NOT NULL,
    receipt INTEGER NOT NULL,
    created_at TEXT NOT NULL);
-- What happened, in order: attempts with their duration, replies, results and decisions.
CREATE TABLE IF NOT EXISTS task_log (
    id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    data TEXT NOT NULL);
-- Large private texts of the current writing step: its frozen instructions and saved reply.
CREATE TABLE IF NOT EXISTS payloads (
    task_id TEXT NOT NULL REFERENCES tasks,
    name TEXT NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (task_id, name));
"""


def to_fix(doc: dict) -> list[dict]:
    """The findings a fix round deals with. Automate leaves minor ones to the next cycle."""
    findings = (doc["audit"] or {}).get("findings", [])
    return [f for f in findings if f["severity"] == "blocking" or not doc["automatic"]]


def layers_to_fix(doc: dict) -> set[str]:
    return {f["layer"] for f in to_fix(doc)}


def decision(doc: dict) -> str | None:
    """What Automate answers at a gate."""
    if doc["status"] == "awaiting_approval":
        return "approve"
    if doc["status"] != "awaiting_review":
        return None
    actions = allowed(doc)
    return "fix" if "fix" in actions else "merge" if "merge" in actions else "discard"


def allowed(doc: dict) -> list[str]:
    status = doc["status"]
    if doc["type"] == "return":  # running it moves Git only
        return ["cancel"] if status == "queued" and not doc["base"] else []
    if status == "paused":
        return ["resume", "cancel"]
    if status == "not_started":
        return ["start", "cancel"]
    if status == "queued":
        return ["cancel"]
    if status == "running":
        return [] if doc["step"] == "merge" else ["cancel"]
    if status == "awaiting_approval":
        return ["approve", "reject"]
    if status == "limit_reached":
        return ["wait", "cancel"]
    if status == "waiting_reset":
        return ["cancel"]
    if status == "sign_in_required":
        return ["resume", "cancel"]
    if status != "awaiting_review":
        return []
    actions, head = [], doc["head"]
    tests, audit = doc["tests"] or {}, doc["audit"] or {}
    layers = layers_to_fix(doc)
    if layers and doc["round"] < MAX_ROUNDS and doc["calls"] + len(layers) + 1 <= doc["call_limit"]:
        actions.append("fix")
    if (
        doc["diff"]
        and (tests.get("head"), tests.get("status")) == (head, "passed")
        and (audit.get("head"), audit.get("verdict")) == (head, "pass")
    ):
        actions.append("merge")
    return [*actions, "discard"]


class Tasks:
    def __init__(self, store):
        self.store = store
        self.db.executescript(TABLES)
        have = {row[1] for row in self.db.execute("PRAGMA table_info(tasks)")}
        for name, kind in (
            ("updated_at", "TEXT"), ("version", "INTEGER NOT NULL DEFAULT 1"),
            ("data", "TEXT NOT NULL DEFAULT '{}'"),
        ):  # fmt: skip
            if name not in have:
                self.db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {kind}")

    @property
    def db(self):
        return self.store.db

    def _doc(self, row) -> dict | None:
        if not row:
            return None
        doc = {k: row[k] for k in COLUMNS}
        doc["updated_at"] = doc["updated_at"] or doc["created_at"]
        return doc | json.loads(json.dumps(EMPTY)) | json.loads(row["data"])

    def _find(self, where: str, *values) -> dict | None:
        return self._doc(self.db.execute(f"SELECT * FROM tasks WHERE {where} LIMIT 1", values).fetchone())

    def load(self, task_id: str) -> dict | None:
        return self._find("task_id = ?", task_id)

    def latest(self, project_id: str) -> dict:
        return self._find("project_id = ? ORDER BY rowid DESC", project_id)

    def holder(self) -> dict | None:
        """The task that has the single Barrack slot."""
        marks = ",".join(f"'{s}'" for s in sorted(TERMINAL | WAITING_FOR_SLOT))
        return self._find(
            f"status NOT IN ({marks}) AND type != 'return' ORDER BY created_at, task_id"
        )

    def next_queued(self) -> dict | None:
        return self._find(
            "status = 'queued' AND type != 'return' ORDER BY created_at, task_id"
        )

    def next_quick(self) -> dict | None:
        """Work without models, which goes ahead of a task that waits for you."""
        return self._find(
            "status = 'cancelling' OR (type = 'return' AND status IN ('queued', 'running'))"
            " ORDER BY created_at, task_id"
        )

    def returning(self, project_id: str) -> bool:
        return self._find(
            "project_id = ? AND type = 'return' AND status IN ('queued', 'running', 'cancelling')",
            project_id,
        ) is not None  # fmt: skip

    def merges(self, project_id: str) -> list[dict]:
        """Every merged version, the newest first."""
        docs = [self._doc(row) for row in self.db.execute(
            "SELECT * FROM tasks WHERE project_id = ? AND status = 'merged'", (project_id,))]  # fmt: skip
        return sorted(sorted(docs, key=lambda d: d["task_id"]), key=lambda d: d["updated_at"],
                      reverse=True)  # fmt: skip

    def calls(self, task_id: str) -> dict[str, int]:
        """Charged model calls of a task, per model."""
        doc = self.load(task_id)
        if doc and "_charged" in doc:
            return {model: count for model, count in doc["_charged"].items() if count}
        found = {}  # tasks from before Stage 6 have only the log
        for row in self.db.execute(
            "SELECT data FROM task_log WHERE task_id = ? AND kind = 'call'", (task_id,)
        ):
            data = json.loads(row["data"])
            if data.get("charged", True):
                found[data["model"]] = found.get(data["model"], 0) + 1
        return found

    def busy(self, project_id: str) -> bool:
        marks = ",".join(f"'{s}'" for s in sorted(TERMINAL))
        return self._find(f"project_id = ? AND status NOT IN ({marks})", project_id) is not None

    @staticmethod
    def public(doc: dict) -> dict:
        shown = {k: v for k, v in doc.items() if not k.startswith("_")}
        shown["steps"] = [RECORD | s for s in doc["steps"]]
        return shown | {"actions": [] if doc["automatic"] else allowed(doc)}

    def payload(self, task_id: str, name: str) -> str | None:
        row = self.db.execute(
            "SELECT text FROM payloads WHERE task_id = ? AND name = ?", (task_id, name)
        ).fetchone()
        return row and row[0]

    # The functions below run inside the caller's transaction.

    def keep(self, task_id: str, **texts: str | None):
        """Store private texts. None removes one."""
        for name, text in texts.items():
            if text is None:
                self.db.execute(
                    "DELETE FROM payloads WHERE task_id = ? AND name = ?", (task_id, name)
                )
            else:
                self.db.execute(
                    "INSERT OR REPLACE INTO payloads VALUES (?, ?, ?)", (task_id, name, text)
                )

    def add(self, project_id: str, kind: str, text: str, now: str, task_id=None, **more) -> dict:
        task_id = task_id or str(uuid.uuid4())
        self.db.execute(
            "INSERT INTO tasks (task_id, project_id, type, text, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'queued', ?, ?)",
            (task_id, project_id, kind, text, now, now),
        )
        waiting_on = None if kind == "return" else self._slot()
        self._write(doc := self.load(task_id) | {"waiting_on": waiting_on} | more)
        return doc

    def _write(self, doc: dict):
        data = {k: v for k, v in doc.items() if k not in COLUMNS}
        self.db.execute(
            "UPDATE tasks SET status = ?, updated_at = ?, version = ?, data = ? WHERE task_id = ?",
            (doc["status"], doc["updated_at"], doc["version"], json.dumps(data), doc["task_id"]),
        )

    def _slot(self) -> dict | None:
        doc = self.holder()
        if not doc:
            return None
        name = self.db.execute(
            "SELECT name FROM projects WHERE project_id = ?", (doc["project_id"],)
        ).fetchone()[0]
        return {"project_id": doc["project_id"], "name": name, "status": doc["status"]}

    def write(self, doc: dict, now: str):
        """Save a visible change, and tell queued tasks if the slot changed."""
        doc["version"] += 1
        doc["updated_at"] = now
        self._write(doc)
        slot = self._slot()
        rows = self.db.execute(
            "SELECT * FROM tasks WHERE status = 'queued' AND type != 'return'"
        ).fetchall()
        for other in map(self._doc, rows):
            if other["waiting_on"] != slot:
                other["waiting_on"] = slot
                if other["task_id"] != doc["task_id"]:
                    other["version"] += 1
                    other["updated_at"] = now
                self._write(other)
        if doc["status"] != "queued" and doc["waiting_on"]:
            doc["waiting_on"] = None
            self._write(doc)
        self.store.changed()

    def note(self, task_id: str, now: str, kind: str, **data):
        self.db.execute(
            "INSERT INTO task_log (task_id, at, kind, data) VALUES (?, ?, ?, ?)",
            (task_id, now, kind, json.dumps(data)),
        )

    # Whole transactions

    def save(self, doc: dict, now: str, visible: bool = True, **texts: str | None):
        with self.db:
            self.store._begin()
            self.keep(doc["task_id"], **texts)
            if visible:
                self.write(doc, now)
            else:
                self._write(doc)

    def log(self, task_id: str, now: str, kind: str, **data):
        with self.db:
            self.store._begin()
            self.note(task_id, now, kind, **data)
