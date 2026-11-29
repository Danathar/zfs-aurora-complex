"""
Script: tests/conftest.py
What: Installs the runtime process guard (tests/subprocess_guard.py) before pytest imports any test module.
Doing: Puts the repository root on `sys.path` so `tests` imports as a package, then calls `subprocess_guard.install()`, which puts refusing stubs for every guarded tool first on the process's PATH and starts the audit hook.
Why: A static scan of test source cannot be complete, and cannot see `ci_tools` code that a test forgot to mock. pytest loads this file before it collects the tests beside it, so the hook is on before any test module is imported, which is the only point at which it covers import-time starts too.
Goal: Make the hook active under `pytest` and `python3 tests/run_tests.py`, which refuses `--noconftest` so this file cannot be skipped. Under `python3 -m unittest discover -s tests`, which never reads this file, tests/_guard/__init__.py installs it: discover imports packages in sorted order and `_guard` sorts first. tests/test_00_subprocess_guard.py fails if neither installed it before it was imported.
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _install_process_guard() -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from tests import subprocess_guard

    subprocess_guard.install()


_install_process_guard()
