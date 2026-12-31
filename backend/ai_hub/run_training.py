"""Runs inside the training sandbox: python -I -B run_training.py ARGUMENTS

Calls train() or score() in the project's train.py. Results go through a pipe of their own as JSON
lines, and the weights through another, so nothing the project prints is read as a result.
"""

import importlib
import json
import math
import os
import stat
import sys
import traceback
from pathlib import Path

MAX_STEP = 2**53 - 1
MAX_POINTS = 10_000


def number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError
    value = float(value)  # an integer can be too large for this
    if not math.isfinite(value):
        raise ValueError
    return value


def full(path: str) -> bool:
    found = os.statvfs(path)
    return found.f_bavail == 0


def main():
    given = json.loads(sys.argv[1])
    out, gate, weights_out = given["report"], given["gate"], given["weights_out"]
    for fd in (out, weights_out):
        if fd is not None:
            os.set_inheritable(fd, False)

    def send(**record):
        os.write(out, json.dumps(record, separators=(",", ":")).encode() + b"\n")

    sizes = {}
    for path in given["writable"]:
        found = os.statvfs(path)
        sizes[path] = found.f_blocks * found.f_frsize
    send(started=sizes)
    keywords = {}
    if given["gpu"]:
        try:  # if memory runs out, the kernel ends this job before the hub
            Path("/proc/self/oom_score_adj").write_text("1000")
        except OSError:
            pass
        keywords = {"device": "cuda:0", "base_model": Path("/model") if given["base"] else None}
    # No project code runs until the hub has seen the limits in force.
    if os.read(gate, 1) != b"g":
        sys.exit(1)
    os.close(gate)
    sys.path.append("/project")  # last, so a project file cannot replace a trusted module
    sys.argv = ["train.py"]
    try:
        module = importlib.import_module("train")
        if given["phase"] == "train":
            train(module, given, send, weights_out, keywords)
        else:
            value = module.score(
                given["settings"], Path("/data"), Path("/weights"), given["eval_start"], **keywords
            )
            try:
                send(score=number(value))
            except (ValueError, OverflowError):
                send(invalid="score")
                raise ValueError("score() must return one finite number") from None
    except BaseException as problem:
        traceback.print_exc()
        no_task = isinstance(problem, BlockingIOError) or "can't start new thread" in str(problem)
        if "/out" in given["writable"] and full("/out"):
            send(invalid="weights")
        elif no_task or full("/tmp") or no_video_memory(problem):
            send(invalid="limit")
        finish(1)
    finish(0)


def finish(code: int):
    """Leave at once: everything is reported, and a leftover thread must not hold the slot."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    os._exit(code)


def no_video_memory(problem: BaseException) -> bool:
    return any(kind.__name__ == "OutOfMemoryError" for kind in type(problem).__mro__)


def train(module, given, send, weights_out, keywords):
    last = count = 0

    def report(step, loss):
        nonlocal last, count
        try:
            loss = number(loss)
            if type(step) is not int or not last < step <= MAX_STEP or count >= MAX_POINTS:
                raise ValueError
        except (ValueError, OverflowError):
            send(invalid="report")
            raise ValueError(
                "report(step, loss) needs an increasing positive int and a finite Python number, "
                f"at most {MAX_POINTS} times"
            ) from None
        last, count = step, count + 1
        send(step=step, loss=loss)

    path = Path("/out/weights")
    if module.train(given["settings"], Path("/data"), report, path, **keywords) is not None:
        raise TypeError("train() must return None")
    file = None
    try:
        if os.listdir("/out") == ["weights"]:
            file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        pass
    found = os.fstat(file) if file is not None else None
    if not found or not stat.S_ISREG(found.st_mode) or found.st_nlink != 1 or not found.st_size:
        send(invalid="weights")
        raise ValueError("train() must write one regular, nonempty file to the weights path")
    send(export=True)
    while chunk := os.read(file, 1 << 20):
        view = memoryview(chunk)
        while view:
            view = view[os.write(weights_out, view) :]
    os.close(weights_out)
    send(trained=True)


if __name__ == "__main__":
    main()
