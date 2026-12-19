"""The test suite must never touch a user's real workbench settings, at ANY fixture scope."""
import ast
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from gator_workbench import paths, runs

REPO = paths.repo_root()
REAL = REPO / 'configs' / 'local' / 'workbench'
OWN = 'gator-wb-test-settings-'              # the folder tests/conftest.py makes for this test process
SESSION_TESTS = ('test_settings_are_redirected_at_every_scope', 'test_the_adapter_state_is_redirected_at_every_scope',
                 'test_every_variable_the_product_reads_is_decided_by_the_test_session')


def cleared_switches() -> set:
    """The names tests/conftest.py removes from the environment, read from its text (UTF-8, whatever the locale)."""
    session = ast.parse((REPO / 'tests' / 'conftest.py').read_bytes())
    return set(next(ast.literal_eval(node.value) for node in session.body if isinstance(node, ast.Assign)
                    and getattr(node.targets[0], 'id', None) == 'CLEARED_SWITCHES'))


def own_session(tmp_path, *arguments, **exported):
    """A test session of its own, as a user starts one in a shell that exports `exported`."""
    env = {name: value for name, value in os.environ.items() if not name.startswith('PYTEST_')}
    env.update(exported)
    return subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '--color=no',
                           f'--basetemp={tmp_path / "inner"}', *map(str, arguments)], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=300)


@pytest.fixture(scope='module')
def settings_dir_at_module_scope():
    """Module-scoped fixtures run before function-scoped overrides: exactly where a leak happened once. This one writes,
    as those of test_wb_run_list, test_wb_aggregates and test_wb_graph_view do."""
    runs.save_settings(probe='module-scope')
    return paths.local_settings_dir()


@pytest.fixture(scope='module')
def adapter_state_at_module_scope():
    """The run adapter's state folder (its session and cell locks) as a module-scoped fixture finds it."""
    return paths.bridge_state_dir()


def test_settings_are_redirected_at_every_scope(settings_dir_at_module_scope, tmp_path):
    for seen in (settings_dir_at_module_scope, paths.local_settings_dir()):
        assert seen != REAL and REAL not in Path(seen).parents, f'tests would write real settings: {seen}'
    # the test process's own folder, whatever GATOR_WORKBENCH_SETTINGS_DIR the shell exported (record 7.490)
    assert Path(settings_dir_at_module_scope).name.startswith(OWN)
    before = {p.name: p.stat().st_mtime_ns for p in REAL.iterdir()} if REAL.is_dir() else {}
    runs.save_settings(output_root=str(tmp_path), probe='isolation-test')
    after = {p.name: p.stat().st_mtime_ns for p in REAL.iterdir()} if REAL.is_dir() else {}
    assert before == after                                  # the real directory was not touched
    assert runs.load_settings()['probe'] == 'isolation-test'


def test_the_adapter_state_is_redirected_at_every_scope(adapter_state_at_module_scope, tmp_path):
    """Unset, the product's default is the user's real folder (~/.local/state/gator/bridge-state), where a real run's
    session lock is; exported, the variable may name it."""
    assert Path(adapter_state_at_module_scope).parent.name.startswith(OWN)
    assert paths.bridge_state_dir() == tmp_path / '_bridge_state'


def test_folders_exported_in_the_shell_are_not_the_tests_folders(tmp_path):
    """GATOR_WORKBENCH_SETTINGS_DIR or GATOR_BRIDGE_STATE_DIR exported in the shell that runs the tests may name the
    user's real folders: a module-scoped fixture rewrote the settings.json of such a folder (record 7.490). Shown by a
    test session of its own, started with both exported, and with every switch the session removes and another
    stand-in registry exported as well (a machine that exports none proves nothing of their removal): it passes, and
    the folders stay as they were."""
    settings, state, text = tmp_path / 'exported settings', tmp_path / 'exported state', '{"output_root": "/home/a"}'
    settings.mkdir()
    state.mkdir()
    (settings / 'settings.json').write_text(text)
    run = own_session(tmp_path, *(f'{Path(__file__)}::{name}' for name in SESSION_TESTS),
                       **{name: 'exported in the shell' for name in cleared_switches()},
                       GATOR_WORKBENCH_SYNTHETIC_FIXTURES=str(tmp_path / 'another registry.json'),
                       GATOR_AGENT_CLI_LAUNCH='on', GATOR_WORKBENCH_SETTINGS_DIR=str(settings),
                       GATOR_BRIDGE_STATE_DIR=str(state))
    assert run.returncode == 0 and '\n3 passed' in run.stdout, run.stdout[-3000:] + run.stderr[-1000:]
    assert [(p.name, p.read_text()) for p in settings.iterdir()] == [('settings.json', text)]
    assert list(state.iterdir()) == []


