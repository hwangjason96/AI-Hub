"""Dated CSV files that Jason supplies per project, and their split by date.

The hub, not the project, decides who may see which rows. It copies the files, reads the date in
every row, and writes separate files for training, validation and the final month. A sandbox only
ever gets the folders of the partitions its phase may read.
"""

import asyncio
import csv
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

from .agents import shown
from .repos import folder, make_folder, rename_new, sync_tree

NAME = re.compile(r"[A-Za-z0-9._-]+\.csv")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
MAX_FILES = 10_000
MAX_FILE = 64 << 20
MAX_TOTAL = 2 << 30
SPARE = 5 << 30  # always left free on the data disk
MIN_DAYS = 10  # a month with fewer observed days is not a month to score
PARTS = ("train", "validation", "final")
CHUNK = 1 << 20
PREVIEW_FILE, PREVIEW_ALL = 512, 8192

MESSAGES = {
    "data_missing": "There is no data to train on.",
    "invalid_data": "A data file is not valid.",
    "data_changed": "The data files changed while they were being read. Try again.",
    "disk_full": "There is not enough free disk space.",
}


class DataError(Exception):
    def __init__(self, code: str, message: str | None = None):
        super().__init__(code)
        self.code, self.message = code, message or MESSAGES[code]


class Cancelled(Exception):
    pass


def today() -> str:
    return datetime.now(UTC).date().isoformat()


def month_before(start: str) -> str:
    year, month = int(start[:4]), int(start[5:7])
    return f"{year - 1:04}-12-01" if month == 1 else f"{year:04}-{month - 1:02}-01"


def month_after(start: str) -> str:
    year, month = int(start[:4]), int(start[5:7])
    return f"{year + 1:04}-01-01" if month == 12 else f"{year:04}-{month + 1:02}-01"


def choose_split(days: set[str]) -> dict:
    """The latest month with enough observed days is final, the one before it validation."""
    months = defaultdict(int)
    for day in days:
        months[day[:7]] += 1
    full = [month for month, count in months.items() if count >= MIN_DAYS]
    if not full:
        raise DataError("data_missing", f"No month has data on at least {MIN_DAYS} days.")
    final = max(full) + "-01"
    start = month_before(final)
    if start[:7] not in months:
        raise DataError("data_missing", f"There is no data for {start[:7]}, the month to validate on.")
    if min(days) >= start:
        raise DataError("data_missing", f"There is no data before {start} to train on.")
    return {"validation_start": start, "final_start": final, "end": month_after(final)}


def part_of(day: str, split: dict) -> str | None:
    if day < split["validation_start"]:
        return "train"
    if day < split["final_start"]:
        return "validation"
    return "final" if day < split["end"] else None


async def in_thread(work, *args):
    """Run work(*args, stopping) in a thread. When cancelled, ask it to stop and wait for it."""
    stopping = threading.Event()
    running = asyncio.ensure_future(asyncio.to_thread(work, *args, stopping))
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        stopping.set()
        await asyncio.wait({running})
        if not running.cancelled():
            running.exception()
        raise


def rows(path: Path, name: str, stopping: threading.Event):
    """The header and then every row of a CSV, with its date checked."""
    latest, seen = today(), set()

    def bad(text):
        return DataError("invalid_data", f"{shown(name)}, line {reader.line_num}: {text}")

    with open(path, encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file, strict=True)
        try:
            header = next(reader, None)
            if not header or header[0] != "date":
                raise bad("the first column must be named date.")
            yield header
            count = 0
            for row in reader:
                count += 1
                if count % 10_000 == 0 and stopping.is_set():
                    raise Cancelled
                if len(row) != len(header):
                    raise bad("this row has a different number of columns.")
                day = row[0]
                if day not in seen:
                    try:
                        if not DAY.fullmatch(day):
                            raise ValueError
                        date.fromisoformat(day)
                    except ValueError:
                        raise bad("the date is not a real YYYY-MM-DD date.") from None
                    if day > latest:
                        raise bad("the date is in the future.")
                    seen.add(day)
                yield row
            if not count:
                raise bad("the file has no rows.")
        except UnicodeDecodeError:
            raise DataError("invalid_data", f"{shown(name)} is not UTF-8 text.") from None
        except csv.Error:
            raise bad("this is not standard CSV.") from None


