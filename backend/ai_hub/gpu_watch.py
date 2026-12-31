"""Runs beside a GPU job, outside its sandbox: python -I -B gpu_watch.py [ONCE]

Prints one JSON line a second: {"card": its ID, "free": bytes, "used": bytes, "pids": [...]}. A process of its own, so that
a driver that hangs cannot hang the hub. The library answers in a millisecond, nvidia-smi in two seconds.
"""

import ctypes
import json
import sys
import time


class Memory(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in ("total", "free", "used")]


class Client(ctypes.Structure):
    _fields_ = [("pid", ctypes.c_uint), ("used", ctypes.c_ulonglong), ("gi", ctypes.c_uint),
                ("ci", ctypes.c_uint)]  # fmt: skip


MANY = 256


def read(nvml, card) -> dict:
    memory, count, clients = Memory(), ctypes.c_uint(MANY), (Client * MANY)()
    name = ctypes.create_string_buffer(96)
    if nvml.nvmlDeviceGetUUID(card, name, len(name)):
        raise OSError("no card")
    if nvml.nvmlDeviceGetMemoryInfo(card, ctypes.byref(memory)):
        raise OSError("no memory reading")
    if nvml.nvmlDeviceGetComputeRunningProcesses_v3(card, ctypes.byref(count), clients):
        raise OSError("no list of processes")
    pids = sorted({clients[i].pid for i in range(count.value)})
    return {"card": name.value.decode(), "free": memory.free, "used": memory.used, "pids": pids}


def main():
    nvml, card = ctypes.CDLL("libnvidia-ml.so.1"), ctypes.c_void_p()
    if nvml.nvmlInit_v2() or nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(card)):
        sys.exit(1)
    while True:
        print(json.dumps(read(nvml, card)), flush=True)
        if len(sys.argv) > 1:
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
