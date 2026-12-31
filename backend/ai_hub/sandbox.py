"""Bubblewrap command lines for the three CLIs.

Inside, a CLI sees a read-only system, an empty read-only working folder (/chat),
this chat's own private folder as its home, and its own login. The rest of the real
home, the other chats and the other CLIs' logins do not exist there.
"""

from pathlib import Path

ETC = (
    "ssl", "ca-certificates", "resolv.conf", "hosts", "nsswitch.conf",
    "passwd", "group", "localtime", "ld.so.cache",
)  # fmt: skip


def wrap(
    bwrap: str,
    *,
    home: Path,
    state: Path,
    cwd: Path,
    binary: str,
    mounts: list[str],
    env: dict[str, str],
    args: list[str],
) -> list[str]:
    cmd = [
        bwrap, "--unshare-all", "--share-net", "--die-with-parent", "--new-session",
        "--clearenv",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/sbin", "/sbin",
        "--symlink", "usr/lib", "/lib",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
    ]  # fmt: skip
    for name in ETC:
        cmd += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    cmd += ["--bind", str(state), str(home)]
    cmd += mounts
    cmd += ["--ro-bind", str(Path(binary).resolve()), "/opt/cli"]
    cmd += ["--ro-bind", str(cwd), "/chat", "--chdir", "/chat"]
    cmd += ["--remount-ro", "/"]
    for key, value in {
        "HOME": str(home), "PATH": "/usr/bin", "LANG": "C.UTF-8", **env,
    }.items():  # fmt: skip
        cmd += ["--setenv", key, value]
    return cmd + ["--", "/opt/cli", *args]


def login_folder(home: Path, name: str) -> Path:
    """Where a CLI finds its real login folder, apart from its own private one."""
    return home / ".login" / name


def login_mounts(login: Path, keep: set[str], inside: Path) -> list[str]:
    """Expose a CLI's real login folder with everything but the login itself masked.

    The folder must be mounted whole and writable because the CLIs refresh a login
    by renaming a new file over the old one, under a lock beside it. Mounting just the
    file would lose the refreshed login and sign the user out. It is mounted away from
    the CLI's own folder, so that nothing but a refresh writes to it.
    """
    out = ["--bind", str(login), str(inside)]
    for entry in sorted(login.iterdir()):
        name = entry.name
        if name in keep or name.endswith((".lock", ".lock.owner")):
            continue
        # Half-written files. One could vanish before bwrap starts, and masking a missing
        # path would create it in the real folder.
        if ".tmp." in name or name.startswith(".auth-"):
            continue
        if entry.is_symlink():
            continue  # its target is not mounted, so it dangles inside
        if entry.is_dir():
            out += ["--tmpfs", str(inside / name)]
        else:
            out += ["--ro-bind", "/dev/null", str(inside / name)]
    return out
