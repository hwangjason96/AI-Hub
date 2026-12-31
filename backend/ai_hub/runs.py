"""Training runs in SQLite: the snapshot of the API, plus what the hub needs to resume.

A run is one document, like a task. Its loss points are rows of their own, kept per attempt.
"""

import json

TERMINAL = {"completed", "failed", "stopped"}
STOPPABLE = {"queued", "preparing", "training", "validating", "scoring_final"}
MAX_POINTS = 10_000
SHOWN_POINTS = 1000
BUCKETS = 499
PAGE = 20

COLUMNS = ("run_id", "project_id", "created_at", "updated_at", "version", "status", "head")
EMPTY = {
    "started_at": None, "finished_at": None, "config": None, "score": None, "device": "cpu",
    "split": None, "data_id": None, "attempt": 0, "metrics_count": 0, "output": None,
    "truncated": False, "weights": None, "validation": None, "final": None, "error": None,
    "cycle_id": None, "base_model": None, "model_id": None, "released": None, "peak_vram_mib": None,
}  # fmt: skip
SUMMARY = (
    "run_id", "project_id", "version", "created_at", "head", "status", "validation", "final", "cycle_id",
    "device", "base_model",
)  # fmt: skip

TABLES = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    head TEXT NOT NULL,
    -- Copies of what is in data, to search by.
    final_status TEXT, final_start TEXT, final_end TEXT, data_id TEXT,
    data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS runs_by_project ON runs (project_id, created_at);
CREATE TABLE IF NOT EXISTS run_points (
    run_id TEXT NOT NULL REFERENCES runs,
    attempt INTEGER NOT NULL,
    step INTEGER NOT NULL,
    loss REAL NOT NULL,
    PRIMARY KEY (run_id, attempt, step)) WITHOUT ROWID;
-- Final and Stop requests already accepted, for replays.
CREATE TABLE IF NOT EXISTS run_actions (
    action_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs,
    request TEXT NOT NULL,
    receipt INTEGER NOT NULL,
    created_at TEXT NOT NULL);