def digest(root: Path, split: dict, parts: tuple[str, ...] = PARTS) -> str:
    """One hash over the split and every file, each part framed by its length."""
    total = hashlib.sha256()

    def frame(size: int):
        total.update(size.to_bytes(8, "big"))

    text = json.dumps(split, sort_keys=True).encode()
    frame(len(text))
    total.update(text)
    for part in parts:
        for name in sorted(os.listdir(root / part)):
            path = f"{part}/{name}".encode()
            frame(len(path))
            total.update(path)
            with folder(root / part) as here:
                file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=here)
            with open(file, "rb") as content:
                frame(os.fstat(content.fileno()).st_size)
                while chunk := content.read(CHUNK):
                    total.update(chunk)
    return total.hexdigest()


def comparison(root: Path, split: dict) -> str:
    """One hash over what a validation score depends on. It says nothing about the final month."""
    return digest(root, {"validation_start": split["validation_start"]}, PARTS[:2])


class Datasets:
    def __init__(self, data: Path):
        self.data = data
        self.root = data / "datasets"
        self.snapshots = data / "snapshots"
        for path in (self.root, self.snapshots):
            path.mkdir(mode=0o700, exist_ok=True)
        for left in data.glob("preview-*"):  # from a hub that died
            shutil.rmtree(left, ignore_errors=True)

    def prepare(self, project_ids: list[str]):
        """Every project has a folder to put files in."""
        with folder(self.root) as root:
            for project_id in project_ids:
                make_folder(project_id, root)

    def need_space(self, wanted: int):
        if shutil.disk_usage(self.data).free < SPARE + wanted:
            raise DataError("disk_full")

    async def capture(self, project_id: str, scratch: Path) -> tuple[dict, str]:
        """Freeze the project's data. Returns the split and the ID of the snapshot."""
        return await in_thread(self._capture, project_id, scratch)

    async def preview(self, project_id: str) -> dict:
        """What models may know about the data: training rows only. Never fails a task."""
        try:
            with self._private() as scratch:
                return await in_thread(self._preview, project_id, scratch)
        except DataError as problem:
            state = "has no usable data yet" if problem.code == "data_missing" else "cannot be read"
        except OSError:
            state = "cannot be read"
        return {"notice": f"The project's data folder {state}."}

    async def comparison(self, project_id: str) -> tuple[str, str]:
        """The comparison hash of the data as it is now, and the first day to validate on."""
        with self._private() as scratch:
            split, parts = await in_thread(self._split, project_id, scratch)
            return await asyncio.to_thread(comparison, parts, split), split["validation_start"]

    async def training_part(self, project_id: str, scratch: Path) -> tuple[Path, str]:
        split, parts = await in_thread(self._split, project_id, scratch)
        for part in PARTS[1:]:
            shutil.rmtree(parts / part)
        return parts / PARTS[0], split["validation_start"]

    @contextmanager
    def _private(self):
        with tempfile.TemporaryDirectory(
            dir=self.data, prefix="preview-", ignore_cleanup_errors=True
        ) as scratch:
            yield Path(scratch)

    def verify(self, data_id: str, split: dict) -> Path:
        path = self.snapshots / data_id
        try:
            if digest(path, split) == data_id:
                return path
        except OSError:
            pass
        raise DataError("data_changed", "The saved copy of this run's data was changed.")

    def tidy(self, used: set[str]):
        for name in os.listdir(self.snapshots):
            if name not in used:
                shutil.rmtree(self.snapshots / name)

    def _capture(self, project_id: str, scratch: Path, stopping) -> tuple[dict, str]:
        split, parts = self._split(project_id, scratch, stopping)
        data_id = digest(parts, split)
        with folder(parts) as here:
            sync_tree(here)
        with folder(scratch) as source, folder(self.snapshots) as target:
            try:
                rename_new(parts.name, source, data_id, target)
            except FileExistsError:
                self.verify(data_id, split)
            os.fsync(target)
        return split, data_id

    def _split(self, project_id: str, scratch: Path, stopping) -> tuple[dict, Path]:
        raw, parts = scratch / "raw", scratch / "parts"
        raw.mkdir()
        names = self._copy(project_id, raw, stopping)
        days = set()
        for name in names:
            found = rows(raw / name, name, stopping)
            next(found)
            days.update(row[0] for row in found)
        split = choose_split(days)
        for part in PARTS:
            (parts / part).mkdir(parents=True)
        for name in names:
            self._filter(raw / name, name, parts, split, stopping)
        shutil.rmtree(raw)
        return split, parts

    def _copy(self, project_id: str, raw: Path, stopping) -> list[str]:
        """A private copy of the folder, refusing anything but plain files that hold still."""
        missing = DataError(
            "data_missing", f"Put dated CSV files in datasets/{project_id} in the hub's data folder."
        )
        try:
            with folder(self.root) as root, folder(project_id, root) as source:
                return self._copy_from(source, raw, missing, stopping)
        except FileNotFoundError:
            raise missing from None
        except NotADirectoryError:
            raise DataError("invalid_data", "The project's data folder is not a folder.") from None

    def _copy_from(self, source: int, raw: Path, missing: DataError, stopping) -> list[str]:
        names = sorted(os.listdir(source))
        if not names:
            raise missing
        if len(names) > MAX_FILES:
            raise DataError("invalid_data", f"There are more than {MAX_FILES:,} data files.")
        for name in names:
            if not NAME.fullmatch(name):
                raise DataError("invalid_data", f"{shown(name)} is not a CSV file with a plain name.")
        stamps = {name: self._stamp(name, source) for name in names}
        total = sum(size for _, size, _, _ in stamps.values())
        if total > MAX_TOTAL:
            raise DataError("invalid_data", "The data files are over 2 GiB together.")
        self.need_space(2 * total)
        for name, stamp in stamps.items():
            try:
                file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                               dir_fd=source)  # fmt: skip
            except OSError:
                raise DataError("data_changed") from None
            with open(file, "rb") as content, open(raw / name, "xb") as out:
                left = stamp[1]
                while chunk := content.read(CHUNK):
                    left -= len(chunk)
                    if left < 0:
                        raise DataError("data_changed")
                    if stopping.is_set():
                        raise Cancelled
                    out.write(chunk)
        try:
            now = {name: self._stamp(name, source) for name in sorted(os.listdir(source))}
        except (OSError, DataError):
            now = None
        if now != stamps or any((raw / n).stat().st_size != s[1] for n, s in stamps.items()):
            raise DataError("data_changed")
        return names

    @staticmethod
    def _stamp(name: str, source: int) -> tuple:
        try:
            found = os.stat(name, dir_fd=source, follow_symlinks=False)
        except FileNotFoundError:
            raise DataError("data_changed") from None
        if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
            raise DataError("invalid_data", f"{shown(name)} is a link or not a regular file.")
        if found.st_size > MAX_FILE:
            raise DataError("invalid_data", f"{shown(name)} is over 64 MiB.")
        return found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns

    @staticmethod
    def _filter(path: Path, name: str, parts: Path, split: dict, stopping):
        writers, files = {}, []
        found = rows(path, name, stopping)
        header = next(found)
        try:
            for row in found:
                part = part_of(row[0], split)
                if not part:
                    continue
                if part not in writers:
                    files.append(open(parts / part / name, "x", encoding="utf-8", newline=""))
                    writers[part] = csv.writer(files[-1], lineterminator="\n")
                    writers[part].writerow(header)
                writers[part].writerow(row)
        finally:
            for file in files:
                file.close()

    def _preview(self, project_id: str, scratch: Path, stopping) -> dict:
        _, parts = self._split(project_id, scratch, stopping)
        shown_files, names = [], sorted(os.listdir(parts / "train"))
        room = PREVIEW_ALL - 100  # for the fields around the list
        for name in names:
            found = rows(parts / "train" / name, name, stopping)
            entry = {"file": name, "rows": 0, "from": None, "to": None, "header": next(found),
                     "first_rows": []}  # fmt: skip
            for row in found:
                entry["rows"] += 1
                entry["from"] = min(entry["from"] or row[0], row[0])
                entry["to"] = max(entry["to"] or row[0], row[0])
                if entry["rows"] <= 2:
                    entry["first_rows"].append(row)
            for field in ("first_rows", "header"):
                if size_of(entry) > PREVIEW_FILE:
                    entry[field] = "left out, too long"
            room -= size_of(entry) + 2
            if room < 0:
                break
            shown_files.append(entry)
        return {"training_files": shown_files, "files_left_out": len(names) - len(shown_files)}


def size_of(value) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())
