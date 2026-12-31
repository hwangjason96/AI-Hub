"""Runs inside the test sandbox: python -I -B run_tests.py RESULT_FD GATE_FD PROJECT

Reports counts on their own pipe, so that nothing a test prints is read as a result.
"""

import importlib
import json
import os
import sys
import unittest
from pathlib import Path


def names(root: Path) -> list[str]:
    files = sorted((root / "tests").rglob("test_*.py"))
    return [".".join(f.relative_to(root).with_suffix("").parts) for f in files]


def main():
    report, gate, root = int(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
    os.set_inheritable(report, False)
    os.write(report, b"started\n")
    # No project code runs until the hub has seen the limits in force.
    if os.read(gate, 1) != b"g":
        sys.exit(1)
    os.close(gate)
    sys.path.append(str(root))  # last, so a project file cannot replace a trusted module
    sys.argv = ["unittest"]
    suite, broken = unittest.TestSuite(), 0
    for name in names(root):
        try:
            module = importlib.import_module(name)
            suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(module))
        except (Exception, SystemExit):
            broken += 1
            print(f"Could not load {name}", file=sys.stderr)
            sys.excepthook(*sys.exc_info())
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    counts = {
        "ran": result.testsRun,
        "skipped": len(result.skipped),
        "failures": len(result.failures),
        "errors": len(result.errors) + broken,
        "unexpected": len(result.unexpectedSuccesses),
    }
    sys.stdout.flush()
    sys.stderr.flush()
    os.write(report, json.dumps(counts).encode() + b"\n")
    sys.exit(0 if result.wasSuccessful() and not broken else 1)


if __name__ == "__main__":
    main()
