"""Test settings and bridge state isolation, with real model requests blocked and local test processes allowed."""

import sys
from pathlib import Path

import pytest

# The settings folder and the run adapter's state folder of the WHOLE test process are folders of its own, decided in
# tests/conftest.py as it is imported (record 7.490): module-scoped fixtures run before the per-test redirects below.

sys.path.insert(0, str(Path(__file__).parent))

pytest.importorskip('pyarrow', reason='the workbench raw tables need the `web`/`export` extra')
pytest.importorskip('pydantic', reason='the workbench schema needs the `web` extra')


def pytest_runtest_setup(item):
    """A test under this folder never runs without the fixtures below. pytest 9.1 drops every fixture of this file for
    the tests of a later argument when a whole file of tests/ is named between two arguments under tests/workbench
    (`pytest tests/workbench/a.py tests/b.py tests/workbench/c.py`; seen 2026-12-08, record 7.490): those tests shared
    the process's one settings folder, and the guard against a real agent call was off. They are refused here."""
    if '_isolated_settings' not in item.fixturenames:
        pytest.fail('this test would run without the fixtures of tests/workbench/conftest.py (its own settings folder, '
                    'the guard against a real agent call): pytest drops them when a file of tests/ is named between '
                    'two arguments under tests/workbench. Name the files of tests/ first or last.', pytrace=False)


@pytest.fixture(autouse=True)
def _single_torch_thread():
    try:
        import torch
    except ImportError:            # pure-schema tests do not need torch
        yield
        return
    previous = torch.get_num_threads()
    torch.set_num_threads(1)
    yield
    torch.set_num_threads(previous)


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    """Tests never touch the user's remembered settings under configs/local/workbench."""
    monkeypatch.setenv('GATOR_WORKBENCH_SETTINGS_DIR', str(tmp_path / '_settings'))
    yield


@pytest.fixture(autouse=True)
def _isolated_bridge_state(tmp_path, monkeypatch):
    """Tests never take the real run adapter's session lock or write into its journals (paths.bridge_state_dir)."""
    monkeypatch.setenv('GATOR_BRIDGE_STATE_DIR', str(tmp_path / '_bridge_state'))
    yield


@pytest.fixture(autouse=True)
def _no_real_model_requests(tmp_path, monkeypatch):
    """CLI discovery must never turn an offline test into a real account request."""
    import subprocess
    import shutil
    original = subprocess.Popen

    def guarded(argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)) and argv:
            executable = Path(shutil.which(str(argv[0])) or str(argv[0])).resolve()
            if executable.name in ('codex', 'claude') and not any(a in argv for a in ('--help', '--version')):
                if tmp_path.resolve() not in executable.parents:
                    raise AssertionError(f'Offline test refused a real model CLI: {executable.name}')
        return original(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', guarded)
