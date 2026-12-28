"""Every check in one command, before pushing: format, lint, types and all tests.

    python tools/check.py          everything, about two minutes
    python tools/check.py --fast   without the tests that encode real video (what CI runs)

The tests run in several pytest processes side by side, because one after another they take over ten
minutes. Most files are one part; the slowest are dealt out over a few. At the end the results are
counted against what pytest collected, so a part that ran too little cannot look like a success.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PART_LIMIT = 300  # seconds: a part that hangs is stopped and reported, never waited for
SPLIT = {  # the slowest files, and into how many parts
    "tests/gui/test_gui_home.py": 5,
    "tests/gui/test_gui_window.py": 4,
    "tests/test_quarantine.py": 4,
    "tests/test_cli.py": 4,
    "tests/gui/test_gui_overview.py": 2,
    "tests/gui/test_gui_quarantine.py": 2,
    "tests/test_migrate.py": 2,
}
Part = tuple[str, list[str]]  # its name, and what to give pytest


def run(*command: str, limit: float = PART_LIMIT) -> tuple[int, str]:
    env = {**os.environ, "PYTHONUTF8": "1"}
    try:
        done = subprocess.run(
            [sys.executable, "-m", *command], cwd=REPO, env=env, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=limit, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return 1, f"stopped: it took longer than {limit:.0f} s"
    return done.returncode, done.stdout + done.stderr


def collect(choice: list[str]) -> list[str]:
    """The id of every test that is chosen."""
    code, out = run("pytest", "--collect-only", "-q", *choice)
    if code:
        sys.exit(f"The tests could not be collected:\n{out}")
    return [line.strip() for line in out.splitlines() if "::" in line]


def parts_of(tests: list[str]) -> list[Part]:
    by_file: dict[str, list[str]] = {}
    for test in tests:
        # Without its parameters: they can hold any character. A function stays in one part.
        function = test.split("[")[0]
        functions = by_file.setdefault(function.split("::")[0], [])
        if function not in functions:
            functions.append(function)
    # Two encodes on one graphics card would slow each other down: these run one after another.
    hardware = [f for f in by_file if "mark.hardware" in (REPO / f).read_text(encoding="utf-8")]
    parts: list[Part] = [("hardware", hardware)] if hardware else []
    slow_first = sorted(by_file, key=lambda f: -SPLIT.get(f, 0))
    for file in (f for f in slow_first if f not in hardware):
        count = SPLIT.get(file, 1)
        if count == 1:
            parts.append((file, [file]))
            continue
        dealt = [by_file[file][n::count] for n in range(count)]
        parts += [(f"{file} ({n})", some) for n, some in enumerate(dealt, 1) if some]
    return parts


def ran(output: str) -> int:
    """How many tests a part ran or skipped, from pytest's last line."""
    last = next((x for x in reversed(output.splitlines()) if re.search(r" in [\d.]+s", x)), "")
    kinds = r"(\d+) (?:passed|failed|skipped|errors?|xfailed|xpassed)"
    return sum(int(n) for n in re.findall(kinds, last))


def main() -> int:
    # Windows gives piped output (CI) an encoding without characters like an arrow. Printing a
    # failed test that has one must not end this script and hide which test it was.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Format, lint, types and tests.")
    parser.add_argument("--fast", action="store_true", help="without tests that encode real video")
    usual = max(2, (os.cpu_count() or 4) * 3 // 5)
    parser.add_argument("--jobs", type=int, default=usual, help=f"at once (default: {usual})")
    given = parser.parse_args()
    choice = ["-m", "not slow and not recycle_bin" if given.fast else "not recycle_bin"]
    start, failed = time.monotonic(), 0

    checks: dict[str, list[str]] = {
        "format": ["ruff", "format", "--check", "."],
        "lint": ["ruff", "check", "."],
        "types": ["pyright"],
    }
    tests = collect(choice)
    parts = parts_of(tests)
    counted = 0
    # Every part gets a short temp folder of its own. pytest's usual one has a longer name with a
    # number that grows with each run, and the layout tests show paths from it: one digit more was
    # enough to make a path too wide for its page (docs/known-limits.md).
    with (
        tempfile.TemporaryDirectory(prefix="cd-", ignore_cleanup_errors=True) as temp,
        ThreadPoolExecutor(given.jobs) as pool,
    ):
        folders = [f"--basetemp={Path(temp, str(n))}" for n in range(len(parts))]
        checked = pool.map(lambda command: run(*command), checks.values())
        results = pool.map(
            lambda part, folder: run("pytest", "-q", folder, *choice, *part[1]), parts, folders
        )
        for name, (code, out) in zip(checks, checked, strict=True):
            print(
                f"{'FAILED' if code else 'ok':7} {name}" + (f"\n{out}" if code else ""), flush=True
            )
            failed += bool(code)
        for (name, _what), (code, out) in zip(parts, results, strict=True):
            counted += ran(out)
            if code:
                failed += 1
                # 1 is a failed test; anything else, such as a crash while Python closes, is not.
                print(f"FAILED  {name}, exit code {code:#x}\n{out[-6000:]}", flush=True)
    print(f"{counted} of {len(tests)} tests ran, {time.monotonic() - start:.0f} s")
    if counted != len(tests):
        failed += 1
        print("FAILED  some tests did not run")
    print("Something failed: see above." if failed else "All good.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
