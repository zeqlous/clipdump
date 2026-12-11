"""core/proc.py: every process clipdump starts goes through one helper, which hides the
console window only when clipdump itself has no console (the GUI)."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import clipdump
from clipdump.core import proc

SOURCE_ROOT = Path(clipdump.__file__).parent
HELPER = SOURCE_ROOT / "core" / "proc.py"

# Every stdlib way to start a process. Only proc.py may use them.
_SUBPROCESS_STARTERS = {"run", "Popen", "call", "check_call", "check_output", "getoutput",
                        "getstatusoutput"}  # fmt: skip
_OS_STARTERS = {"system", "popen", "startfile", "execv", "execvp", "spawnl", "spawnv",
                "spawnlp", "spawnvp", "posix_spawn"}  # fmt: skip


def _process_starts(path: Path) -> list[str]:
    """`module.function` for each process-starting call or import in a source file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        # Calls only: `subprocess.Popen[str]` in a type annotation starts nothing.
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                module, name = func.value.id, func.attr
                if (
                    (module == "subprocess" and name in _SUBPROCESS_STARTERS)
                    or (module == "os" and name in _OS_STARTERS)
                    or (module == "asyncio" and name.startswith("create_subprocess"))
                ):
                    found.append(f"{module}.{name} (line {node.lineno})")
            if isinstance(func, ast.Name) and func.id == "QProcess":
                found.append(f"QProcess (line {node.lineno})")
        elif isinstance(node, ast.ImportFrom) and node.module in ("subprocess", "os"):
            starters = _SUBPROCESS_STARTERS if node.module == "subprocess" else _OS_STARTERS
            found += [
                f"from {node.module} import {a.name} (line {node.lineno})"
                for a in node.names
                if a.name in starters or a.name == "*"
            ]
    return found


def test_every_process_start_goes_through_the_helper() -> None:
    files = sorted(SOURCE_ROOT.rglob("*.py"))
    assert len(files) > 20  # the scan really looked at the package
    offenders = {
        str(path.relative_to(SOURCE_ROOT)): starts
        for path in files
        if path != HELPER and (starts := _process_starts(path))
    }
    assert offenders == {}, "start processes through clipdump.core.proc instead"


def test_the_scanner_finds_direct_calls(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import subprocess, os\nfrom subprocess import check_output\n"
        "subprocess.run(['x'])\nwith subprocess.Popen(['x']) as p: pass\nos.system('x')\n",
        encoding="utf-8",
    )
    assert len(_process_starts(sample)) == 4


def _capture(monkeypatch: pytest.MonkeyPatch, name: str) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake(cmd: list[str], **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr(subprocess, name, fake)
    return seen


@pytest.mark.parametrize(("console", "added"), [(True, 0), (False, proc.CREATE_NO_WINDOW)])
def test_flags_are_combined_with_the_callers(
    monkeypatch: pytest.MonkeyPatch, console: bool, added: int
) -> None:
    monkeypatch.setattr(proc, "has_console", lambda: console)
    seen = _capture(monkeypatch, "Popen")
    proc.start_process(["ffmpeg"], creationflags=proc.CREATE_NEW_PROCESS_GROUP)
    assert seen["creationflags"] == proc.CREATE_NEW_PROCESS_GROUP | added

    seen = _capture(monkeypatch, "run")
    proc.run_process(["ffprobe"], check=False)
    assert seen["creationflags"] == added
    assert seen["check"] is False


def test_with_a_console_nothing_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI case: the flags are exactly what the caller asked for."""
    monkeypatch.setattr(proc, "has_console", lambda: True)
    assert proc.creation_flags() == 0
    assert proc.creation_flags(proc.CREATE_NEW_PROCESS_GROUP) == proc.CREATE_NEW_PROCESS_GROUP


@pytest.mark.skipif(sys.platform != "win32", reason="consoles are a Windows matter")
def test_has_console_from_a_console_and_without_one(tmp_path: Path) -> None:
    """A normal python has a console here (pytest runs in one); pythonw, a GUI-subsystem
    program like clipdump-gui.exe, starts without one."""
    script = "from clipdump.core import proc; print(proc.has_console())"
    attached = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert attached.stdout.strip() == "True"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        pytest.skip("no pythonw.exe next to this python")
    detached = subprocess.run([str(pythonw), "-c", script], capture_output=True, text=True)
    assert detached.stdout.strip() == "False"
