"""Every Git operation on a project repo during a task. Only the hub runs Git.

Work happens on objects and refs, never in a checkout, until a merge. All functions are
synchronous and safe to repeat: each checks where a ref is before moving it.
"""

import asyncio
import hashlib
import os
import stat
import subprocess
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from .agents import safe_path
from .repos import Repos, folder

ZERO = "0" * 40
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
MAIN = "refs/heads/main"
TIMEOUT = 60


class Changed(Exception):
    """The repo is not in the state this task left it in."""


class Unsafe(Exception):
    """The repo holds something other than regular files with plain paths."""


class TooLarge(Exception):
    """The files of a commit are over the limit together."""


class RepoError(Exception):
    """Git or the repo's files failed."""


def branch(task_id: str) -> str:
    return f"refs/heads/task/{task_id}"


def tag(task_id: str) -> str:
    return f"refs/tags/merge/{task_id}"


class Git:
    def __init__(self, repos: Repos, scratch: Path):
        self.repos = repos
        self.scratch = scratch
        # Per project: held while main moves, and while something relies on main and the checkout.
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    @contextmanager
    def open(self, project: tuple[str, str]):
        """The verified repo folder of (project_id, name)."""
        project_id, name = project
        try:
            with folder(self.repos.root) as root, folder(name, root) as repo:
                if self.repos._marker(repo) != project_id:
                    raise Changed("marker")
                yield repo
        except (FileNotFoundError, NotADirectoryError) as problem:
            raise Changed("folder") from problem
        except (OSError, subprocess.SubprocessError, ValueError) as problem:
            raise RepoError from problem

    def run(self, repo: int, *args: str, data: bytes = b"", env=None, codes=(0,)):
        done = subprocess.run(
            [
                self.repos.git, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "-c", "core.autocrlf=false", "-c", "gc.auto=0", "-c", "commit.gpgSign=false",
                "-c", "core.quotePath=false", *args,
            ],
            cwd=f"/proc/self/fd/{repo}",
            env={
                "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/nonexistent",
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_AUTHOR_NAME": "AI-Hub", "GIT_AUTHOR_EMAIL": "ai-hub@localhost",
                "GIT_COMMITTER_NAME": "AI-Hub", "GIT_COMMITTER_EMAIL": "ai-hub@localhost",
                # A .gitattributes file in the project cannot switch on filters or hide a diff.
                "GIT_ATTR_SOURCE": EMPTY_TREE, "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_OPTIONAL_LOCKS": "0",  # looking never blocks another Git command
                **(env or {}),
            },
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT,
        )  # fmt: skip
        if done.returncode not in codes:
            raise subprocess.CalledProcessError(done.returncode, "git " + args[0])
        return done

    def out(self, repo: int, *args: str, **kwargs) -> str:
        return self.run(repo, *args, **kwargs).stdout.decode().strip()

    def rev(self, repo: int, ref: str) -> str | None:
        return self.out(repo, "rev-parse", "--verify", "--quiet", ref, codes=(0, 1)) or None

    def move(self, repo: int, ref: str, old: str | None, new: str):
        """Take a ref from old to new. Fine if that already happened."""
        found = self.rev(repo, ref)
        if found == new:
            return
        if found != old:
            raise Changed(ref)
        self.run(repo, "update-ref", ref, new, old or ZERO)

    def clean(self, repo: int):
        """HEAD is on main, and nothing is modified, untracked or ignored."""
        if self.out(repo, "symbolic-ref", "--quiet", "HEAD", codes=(0, 1)) != MAIN:
            raise Changed("HEAD")
        if self.run(
            repo, "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"
        ).stdout:
            raise Changed("checkout")

    def tree(self, repo: int, commit: str) -> dict[str, tuple[str, str, int]]:
        """path -> (mode, blob, size)"""
        found = {}
        listing = self.run(repo, "ls-tree", "-r", "-z", "-l", "--full-tree", commit).stdout
        for entry in listing.split(b"\0")[:-1]:
            info, path = entry.split(b"\t", 1)
            mode, kind, blob, size = info.decode().split()
            if kind != "blob" or mode not in ("100644", "100755"):
                raise Unsafe
            try:
                name = path.decode()
            except UnicodeDecodeError:
                raise Unsafe from None
            if not safe_path(name):
                raise Unsafe
            found[name] = (mode, blob, int(size))
        return found

    def read(self, repo: int, blobs: list[str]) -> list[bytes]:
        data = self.run(repo, "cat-file", "--batch", data="".join(f"{b}\n" for b in blobs).encode())
        out, at, raw = [], 0, data.stdout
        for _ in blobs:
            end = raw.index(b"\n", at)
            size = int(raw[at:end].split()[2])
            out.append(raw[end + 1 : end + 1 + size])
            at = end + size + 2
        return out

    # What the workflow asks for

    def prepare(self, project, task_id: str) -> tuple[str | None, str]:
        """Check the repo. Returns main (None if unborn) and the task's base commit."""
        with self.open(project) as repo:
            self.clean(repo)
            main = self.rev(repo, MAIN)
            if self.rev(repo, branch(task_id)):
                raise Changed("branch")
            base = main
            if not base:
                empty = self.out(repo, "hash-object", "-w", "-t", "tree", "--stdin")
                base = self.out(repo, "commit-tree", empty, "-m", "Start of the project")
            self.tree(repo, base)
            return main, base

    def move_branch(self, project, task_id: str, old: str | None, new: str, main=None):
        with self.open(project) as repo:
            self.unlock(repo, "refs/heads/task", f"{task_id}.lock")
            if old and self.rev(repo, branch(task_id)) != new:
                self._untouched(repo, task_id, main, old)
            self.move(repo, branch(task_id), old, new)

    def untouched(self, project, task_id: str, main: str | None, head: str):
        """The repo is as this task left it."""
        with self.open(project) as repo:
            self._untouched(repo, task_id, main, head)

    def _untouched(self, repo: int, task_id: str, main: str | None, head: str):
        self.clean(repo)
        if self.rev(repo, MAIN) != main or self.rev(repo, branch(task_id)) != head:
            raise Changed("refs")

    def merged(self, project, wanted: tuple[str, ...]) -> tuple[str | None, set[str]]:
        """main of a clean repo, and which of these paths it has."""
        with self.open(project) as repo:
            self.clean(repo)
            main = self.rev(repo, MAIN)
            if not main:
                return None, set()
            found = set()
            for entry in self.run(repo, "ls-tree", "-z", main, "--", *wanted).stdout.split(b"\0")[:-1]:
                info, path = entry.split(b"\t", 1)
                if info.split()[1] == b"blob":  # not a folder of that name
                    found.add(path.decode())
            return main, found

    def tree_id(self, project, commit: str) -> str:
        with self.open(project) as repo:
            return self.out(repo, "rev-parse", "--verify", f"{commit}^{{tree}}")

    def restorable(self, project, head: str, task_id: str, target: str) -> str | None:
        """Why main cannot go back to this merge, as an API error code. None if it can."""
        with self.open(project) as repo:
            self.clean(repo)
            if self.rev(repo, MAIN) != head:
                return "stale_head"
            if self.rev(repo, tag(task_id)) != target:
                raise Changed("tag")
            self.tree(repo, target)
            same = self.out(repo, "rev-parse", f"{head}^{{tree}}", f"{target}^{{tree}}").split()
            return "no_change" if same[0] == same[1] else None

    def restore(self, project, parent: str, target: str, message: str) -> str:
        """A commit on top of parent with the content of an earlier commit. Moves no ref."""
        with self.open(project) as repo:
            self.tree(repo, target)
            if self.run(
                repo, "merge-base", "--is-ancestor", target, parent, codes=(0, 1)
            ).returncode:
                raise Changed("ancestry")
            tree = self.out(repo, "rev-parse", f"{target}^{{tree}}")
            return self.out(repo, "commit-tree", tree, "-p", parent, "-m", message)

    def files(
        self, project, commit: str, limit: int | None = None
    ) -> dict[str, tuple[str, bytes]]:
        """path -> (mode, content)"""
        with self.open(project) as repo:
            tree = self.tree(repo, commit)
            if limit is not None and sum(size for _, _, size in tree.values()) > limit:
                raise TooLarge
            contents = self.read(repo, [blob for _, blob, _ in tree.values()])
            return {
                path: (mode, content)
                for (path, (mode, _, _)), content in zip(tree.items(), contents)
            }

    def commit(self, project, parent: str, edits: dict[str, str | None], message: str) -> str:
        """A commit with exactly these edits on top of parent. Moves no ref."""
        with (
            self.open(project) as repo,
            tempfile.TemporaryDirectory(dir=self.scratch, prefix="scratch-") as scratch,
        ):
            before = self.tree(repo, parent)
            wanted, lines = {}, []
            for path, text in sorted(edits.items(), key=lambda item: item[1] is not None):
                old = before.get(path)
                if text is None:
                    wanted[path] = None
                    lines.append(f"0 {ZERO}\t{path}\0")
                    continue
                blob = self.out(
                    repo, "hash-object", "-w", "--no-filters", "--stdin", data=text.encode()
                )
                mode = old[0] if old else "100644"
                if old and old[1] == blob:
                    continue
                wanted[path] = (mode, blob)
                lines.append(f"{mode} {blob}\t{path}\0")
            env = {"GIT_INDEX_FILE": str(Path(scratch, "index"))}
            self.run(repo, "read-tree", parent, env=env)
            self.run(repo, "update-index", "-z", "--index-info", data="".join(lines).encode(),
                     env=env)  # fmt: skip
            tree = self.out(repo, "write-tree", env=env)
            commit = self.out(repo, "commit-tree", tree, "-p", parent, "-m", message)
            after = self.tree(repo, commit)
            changed = {
                path: after[path][:2] if path in after else None
                for path in before.keys() | after.keys()
                if before.get(path) != after.get(path)
            }
            if changed != wanted:
                raise ValueError("the new tree is not the requested one")
            return commit

    def diff(self, project, base: str, head: str) -> str:
        with self.open(project) as repo:
            done = self.run(
                repo, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                "--text", base, head,
            )  # fmt: skip
            return done.stdout.decode(errors="replace")

    def export(self, project, commit: str, target: Path, limit: int | None = None):
        """Plain files of a commit in a new folder, without Git metadata."""
        target.mkdir()
        for path, (mode, content) in self.files(project, commit, limit).items():
            file = target / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
            file.chmod(0o755 if mode == "100755" else 0o644)

    def before_merge(self, project, task_id: str, main: str | None, base: str, head: str):
        with self.open(project) as repo:
            self._untouched(repo, task_id, main, head)
            if self.rev(repo, tag(task_id)):
                raise Changed("tag")
            if self.run(
                repo, "merge-base", "--is-ancestor", main or base, head, codes=(0, 1)
            ).returncode:
                raise Changed("ancestry")

    def merge(self, project, task_id: str, main: str | None, head: str, started: float):
        """Finish a merge from any point an earlier attempt may have reached."""
        with self.open(project) as repo:
            for where, name in (
                (".", "index.lock"), (".", "HEAD.lock"), ("refs/heads", "main.lock"),
                ("refs/tags/merge", f"{task_id}.lock"),
            ):  # fmt: skip
                self.unlock(repo, where, name, started)
            found = self.rev(repo, MAIN)
            if found != head:
                if found != main:
                    raise Changed("main")
                try:
                    self.clean(repo)
                except Changed:
                    self.only_ours(repo, main, head)
                    if main:  # so that Git still knows which files head deletes
                        self.run(repo, "read-tree", main)
                    self.run(repo, "read-tree", "--reset", "-u", head)
                    self.only_ours(repo, head, head)
                    self.move(repo, MAIN, main, head)
                else:
                    if main:
                        self.run(repo, "merge", "--ff-only", "--quiet", head)
                    else:
                        self.run(repo, "read-tree", "--reset", "-u", head)
                        self.move(repo, MAIN, None, head)
            self.clean(repo)
            if self.rev(repo, MAIN) != head:
                raise Changed("main")
            self.move(repo, tag(task_id), None, head)

    def only_ours(self, repo: int, main: str | None, head: str):
        """After an interrupted checkout, every file must be its old or its new version."""
        if self.out(repo, "symbolic-ref", "--quiet", "HEAD", codes=(0, 1)) != MAIN:
            raise Changed("HEAD")
        old = self.tree(repo, main) if main else {}
        new = self.tree(repo, head)
        index, disk = {}, {}
        for entry in self.run(repo, "ls-files", "-s", "-z").stdout.split(b"\0")[:-1]:
            info, path = entry.split(b"\t", 1)
            mode, blob, stage = info.decode().split()
            if stage != "0":
                raise Changed("conflict")  # the hub only fast-forwards, so this is yours
            index[path.decode(errors="replace")] = (mode, blob)
        for here, folders, files, fd in os.fwalk(".", dir_fd=repo):
            if here == ".":
                folders.remove(".git")
            for name in [*files, *(f for f in folders if self._is_link(f, fd))]:
                path = os.path.normpath(os.path.join(here, name))
                disk[path] = self._on_disk(name, fd)
        for path in old.keys() | new.keys() | index.keys() | disk.keys():
            allowed = [side[path][:2] if path in side else None for side in (old, new)]
            if index.get(path) not in allowed or disk.get(path) not in allowed:
                raise Changed("checkout")

    @staticmethod
    def _is_link(name: str, fd: int) -> bool:
        return stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)

    @staticmethod
    def _on_disk(name: str, fd: int) -> tuple[str, str]:
        found = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(found.st_mode):
            return "other", ""
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        with open(file, "rb") as content:
            data = content.read()
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False)
        return "100755" if found.st_mode & 0o100 else "100644", blob.hexdigest()

    def drop_branch(self, project, task_id: str, expected: set[str]):
        with self.open(project) as repo:
            self.unlock(repo, "refs/heads/task", f"{task_id}.lock")
            found = self.rev(repo, branch(task_id))
            if found is None:
                return
            if found not in expected:
                raise Changed("branch")
            self.run(repo, "update-ref", "-d", branch(task_id), found)

    @staticmethod
    def unlock(repo: int, where: str, name: str, before: float | None = None):
        """Remove a lock left by a Git command that died with the hub.

        Task branches are the hub's alone. Other locks must predate this hub's start, so
        that one held by your own Git command is respected.
        """
        path = os.path.normpath(os.path.join(".git", where, name))
        try:
            found = os.stat(path, dir_fd=repo, follow_symlinks=False)
            if before is None or found.st_mtime < before:
                os.unlink(path, dir_fd=repo)
        except (FileNotFoundError, NotADirectoryError):
            pass
