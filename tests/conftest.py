"""Shared local fixtures and safeguards that load synthetic graphs without simulator or network calls."""

import atexit
import os
from pathlib import Path
import shutil
import tempfile

import pytest

from analog_optimizer.netlist.config import ParserConfig
from analog_optimizer.netlist.spectre_parser import SpectreParser


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "synthetic"
# The workbench has no MOCK task since 2026-09-30 (record 7.128). The tests register their stand-in - the OTA5 netlist
# on the toy backend that was synthetic:gpdk045_ota5 - before anything imports gator_workbench.tasks; the run workers
# and lanes a test starts inherit the variable.
os.environ["GATOR_WORKBENCH_SYNTHETIC_FIXTURES"] = str(ROOT / "tests" / "workbench" / "fixtures"
                                                         / "synthetic_fixtures.json")
# Legacy CLI integration routes can open Claude Code or Codex in a terminal window (agent_cli.py): never from a test.
# With the variable off a launch is a dry run that says what it would have opened and writes nothing.
os.environ["GATOR_AGENT_CLI_LAUNCH"] = "off"
# The product's other switches, as a user may have exported them for the server in the shell that runs the tests: each
# changes what a test expects (GATOR_INFO_OUTPUTS=keep failed three tests, record 7.490). The test processes, and the
# run workers, lanes and probes they start, run with the defaults; a test of a switch sets it itself (monkeypatch).
# tests/workbench/test_wb_isolation.py fails when the product reads a variable that is neither named here nor set by
# the test session (above and below).
CLEARED_SWITCHES = ("GATOR_INFO_OUTPUTS", "GATOR_MODEL_LIBRARY", "GATOR_LOCAL_SCRATCH", "GATOR_NETLIST_BUILD",
                    "GATOR_WORKBENCH_ALLOWED_ROOTS", "GATOR_WORKBENCH_DEFAULT_OUTPUT_ROOT", "GATOR_AGENT_RUNTIME",
                    "GATOR_AGENT_ASSET_ROOT")
for _switch in CLEARED_SWITCHES:
    os.environ.pop(_switch, None)
# A recording run of the optimizer asks `git status` and `git diff` about the repository the tests run from
# (analog_optimizer/recording/provenance.py, under the source digest and left alone). Where a tracked file's time has
# changed, both rewrite .git/index: a write outside the tests' folders, into the index that several sessions share. No
# git command of the test processes or of what they start does so (record 7.490): GIT_OPTIONAL_LOCKS=0 keeps `git
# status` from it, diff.autoRefreshIndex=false `git diff` (tried with git 2.43). The answers are the same.
os.environ["GIT_OPTIONAL_LOCKS"] = "0"
_git_settings = int(os.environ["GIT_CONFIG_COUNT"]) if os.environ.get("GIT_CONFIG_COUNT", "").isdigit() else 0
os.environ[f"GIT_CONFIG_KEY_{_git_settings}"] = "diff.autoRefreshIndex"
os.environ[f"GIT_CONFIG_VALUE_{_git_settings}"] = "false"
os.environ["GIT_CONFIG_COUNT"] = str(_git_settings + 1)
# The two folders the workbench keeps on this machine are folders of this test process's own, whatever is collected and
# whatever the shell exports (record 7.490): its settings (configs/local/workbench) and the run adapter's state
# (~/.local/state/gator/bridge-state: session and cell locks, journals). Decided at import, because a module-scoped
# fixture runs before any per-test redirect:
# - a folder exported in the shell may be the user's real one, and the module-scoped fixtures of test_wb_run_list,
#   test_wb_aggregates and test_wb_graph_view wrote its settings.json (output_root, last_run);
# - a folder inherited from the pytest-xdist controller would be one folder for every worker, whose module-scoped
#   fixtures then wrote settings.json at once: 'Published file is not visible/complete' (review of 2026-09-23).
# Child processes (run workers, connection probes) inherit both. The folder is removed when the process ends normally;
# a killed process leaves it (one was left in /tmp by every run and every xdist worker: review round 5, E5, 810 of
# them). Each test under tests/workbench then gets folders of its own (the fixtures of tests/workbench/conftest.py).
_settings_base = tempfile.mkdtemp(prefix="gator-wb-test-settings-")
os.environ["GATOR_WORKBENCH_SETTINGS_DIR"] = _settings_base
os.environ["GATOR_BRIDGE_STATE_DIR"] = str(Path(_settings_base) / "_bridge_state")


