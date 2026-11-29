"""Run the unit suite across worker processes.

    python -m tests._parallel          # one worker per CPU
    python -m tests._parallel -j 4

Runs the same modules and test ids as `python -m unittest discover tests` and fails when that would fail. Each
worker imports and runs whole modules, so setUpModule/setUpClass behave as in a serial run and two modules never
share a process at the same time. Workers load modules by name: Python 3.12 IsolatedAsyncioTestCase instances hold
a contextvars.Context and cannot be pickled, which rules out runners that send test objects to workers.
"""
import argparse
import multiprocessing
import os
import sys
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from io import StringIO
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def _run_module(name: str) -> tuple[str, int, int, list[str], float]:
    start = time.perf_counter()
    suite = unittest.defaultTestLoader.loadTestsFromName(name)
    # buffer=True keeps passing tests quiet and attaches captured output to failures.
    result = unittest.TextTestRunner(stream=StringIO(), verbosity=0, buffer=True).run(suite)
    report = [
        f"{unittest.TextTestResult.separator1}\n{label}: {result.getDescription(test)}\n"
        f"{unittest.TextTestResult.separator2}\n{trace}"
        for label, items in (("ERROR", result.errors), ("FAIL", result.failures))
        for test, trace in items
    ]
    report += [f"UNEXPECTED SUCCESS: {result.getDescription(test)}" for test in result.unexpectedSuccesses]
    return name, result.testsRun, len(result.skipped), report, time.perf_counter() - start


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m tests._parallel", description=__doc__.split("\n")[0])
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1, help="worker processes")
    parser.add_argument("--durations", type=int, default=0, metavar="N", help="show the N slowest modules")
    args = parser.parse_args()

    # `discover tests` imports tests/test*.py as top-level modules with tests/ on sys.path; spawned workers
    # inherit this path. Discovery would also descend into subpackages, which this glob would silently skip.
    subpackages = sorted(str(path.parent.relative_to(TESTS)) for path in TESTS.glob("*/__init__.py"))
    if subpackages:
        parser.error(f"test subpackages are not supported (tests are flat, see tests/AGENTS.md): {subpackages}")
    sys.path.insert(0, str(TESTS))
    names = sorted(path.stem for path in TESTS.glob("test*.py"))

    start = time.perf_counter()
    tests_run = skipped = 0
    reports: list[str] = []
    durations: list[tuple[float, str]] = []
    # A worker that dies (segfault, os._exit) raises BrokenProcessPool here instead of hanging the run.
    workers = max(1, min(args.jobs, len(names)))
    with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        for future in as_completed([pool.submit(_run_module, name) for name in names]):
            name, count, skips, report, duration = future.result()
            tests_run += count
            skipped += skips
            reports += report
            durations.append((duration, name))
            sys.stderr.write("F" if report else ".")
            sys.stderr.flush()
    elapsed = time.perf_counter() - start

    print("\n", file=sys.stderr)
    for report in reports:
        print(report, file=sys.stderr)
    if args.durations:
        print("Slowest modules:", file=sys.stderr)
        for duration, name in sorted(durations, reverse=True)[:args.durations]:
            print(f"  {duration:6.2f}s  {name}", file=sys.stderr)
    print(unittest.TextTestResult.separator2, file=sys.stderr)
    print(f"Ran {tests_run} tests in {elapsed:.3f}s across {args.jobs} workers\n", file=sys.stderr)
    outcome = f"FAILED (problems={len(reports)})" if reports else "OK"
    print(f"{outcome}{f' (skipped={skipped})' if skipped else ''}", file=sys.stderr)
    return 1 if reports else 0


if __name__ == "__main__":
    sys.exit(main())
