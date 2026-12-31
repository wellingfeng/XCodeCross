#!/usr/bin/env python3
"""
XCodeCross iOS USB Bridge & Debugger CLI (Phase 1 - pymobiledevice3 11.x Python API).

Entrypoint that delegates to xcross_device.cli while preserving backwards compatibility
with the original devices / mount-ddi / install / launch / syslog subcommands.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def _reexec_venv_if_available() -> None:
    """If invoked with system Python that lacks pymobiledevice3, transparently switch to local .venv."""
    if os.environ.get("XCROSS_DEPLOY_NO_VENV_REEXEC") == "1":
        return
    try:
        import pymobiledevice3  # noqa: F401

        return
    except ImportError:
        pass
    venv_py = Path(__file__).resolve().parent / ".venv" / "Scripts" / "python.exe"
    if venv_py.exists() and Path(sys.executable).resolve() != venv_py.resolve():
        env = dict(os.environ)
        env["XCROSS_DEPLOY_NO_VENV_REEXEC"] = "1"
        rc = subprocess.call([str(venv_py), str(Path(__file__).resolve()), *sys.argv[1:]], env=env)
        raise SystemExit(rc)


if __name__ == "__main__":
    _reexec_venv_if_available()
    if sys.argv[1:2] == ["instruments"]:
        from xcross_device.instruments import main
        raise SystemExit(main(sys.argv[2:]))
    if sys.argv[1:2] == ["debug"]:
        from xcross_device.debug_cli import main
        raise SystemExit(main(sys.argv[2:]))
    from xcross_device.cli import main
    raise SystemExit(main())
