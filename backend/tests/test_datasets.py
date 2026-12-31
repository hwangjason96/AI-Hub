import json
import os
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from ai_hub import datasets
from ai_hub.datasets import DataError, Datasets, choose_split

from .base import new_id


def days(start, count):
    first = date.fromisoformat(start)
    return [(first + timedelta(n)).isoformat() for n in range(count)]


def table(dates, value=1.0):
    return "date,close\n" + "".join(f"{d},{value}\n" for d in dates)


class SplitTest(unittest.TestCase):
    def test_the_latest_month_with_ten_days_is_final(self):
        for name, dates, want in (
            ("ten", days("2026-10-01", 71), ("2026-11-01", "2026-12-01", "2027-01-01")),
            ("nine", days("2026-10-01", 70), ("2026-10-01", "2026-11-01", "2026-12-01")),
            ("january", days("2025-11-20", 60), ("2025-12-01", "2026-01-01", "2026-02-01")),
            ("old", days("1999-01-01", 80), ("1999-02-01", "1999-03-01", "1999-04-01")),
        ):
            with self.subTest(name):
                extra = {"2026-09-30"} if name == "nine" else set()  # something to train on
                self.assertEqual(tuple(choose_split(set(dates) | extra).values()), want)

    def test_missing_parts(self):
        december = days("2026-12-01", 20)
        for name, dates in {
            "short": days("2026-12-01", 9),
            "no validation month": december + days("2026-10-01", 31),
            "no training": december + days("2026-11-01", 30),
        }.items():
            with self.subTest(name), self.assertRaises(DataError) as caught:
                choose_split(set(dates))
            self.assertEqual(caught.exception.code, "data_missing")


class CaptureTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.data = Datasets(self.home)
        self.id = new_id()
        self.data.prepare([self.id])
        self.folder = self.home / "datasets" / self.id
        clock = patch.object(datasets, "today", lambda: "2026-12-31")
        clock.start()
        self.addCleanup(clock.stop)

    def put(self, name="SPY.csv", dates=None, text=None):
        (self.folder / name).write_text(text or table(dates or days("2026-09-01", 121)))

    async def capture(self):
        with tempfile.TemporaryDirectory(dir=self.home) as scratch:
            split, data_id = await self.data.capture(self.id, Path(scratch))
        return split, self.home / "snapshots" / data_id

    async def refused(self, code):
        with self.assertRaises(DataError) as caught:
            await self.capture()
        self.assertEqual(caught.exception.code, code, caught.exception.message)
        self.assertEqual(os.listdir(self.home / "snapshots"), [])
        return caught.exception.message

    @staticmethod
    def dates(folder):
        return {
            f.name: [line.split(",")[0] for line in f.read_text().splitlines()[1:]]
            for f in folder.iterdir()
        }

    async def test_partitions_hold_only_their_dates(self):
        self.put()
        self.put("NEW.csv", days("2026-12-05", 5))
        self.put("OLD.csv", ["2020-01-03", "2019-01-02"])
        quoted = 'date,note\r\n2026-09-02,"a, ""b""\nc"\r\n2026-12-02,secret\r\n'
        self.put("Q.csv", text=quoted)
        split, frozen = await self.capture()
        self.assertEqual(split, {"validation_start": "2026-11-01", "final_start": "2026-12-01",
                                 "end": "2027-01-01"})  # fmt: skip
        self.assertEqual(self.dates(frozen / "validation"), {"SPY.csv": days("2026-11-01", 30)})
        final = self.dates(frozen / "final")
        self.assertEqual(final["SPY.csv"], days("2026-12-01", 30))
        self.assertEqual(final["NEW.csv"], days("2026-12-05", 5))
        self.assertEqual({f.name for f in (frozen / "train").iterdir()},
                         {"SPY.csv", "OLD.csv", "Q.csv"})  # fmt: skip
        self.assertEqual((frozen / "train/Q.csv").read_text(),
                         'date,note\n2026-09-02,"a, ""b""\nc"\n')  # fmt: skip
        self.assertEqual((frozen / "train/OLD.csv").read_text(),
                         "date,close\n2020-01-03,1.0\n2019-01-02,1.0\n")  # fmt: skip
        self.assertEqual(self.dates(frozen / "train")["SPY.csv"], days("2026-09-01", 61))
        self.assertNotIn("secret", (frozen / "train/Q.csv").read_text())

    async def test_rows_after_the_final_month_are_left_out(self):
        with patch.object(datasets, "today", lambda: "2027-01-09"):
            self.put(dates=days("2026-09-01", 131))
            split, frozen = await self.capture()
        self.assertEqual(split["end"], "2027-01-01")
        for part in frozen.iterdir():
            self.assertFalse([d for d in self.dates(part)["SPY.csv"] if d > "2026-12-31"])

    async def test_the_same_data_is_kept_once_and_checked(self):
        self.put()
        split, first = await self.capture()
        self.assertEqual((await self.capture())[1], first)
        self.put(dates=days("2026-09-02", 120))
        self.assertNotEqual((await self.capture())[1], first)
        self.assertEqual(self.data.verify(first.name, split), first)
        with open(first / "final/SPY.csv", "a") as file:
            file.write("2026-12-31,5\n")
        with self.assertRaises(DataError):
            self.data.verify(first.name, split)
        self.data.tidy({first.name})
        self.assertEqual(os.listdir(self.home / "snapshots"), [first.name])

    async def test_invalid_files(self):
        good = table(days("2026-09-01", 121))
        for name, text in {
            "header": good.replace("date,", "day,"), "columns": good + "2026-12-02\n",
            "date": good + "2026-02-30,1\n", "format": good + "2026-1-02,1\n",
            "digits": good + "２026-01-02,1\n", "future": good + "2027-01-01,1\n",
            "empty": "date,close\n", "nothing": "\n", "quote": good + '2026-12-02,"x\n',
            "blank line": good + "\n2026-12-02,1\n",
        }.items():
            with self.subTest(name):
                self.put(text=text)
                message = await self.refused("invalid_data")
                self.assertIn("SPY.csv", message)
                self.assertNotIn(str(self.home), message)
        (self.folder / "SPY.csv").write_bytes(b"date,close\n2026-01-02,\xff\n")
        await self.refused("invalid_data")

    async def test_unsafe_entries(self):
        self.put()
        outside = self.home / "outside.csv"
        outside.write_text(table(days("2026-09-01", 121)))
        for name, make in {
            "link": lambda p: p.symlink_to(outside), "hard link": lambda p: p.hardlink_to(outside),
            "folder": lambda p: p.mkdir(), "pipe": os.mkfifo,
        }.items():
            with self.subTest(name):
                entry = self.folder / "X.csv"
                make(entry)
                await self.refused("invalid_data")
                entry.rmdir() if name == "folder" else entry.unlink()
        for name in ("notes.txt", "a b.csv", "é.csv", "x.csv.gz"):
            with self.subTest(name):
                self.put(name)
                await self.refused("invalid_data")
                (self.folder / name).unlink()
        for name, value in {"MAX_FILES": 0, "MAX_FILE": 10, "MAX_TOTAL": 10}.items():
            with self.subTest(name), patch.object(datasets, name, value):
                await self.refused("invalid_data")
        with patch.object(datasets, "SPARE", 1 << 60):
            await self.refused("disk_full")
        self.folder.rename(self.home / "away")
        await self.refused("data_missing")
        self.folder.symlink_to(self.home / "away")
        await self.refused("invalid_data")

    async def test_files_that_change_while_they_are_read(self):
        real = Datasets._stamp
        for name, act in {
            "edited": lambda: self.put(dates=days("2026-09-02", 120)),
            "added": lambda: self.put("NEW.csv"),
            "removed": lambda: (self.folder / "SPY.csv").unlink(),
        }.items():
            with self.subTest(name):
                for file in self.folder.iterdir():
                    file.unlink()
                self.put()
                calls = []

                def stamp(*args):
                    found = real(*args)
                    calls.append(1)
                    if len(calls) == 1:
                        act()
                    return found

                with patch.object(Datasets, "_stamp", staticmethod(stamp)):
                    await self.refused("data_changed")

    async def test_preview_shows_training_rows_only(self):
        self.assertIn("no usable data", (await self.data.preview(self.id))["notice"])
        self.put(dates=days("2026-09-01", 121))
        self.put("FINALONLY.csv", days("2026-12-05", 5))
        self.put("WIDE.csv", text="date," + "c" * 600 + "\n2026-09-01,1\n")
        preview = await self.data.preview(self.id)
        self.assertEqual(preview, {"files_left_out": 0, "training_files": [
            {"file": "SPY.csv", "rows": 61, "from": "2026-09-01", "to": "2026-10-31",
             "header": ["date", "close"], "first_rows": [["2026-09-01", "1.0"], ["2026-09-02", "1.0"]]},
            {"file": "WIDE.csv", "rows": 1, "from": "2026-09-01", "to": "2026-09-01",
             "header": "left out, too long", "first_rows": "left out, too long"}]})  # fmt: skip
        for number in range(60):
            self.put(f"{number:03}{'n' * 100}.csv", days("2026-09-01", 1))
        preview = await self.data.preview(self.id)
        self.assertGreater(preview["files_left_out"], 0)
        self.assertLessEqual(len(json.dumps(preview, ensure_ascii=False).encode()), 8192)
        self.put("notes.txt")
        self.assertEqual(list(await self.data.preview(self.id)), ["notice"])
        self.assertEqual(sorted(os.listdir(self.home)), ["datasets", "snapshots"])
        self.assertEqual(os.listdir(self.home / "snapshots"), [])

    async def test_cancelling_ends_the_reading(self):
        self.put(dates=days("1900-01-01", 46000))
        stopping = threading.Event()
        stopping.set()
        with tempfile.TemporaryDirectory(dir=self.home) as scratch:
            with self.assertRaises(datasets.Cancelled):
                self.data._capture(self.id, Path(scratch), stopping)