def test_a_test_that_pytest_would_run_without_the_fixtures_is_refused(tmp_path):
    """With a whole file of tests/ named between two arguments under tests/workbench, pytest 9.1 runs the tests of the
    later argument without any fixture of tests/workbench/conftest.py: no settings folder of their own, and no guard
    against a real agent call (record 7.490). Such a test is refused and says why; a pytest that keeps the fixtures
    runs it. Never does it run without them: the test named last fails when it has no state folder of its own."""
    here = Path(__file__)
    run = own_session(tmp_path, here.with_name('test_wb_research_labels.py'), REPO / 'tests' / 'test_bound_slack.py',
                      f'{here}::test_the_adapter_state_is_redirected_at_every_scope')
    refused = 'would run without the fixtures of tests/workbench/conftest.py' in run.stdout
    assert refused or run.returncode == 0, run.stdout[-3000:] + run.stderr[-1000:]
    assert refused == (' error' in run.stdout.strip().splitlines()[-1]), run.stdout[-3000:]


@pytest.mark.skipif(shutil.which('git') is None, reason='the git program is not installed')
def test_a_git_command_of_the_tests_rewrites_no_index(tmp_path):
    """A recording run of the optimizer asks `git status` and `git diff` about the repository the tests run from. Where
    a tracked file's time has changed, both rewrite .git/index: a write outside the tests' folders, into the index
    that several sessions share. tests/conftest.py switches that off for every git command the tests start (record
    7.490). Shown on a repository of its own, with the two commands as the optimizer gives them."""
    def git(*arguments, env=None):
        return subprocess.run(['git', '-C', str(tmp_path), *arguments], capture_output=True, text=True, timeout=120,
                              check=True, env=env).stdout
    alone = dict({name: value for name, value in os.environ.items() if not name.startswith('GIT_')},
                 HOME=str(tmp_path / 'no home'), XDG_CONFIG_HOME=str(tmp_path / 'no config'), GIT_CONFIG_NOSYSTEM='1')
    tracked, index = tmp_path / 'tracked.py', tmp_path / '.git' / 'index'
    git('init', '-q', env=alone)
    tracked.write_text('x = 1\n')
    git('add', 'tracked.py', env=alone)
    git('-c', 'user.name=test', '-c', 'user.email=test@example.invalid', '-c', 'commit.gpgsign=false', 'commit', '-q',
        '-m', 'one file', env=alone)

    def rewritten(env) -> bool:
        os.utime(tracked, ns=(tracked.stat().st_atime_ns, tracked.stat().st_mtime_ns - 10**12))     # same bytes
        before = index.read_bytes()
        assert git('status', '--porcelain', '--', 'tracked.py', env=env) == ''
        assert git('diff', '--binary', 'HEAD', '--', 'tracked.py', env=env) == ''
        return index.read_bytes() != before
    assert not rewritten(None)                                  # as the tests' processes run git
    if not rewritten(alone):
        pytest.skip('this git rewrites no index for a file whose time alone changed: nothing to show here')


def test_every_variable_the_product_reads_is_decided_by_the_test_session():
    """A switch exported in the shell that runs the tests must not change what they expect (record 7.490: with
    GATOR_INFO_OUTPUTS=keep three tests failed). Every GATOR_ name in the product's code is therefore one that
    tests/conftest.py clears (CLEARED_SWITCHES), one the test session sets itself, or no variable of the environment. A
    name the product gains fails here until it is put where it belongs. The names are those written out in a string
    of the product's Python source, also inside a longer one (a shell line, a message); a name built from parts, and
    a variable of another prefix, is not seen."""
    session_sets = {'GATOR_WORKBENCH_SYNTHETIC_FIXTURES', 'GATOR_AGENT_CLI_LAUNCH', 'GATOR_WORKBENCH_SETTINGS_DIR',
                    'GATOR_BRIDGE_STATE_DIR'}                                              # tests/conftest.py
    no_variable = {'GATOR_ANALYSIS_DISPATCH',                                              # a mark in ngspice's output
                   'GATOR_MODEL_LIBRARY_AWK'}                                              # the end of a here-document
    cleared = cleared_switches()
    # read as bytes: the sources are UTF-8 whatever the locale (read_text() failed under a GBK locale)
    read = {name for source in (REPO / 'src').rglob('*.py') for node in ast.walk(ast.parse(source.read_bytes()))
            if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
            for name in re.findall(r'GATOR_[A-Za-z0-9_]*', node.value if isinstance(node.value, str)
                                   else node.value.decode('latin-1'))}
    assert read - no_variable == cleared | session_sets
    assert not cleared & set(os.environ) and session_sets <= set(os.environ)
    assert os.environ['GATOR_AGENT_CLI_LAUNCH'] == 'off'                # whatever the shell exported
    assert Path(os.environ['GATOR_WORKBENCH_SYNTHETIC_FIXTURES']) == Path(__file__).parent / 'fixtures' / (
        'synthetic_fixtures.json')
