"""The Git repos under ~/networks, one per project.

A repo is built in ~/networks/.staging/<project_id> and appears under its final name by an
atomic rename. Every folder is opened without following symlinks and then used through its
descriptor, so replacing one with a link cannot redirect a write or a delete.
"""

import ctypes
import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

STAGING = ".staging"
MARKER = "ai-hub-project-id"  # inside .git
GIT_TIMEOUT = 20
FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
RENAME_NOREPLACE = 1

libc = ctypes.CDLL(None, use_errno=True)


class NameTaken(Exception):
    pass


@contextmanager
def folder(path, within: int | None = None):
    fd = os.open(path, FOLDER, dir_fd=within)
    try:
        yield fd
    finally:
        os.close(fd)


def make_folder(path, within: int | None = None):
    try:
        os.mkdir(path, 0o700, dir_fd=within)
    except FileExistsError:
        pass  # opening it afterwards refuses anything but a real folder


def rename_new(source: str, source_fd: int, target: str, target_fd: int):
    """Rename without ever replacing something already at the target."""
    if libc.renameat2(
        source_fd, os.fsencode(source), target_fd, os.fsencode(target), RENAME_NOREPLACE
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def sync_tree(fd: int):
    for _, _, files, here in os.fwalk(".", dir_fd=fd):
        for name in files:
            file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=here)
            try:
                os.fsync(file)
            finally:
                os.close(file)
        os.fsync(here)


class Repos:
    def __init__(self, root: Path, git: str):
        self.root = root
        self.git = git

    def check(self, project_id: str, name: str):
        """Before anything is reserved: is the name free, and are the folders sound?"""
        make_folder(self.root)
        with folder(self.root) as root:
            if name.lower() in (entry.lower() for entry in os.listdir(root)):
                raise NameTaken
            make_folder(STAGING, root)
            with folder(STAGING, root) as staging:
                # Whatever is there now is not ours. After this check, it would be.
                if project_id in os.listdir(staging):
                    raise FileExistsError("unknown folder in .staging")

    def build(self, project_id: str, name: str):
        with folder(self.root) as root, folder(STAGING, root) as staging:
            os.mkdir(project_id, 0o700, dir_fd=staging)
            with folder(project_id, staging) as repo:
                self._init(repo)
                self._mark(repo, project_id)
                self._verify(repo, project_id)
                sync_tree(repo)
                here = os.stat(project_id, dir_fd=staging, follow_symlinks=False)
                if not os.path.samestat(here, os.fstat(repo)):
                    raise ValueError("the staging folder was replaced")
                try:
                    self._place(project_id, staging, name, root)
                except FileExistsError:
                    raise NameTaken from None

    def settle(self, project_id: str, name: str) -> bool:
        """True if the finished repo is in place. Otherwise remove what was half made.

        Raises, changing nothing, if it cannot tell or cannot clean up.
        """
        try:
            root = os.open(self.root, FOLDER)
        except FileNotFoundError:
            return False
        try:
            placed = self._placed(root, project_id, name)
            try:
                staging = os.open(STAGING, FOLDER, dir_fd=root)
            except FileNotFoundError:
                staging = None
            if staging is not None:
                try:
                    if not placed:
                        self._discard(project_id, staging)
                    os.fsync(staging)
                finally:
                    os.close(staging)
            os.fsync(root)
            return placed
        finally:
            os.close(root)

    def _placed(self, root: int, project_id: str, name: str) -> bool:
        try:
            with folder(name, root) as repo:
                return self._marker(repo) == project_id
        except (FileNotFoundError, NotADirectoryError):  # the second includes symlinks
            return False

    def _discard(self, project_id: str, staging: int):
        try:
            shutil.rmtree(project_id, dir_fd=staging)
        except FileNotFoundError:
            pass

    def _place(self, project_id: str, staging: int, name: str, root: int):
        rename_new(project_id, staging, name, root)

    def _run(self, repo: int, *args: str) -> str:
        # Your own Git settings, identity and GIT_* variables stay out of it.
        return subprocess.run(
            [self.git, *args],
            cwd=f"/proc/self/fd/{repo}",
            env={
                "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/nonexistent",
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            },
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT, check=True, text=True,
        ).stdout  # fmt: skip

    def _init(self, repo: int):
        self._run(repo, "init", "--quiet", "--template=", "--initial-branch=main", ".")

    def _mark(self, repo: int, project_id: str):
        with folder(".git", repo) as git:
            file = os.open(
                MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600, dir_fd=git
            )
            with open(file, "w") as out:
                out.write(project_id + "\n")

    def _marker(self, repo: int) -> str | None:
        with folder(".git", repo) as git:
            if MARKER not in os.listdir(git):
                return None
            file = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=git)
            with open(file, errors="replace") as text:
                return text.read(100).strip()

    def _verify(self, repo: int, project_id: str):
        # Git would print another path if it had fallen back to a repo further up.
        found = self._run(repo, "rev-parse", "--is-inside-work-tree", "--git-dir")
        if found.split() != ["true", ".git"] or self._marker(repo) != project_id:
            raise ValueError("the new repo is not valid")
