"""
End-to-end tests. Package marker so `unittest discover -s tests` recurses here.

Importing the package also installs the runtime process guard in tests/subprocess_guard.py, the
same install tests/conftest.py and tests/_guard/__init__.py make, so a run that reaches this package
without either of those (`pytest --noconftest tests/e2e`, `python3 -m unittest
tests.e2e.test_cli_end_to_end`) is guarded too. The guard is loaded by path under the name
`tests.subprocess_guard`, so every importer shares one hook.
"""

import importlib.util
import sys
from pathlib import Path

_NAME = "tests.subprocess_guard"
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _load_guard():
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    module = sys.modules.get(_NAME)
    if module is None:
        spec = importlib.util.spec_from_file_location(_NAME, _REPO_ROOT / "tests" / "subprocess_guard.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[_NAME] = module
        spec.loader.exec_module(module)
    return module


_load_guard().install()
