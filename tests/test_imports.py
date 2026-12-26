"""Import the manager and its entry points without starting an emulation."""

from importlib import import_module
from pkgutil import walk_packages
from runpy import run_path

import manager


def test_imports():
    for module in walk_packages(manager.__path__, "manager."):
        import_module(module.name)
    for script in ("manager.py", "scenario_runner.py"):
        run_path(script)


if __name__ == "__main__":
    test_imports()