def _remove_own_settings(path=_settings_base, pid=os.getpid()):
    if os.getpid() == pid:                                      # never from a forked child that inherited the hook
        shutil.rmtree(path, ignore_errors=True)


atexit.register(_remove_own_settings)


def _socket_room(what, name):
    """Skip where `name` in the system temporary folder is no path a Unix socket can have (107 bytes on Linux)."""
    folder = tempfile.gettempdir()
    longest = 107 - len(os.fsencode(name)) - 1
    if len(os.fsencode(folder)) > longest:
        pytest.skip(f"{what} is a Unix socket in the system temporary folder, whose path may have at most {longest} "
                    f"bytes for it: {folder} has {len(os.fsencode(folder))}. Give a shorter one: TMPDIR=<folder>")


# The optimizer makes two Unix sockets in the system temporary folder (tempfile.gettempdir(), not pytest's --basetemp):
# recording/store.py start_service and backends/native_preparation.py preparation_session, both under the source digest.
# A long TMPDIR, as a per-job folder of a cluster has, leaves no room for them: "OSError: AF_UNIX path too long"
# (record 7.490; docs/workbench.md, "Start"). A test that opens one asks for its fixture and is skipped there.
@pytest.fixture
def room_for_recording_socket():
    _socket_room("the recording service's address", "gator-writer-" + 32 * "x" + ".sock")


@pytest.fixture
def room_for_preparation_socket():
    _socket_room("a preparation session's address", "gator-preparation-" + 32 * "x" + ".sock")


@pytest.fixture(autouse=True, scope="session")
def _cheap_fsync():
    """os.fsync was about a quarter of the suite's test time (review round 5: 31,891 calls, 116 s of 499 s), and no test
    needs its bytes on the disk. In the test processes it only checks the descriptor, as fsync does (a bad one still
    raises). A test that counts or injects fsync patches os.fsync itself and wins; child processes keep the real one."""
    real = os.fsync

    def fsync(fd):
        os.fstat(fd if isinstance(fd, int) else fd.fileno())

    os.fsync = fsync
    try:
        yield
    finally:
        os.fsync = real


def pytest_runtest_setup(item):
    """requires_evidence(*paths): the test reads recorded local evidence under artifacts/, which is not in git. Where a
    path (relative to this repository, or absolute) is absent, as in any copy of the repository, the test is skipped
    with the path named, instead of failing or erroring in a fixture. Where all are present, it runs."""
    for marker in item.iter_markers("requires_evidence"):
        missing = [os.path.relpath(ROOT / path, ROOT) for path in marker.args if not (ROOT / path).exists()]
        if missing:
            pytest.skip(f"recorded evidence not in this copy of the repository (artifacts/ is not in git): {', '.join(missing)}")


@pytest.fixture
def config():
    return ParserConfig.from_file(ROOT / "configs" / "synthetic.json")


@pytest.fixture
def parser(config):
    return SpectreParser(config)


@pytest.fixture
def opamp():
    return SpectreParser(ParserConfig.from_file(ROOT / "configs" / "opamp.json")).parse_file(FIXTURES / "opamp.scs")


@pytest.fixture
def ldo():
    return SpectreParser(ParserConfig.from_file(ROOT / "configs" / "ldo.json")).parse_file(FIXTURES / "ldo.scs")

