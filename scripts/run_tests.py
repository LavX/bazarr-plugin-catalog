#!/usr/bin/env python3
"""Run the unittest suite and fail on any unexpected skipped tests."""

from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_suite(
    *,
    start_dir: str = "tests",
    pattern: str = "test*.py",
    targets: list[str] | None = None,
    allow_skips: set[str] | None = None,
    verbosity: int = 1,
) -> tuple[unittest.TestResult, list[tuple[str, str]]]:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    loader = unittest.defaultTestLoader
    if targets:
        suite = loader.loadTestsFromNames(targets)
    else:
        suite = loader.discover(start_dir=str(ROOT / start_dir), pattern=pattern)
    runner = unittest.TextTestRunner(verbosity=verbosity)
    result = runner.run(suite)
    allowed = allow_skips or set()
    unexpected = [(test.id(), reason) for test, reason in result.skipped if test.id() not in allowed]
    return result, unexpected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run unittest suite and fail on unexpected skipped tests.")
    parser.add_argument("--start-dir", default="tests", help="Directory for test discovery (default: tests).")
    parser.add_argument("--pattern", default="test*.py", help="Filename pattern for discovery (default: test*.py).")
    parser.add_argument(
        "--allow-skip",
        action="append",
        default=[],
        metavar="TEST_ID",
        help="Exact unittest test id permitted to skip (may be repeated).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose unittest output.")
    parser.add_argument("targets", nargs="*", help="Optional dotted test module/class/method names to run.")
    args = parser.parse_args(argv)

    allowed = set(args.allow_skip)
    result, unexpected = run_suite(
        start_dir=args.start_dir,
        pattern=args.pattern,
        targets=list(args.targets),
        allow_skips=allowed,
        verbosity=2 if args.verbose else 1,
    )

    if result.testsRun == 0:
        sys.stderr.write("ERROR: test runner executed 0 tests.\n")
        return 1

    if unexpected:
        sys.stderr.write(
            f"\nERROR: {len(unexpected)} unexpected skipped test(s) detected "
            "(all plugin and SDK tests must execute in CI):\n"
        )
        for test_id, reason in sorted(unexpected):
            sys.stderr.write(f"  - {test_id}: {reason}\n")
        return 1

    if not result.wasSuccessful():
        return 1

    allowed_skipped = len(result.skipped)
    executed = result.testsRun - allowed_skipped
    sys.stdout.write(
        f"Summary: {result.testsRun} discovered, {executed} executed, "
        f"{allowed_skipped} allowlisted skip(s), 0 unexpected skips.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
