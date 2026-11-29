"""
Script: tests/_guard/__init__.py
What: Installs the runtime process guard in tests/subprocess_guard.py when `python3 -m unittest discover -s tests` runs the suite.
Doing: Puts the repository root on `sys.path`, loads tests/subprocess_guard.py by path under the name `tests.subprocess_guard` and calls its `install()`, the same install tests/conftest.py makes for pytest.
Why: unittest has no conftest. `unittest discover` imports the packages under its start directory in sorted order, and `_guard` sorts before every other entry (`__pycache__` has no `__init__.py` and is skipped), so this runs before the first test module is imported. It also works under `-I`, where neither the working directory nor `tests` is importable by name.
Goal: Make the guard active under the no-install command CONTRIBUTING documents, not only under pytest.

tests/test_00_subprocess_guard.py records, when it is imported, whether the guard was already installed, and runs
`python3 -I -m unittest discover -s tests` against itself, so it fails if this package was not imported first.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

NAME = "tests.subprocess_guard"
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PATH = REPO_ROOT / "tests" / "subprocess_guard.py"


def _load():
    # The guard imports tests/bash_launcher.py as `tests.bash_launcher`, which needs the root.
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    module = sys.modules.get(NAME)
    if module is None:
        spec = importlib.util.spec_from_file_location(NAME, PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules[NAME] = module
        spec.loader.exec_module(module)
    return module


_load().install()
