#!/usr/bin/env python3
from __future__ import annotations

import sys
from pathlib import Path


def find_runtime_python(xcross_root: Path | str) -> Path:
    root = Path(xcross_root).resolve()
    candidates = [
        root / "tools" / "xcross-deploy" / ".venv" / "Scripts" / "python.exe",
        root / "runtime" / "python" / "python.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return Path(sys.executable)


def pymobiledevice3_command(xcross_root: Path | str, *args: str) -> list[str]:
    py = find_runtime_python(xcross_root)
    script_exe = py.parent / "pymobiledevice3.exe"
    if script_exe.is_file() and ".venv" in script_exe.parts:
        return [str(script_exe), *[str(a) for a in args]]
    return [str(py), "-X", "utf8", "-m", "pymobiledevice3", *[str(a) for a in args]]
