"""Base models that a project may fine-tune: folders you put in <data>/models/<name>.

A folder is hashed once, when it is first used, and must stay as it is from then on. Later uses
compare only what the file system says about each file, because reading many gigabytes takes minutes.
"""

import asyncio
import hashlib
import json
import os
import re
import stat
import threading
from datetime import date
from pathlib import Path

from .datasets import Cancelled, DataError, in_thread, today
from .repos import folder

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
FILE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]*\.(safetensors|json|txt|jinja|md|model|tiktoken)"
    r"|LICENSE|\.gitattributes"
)
MAX_FILES = 64
MAX_BYTES = 40 << 30
RELEASED = "released.txt"
CHUNK = 4 << 20
MESSAGES = {
    "model_missing": "The base model or a file it needs is not in the hub's models folder.",
    "invalid_model": "The base model's folder cannot be used.",
    "model_changed": "The base model's files were changed after their first use.",
}
TABLE = "CREATE TABLE IF NOT EXISTS models (name TEXT PRIMARY KEY, data TEXT NOT NULL)"


def bad(text: str) -> DataError:
    return DataError("invalid_model", f"{MESSAGES['invalid_model']} {text}")


def missing(text: str = "") -> DataError:
    return DataError("model_missing", f"{MESSAGES['model_missing']} {text}".strip())


def changed() -> DataError:
    return DataError("model_changed", MESSAGES["model_changed"])


def stamp(found: os.stat_result) -> list[int]:
    return [found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns]


class Models:
    def __init__(self, data: Path, store):
        self.root = data / "models"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.store = store
        self.busy = asyncio.Lock()  # one folder is hashed at a time
        store.db.execute(TABLE)

    def path(self, name: str) -> Path:
        return self.root / name

    def _saved(self, name: str) -> dict | None:
        row = self.store.db.execute("SELECT data FROM models WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else None

    def _look(self, name: str, here: int) -> dict:
        """What identifies the folder and its files, without reading the large ones."""
        files = {}
        for file in sorted(os.listdir(here)):
            if not FILE.fullmatch(file):
                raise bad("It holds a file of a kind that is not allowed.")
            found = os.stat(file, dir_fd=here, follow_symlinks=False)
            if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1 or found.st_mode & 0o111:
                raise bad("It may hold only plain files that are not executable.")
            files[file] = stamp(found)
        if "config.json" not in files or not any(f.endswith(".safetensors") for f in files):
            raise missing("It needs config.json and at least one .safetensors file.")
        if RELEASED not in files:
            raise missing("It needs released.txt with its release date as YYYY-MM-DD.")
        if len(files) > MAX_FILES or sum(s[2] for s in files.values()) > MAX_BYTES:
            raise bad("It holds over 64 files or 40 GiB.")
        own = os.fstat(here)
        return {"folder": [own.st_dev, own.st_ino], "files": files,
                "released": self._released(here)}  # fmt: skip

    @staticmethod
    def _released(here: int) -> str:
        with open(os.open(RELEASED, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=here), "rb") as file:
            text = file.read(100).decode("ascii", "replace").strip()
        try:
            if not re.fullmatch(r"\d{4}-\d\d-\d\d", text) or text > today():
                raise ValueError
            date.fromisoformat(text)
        except ValueError:
            raise bad("released.txt must hold its release date as YYYY-MM-DD.") from None
        return text

    def look(self, name: str) -> tuple[dict, dict | None]:
        """(the folder as it is now, its saved entry). Refuses a folder that cannot be used."""
        saved = self._saved(name)
        try:
            with folder(self.root) as root, folder(name, root) as here:
                try:
                    now = self._look(name, here)
                except (DataError, OSError):
                    if saved:  # it could be used before
                        raise changed() from None
                    raise
        except FileNotFoundError:
            raise missing() from None
        except OSError:
            raise bad("It cannot be read.") from None
        if saved and any(saved[k] != now[k] for k in now):
            raise changed()
        return now, saved

    async def pin(self, name: str) -> dict:
        """The model's {name, id, released}. Reads all of it the first time."""
        _, saved = self.look(name)
        if not saved:
            async with self.busy:  # who waited here finds the entry of the one before
                now, saved = self.look(name)
                saved = saved or await self._register(name, now)
        return {"name": name, "id": saved["id"], "released": saved["released"]}

    async def _register(self, name: str, now: dict) -> dict:
        try:
            saved = now | {"id": await in_thread(self._hash, name, now)}
            same = self.look(name)[0] == now
        except (OSError, DataError):
            same = False
        if not same:
            raise changed()
        with self.store.db:
            self.store.db.execute("INSERT INTO models VALUES (?, ?)", (name, json.dumps(saved)))
        return saved

    def verify(self, pinned: dict):
        """Raises if the folder is not the one a run was started with."""
        _, saved = self.look(pinned["name"])
        if not saved or saved["id"] != pinned["id"]:
            raise changed()

    def _hash(self, name: str, now: dict, stopping: threading.Event) -> str:
        total = hashlib.sha256()

        def frame(size: int):
            total.update(size.to_bytes(8, "big"))

        with folder(self.root) as root, folder(name, root) as here:
            for file, (_, _, size, *_) in now["files"].items():
                frame(len(file))
                total.update(file.encode())
                frame(size)
                descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=here)
                with open(descriptor, "rb", buffering=0) as content:
                    while chunk := content.read(CHUNK):
                        if stopping.is_set():
                            raise Cancelled
                        total.update(chunk)
        return total.hexdigest()

    def available(self) -> list[dict]:
        """What the models that write a project may know: usable names, dates and their form."""
        found = []
        for path in sorted(self.root.iterdir()):
            try:
                if NAME.fullmatch(path.name):
                    now, _ = self.look(path.name)
                    config = json.loads((path / "config.json").read_bytes())
                    stored = config.get("quantization_config") or {}
                    found.append({
                        "name": path.name, "released": now["released"],
                        "architecture": config.get("architectures"),
                        "hidden_size": config.get("hidden_size"),
                        "stored_in_4bit": bool(stored.get("load_in_4bit")),
                    })  # fmt: skip
            except (DataError, OSError, ValueError, AttributeError):
                continue
        return found
