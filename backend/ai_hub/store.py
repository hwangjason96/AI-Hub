"""SQLite storage. Every method is one transaction, called from the event loop."""

import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

from .config import MODELS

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

    def close(self):
        self.db.close()

    def _begin(self):
        # `with self.db` commits or rolls back; this takes the write lock first.
        self.db.execute("BEGIN IMMEDIATE")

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