"""

BUSY = "(status NOT IN ({0}) OR (final_status IS NOT NULL AND final_status NOT IN ({0})))".format(
    ",".join(f"'{s}'" for s in sorted(TERMINAL))
)


def sample(points: list[dict]) -> list[dict]:
    """At most 1,000 points that keep every spike: the lowest and highest loss per bucket."""
    if len(points) <= SHOWN_POINTS:
        return points
    inner, out = points[1:-1], [points[0]]
    for i in range(BUCKETS):
        bucket = inner[len(inner) * i // BUCKETS : len(inner) * (i + 1) // BUCKETS]
        # min and max return the first of equals, which is the earliest step.
        ends = [min(bucket, key=lambda p: p["loss"]), max(bucket, key=lambda p: p["loss"])]
        out += sorted({p["step"]: p for p in ends}.values(), key=lambda p: p["step"])
    return [*out, points[-1]]


def actions(doc: dict) -> list[str]:
    final = doc["final"]
    out = []
    if doc["status"] in STOPPABLE or (final and final["status"] in STOPPABLE):
        out.append("stop")
    if doc["status"] == "completed" and doc["split"] and doc["weights"] and not final:
        out.append("final")
    return out


def job(doc: dict, target: str) -> dict | None:
    """The part of a run that holds the state of its training or its final scoring."""
    return doc if target == "training" else doc["final"]


class Runs:
    def __init__(self, store):
        self.store = store
        self.db.executescript(TABLES)

    @property
    def db(self):
        return self.store.db

    @staticmethod
    def _doc(row) -> dict:
        return {k: row[k] for k in COLUMNS} | EMPTY | json.loads(row["data"])

    def load(self, run_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._doc(row) if row else None

    def active(self, project_id: str) -> dict | None:
        row = self.db.execute(
            f"SELECT * FROM runs WHERE project_id = ? AND {BUSY}", (project_id,)
        ).fetchone()
        return self._doc(row) if row else None

    def next_job(self) -> tuple[str, str] | None:
        """(run_id, target): a stop to finish, then the job under way, then the oldest queued."""
        found = []
        for row in self.db.execute(f"SELECT * FROM runs WHERE {BUSY}"):
            doc = self._doc(row)
            for target, name in (("training", "run_id"), ("final", "action_id")):
                part = job(doc, target)
                if part and part["status"] not in TERMINAL:
                    rank = {"stopping": 0, "queued": 2}.get(part["status"], 1)
                    found.append((rank, part["created_at"], part[name], doc["run_id"], target))
        return min(found)[3:] if found else None

    def page(self, project_id: str, before: dict | None) -> tuple[list[dict], str | None]:
        where, values = "", []
        if before:
            where = "AND (created_at < ? OR (created_at = ? AND run_id > ?))"
            values = [before["created_at"], before["created_at"], before["run_id"]]
        found = self.db.execute(
            f"SELECT * FROM runs WHERE project_id = ? {where}"
            " ORDER BY created_at DESC, run_id LIMIT ?",
            (project_id, *values, PAGE + 1),
        ).fetchall()
        docs = [self._doc(row) for row in found[:PAGE]]
        return docs, docs[-1]["run_id"] if len(found) > PAGE else None

    def data_ids(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT data_id FROM runs WHERE data_id IS NOT NULL")}

    def publishing(self) -> set[str]:
        """Runs whose finished weights may still have to be put in place."""
        docs = map(self._doc, self.db.execute(f"SELECT * FROM runs WHERE {BUSY}"))
        return {doc["run_id"] for doc in docs if doc.get("_publish")}

    @staticmethod
    def summary(doc: dict) -> dict:
        return {k: doc[k] for k in SUMMARY} | {"actions": actions(doc)}

    def public(self, doc: dict) -> dict:
        points = self.db.execute(
            "SELECT step, loss FROM run_points WHERE run_id = ? AND attempt = ? ORDER BY step",
            (doc["run_id"], doc["attempt"]),
        )
        return {
            **{k: v for k, v in doc.items() if not k.startswith("_")},
            "metrics": sample([dict(p) for p in points]),
            "prior_finals": self._others(doc, "count(*)").fetchone()[0] if doc["split"] else 0,
            "actions": actions(doc),
        }

    def _others(self, doc: dict, what: str):
        """Other runs of the project whose final month was already asked for."""
        split = doc["split"]
        return self.db.execute(
            f"SELECT {what} FROM runs WHERE project_id = ? AND run_id != ? AND final_status"
            " IS NOT NULL AND final_start = ? AND final_end = ?",
            (doc["project_id"], doc["run_id"], split["final_start"], split["end"]),
        )

    def action(self, action_id: str):
        return self.db.execute(
            "SELECT * FROM run_actions WHERE action_id = ?", (action_id,)
        ).fetchone()

    # Whole transactions

    def add(
        self, run_id: str, project_id: str, at: str, head: str, config: dict, score: dict,
        tree: str | None = None, cycle_id: str | None = None, look: dict | None = None,
    ):  # fmt: skip
        doc = {"config": config, "score": score, "cycle_id": cycle_id, "_tree": tree, "_look": look,
               **{k: config[k] for k in ("device", "base_model") if k in config}}  # fmt: skip
        with self.db:
            self.store._begin()
            self.db.execute(
                "INSERT INTO runs (run_id, project_id, created_at, updated_at, version, status,"
                " head, data) VALUES (?, ?, ?, ?, 1, 'queued', ?, ?)",
                (run_id, project_id, at, at, head, json.dumps(doc)),
            )
        self.store.changed()

    def scored(self, project_id: str) -> list[dict]:
        """Runs with a validation score, the latest first."""
        docs = map(self._doc, self.db.execute(
            "SELECT * FROM runs WHERE project_id = ? AND status = 'completed'", (project_id,)))  # fmt: skip
        return sorted(docs, key=lambda d: (d["finished_at"], d["run_id"]), reverse=True)

    def first_busy(self) -> dict | None:
        """The run that the worker takes next or has now."""
        found = self.next_job()
        return self.load(found[0]) if found else None

    def save(self, doc: dict, at: str, visible=True, points=(), action=None, accepted_final=False):
        """Save a run, with new loss points or the request that changed it."""
        with self.db:
            self.store._begin()
            if visible:
                doc["version"] += 1
                doc["updated_at"] = at
            split = doc["split"] or {}
            self.db.execute(
                "UPDATE runs SET updated_at = ?, version = ?, status = ?, final_status = ?,"
                " final_start = ?, final_end = ?, data_id = ?, data = ? WHERE run_id = ?",
                (
                    doc["updated_at"], doc["version"], doc["status"],
                    (doc["final"] or {}).get("status"), split.get("final_start"),
                    split.get("end"), doc["data_id"],
                    json.dumps({k: v for k, v in doc.items() if k not in COLUMNS}), doc["run_id"],
                ),
            )  # fmt: skip
            self.db.executemany(
                "INSERT INTO run_points VALUES (?, ?, ?, ?)",
                [(doc["run_id"], doc["attempt"], step, loss) for step, loss in points],
            )
            if action:
                self.db.execute(
                    "INSERT INTO run_actions VALUES (?, ?, ?, ?, ?)",
                    (action[0], doc["run_id"], action[1], doc["version"], at),
                )
            if accepted_final:  # it counts as a use of the month for the other runs too
                self.db.execute(
                    "UPDATE runs SET version = version + 1, updated_at = ? WHERE project_id = ?"
                    " AND run_id != ? AND final_start = ? AND final_end = ?",
                    (at, doc["project_id"], doc["run_id"], split["final_start"], split["end"]),
                )
        self.store.changed()
