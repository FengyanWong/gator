"""Shared helpers for workbench tests. Everything here is MOCK: the analytic toy backend plus a
scripted variant that injects failures and delays. No Virtuoso, Spectre, network or agent CLI.

The circuit is a REAL one (status record 7.59): the workbench's one MOCK task, synthetic:gpdk045_ota5, is the GPDK045
OTA5 netlist on the toy backend. A test that needs other circuits (a transfer to another topology, a multi-task
experiment) registers more real examples for its own process with `other_circuits`; the workbench never lists them."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
from uuid import uuid4

# A script that imports these helpers OUTSIDE pytest (a scratch smoke run) must not write the user's remembered settings:
# prepare_run() saves output_root / concurrency / last_run into the settings folder, and conftest.py only redirects it under
# pytest. On 2026-09-22 a smoke script rewrote the live configs/local/workbench/settings.json this way. Under pytest the
# variable is already set and nothing happens: `setdefault(..., mkdtemp())` made the folder anyway and left 2 per test
# process in /tmp (review round 5: 1,384 of them).
if not os.environ.get('GATOR_WORKBENCH_SETTINGS_DIR'):
    os.environ['GATOR_WORKBENCH_SETTINGS_DIR'] = tempfile.mkdtemp(prefix='gator-wb-helpers-settings-')
# The run adapter's state folder likewise (record 7.490): unset, it is the user's real one,
# ~/.local/state/gator/bridge-state, where a real run's session lock is, and what these helpers drive writes there.
if not os.environ.get('GATOR_BRIDGE_STATE_DIR'):
    os.environ['GATOR_BRIDGE_STATE_DIR'] = str(Path(os.environ['GATOR_WORKBENCH_SETTINGS_DIR']) / '_bridge_state')

import pytest

from analog_optimizer.backends.backend import SimulationResult, SimulationStatus
from analog_optimizer.backends.synthetic_sizing import SyntheticSizingBackend

from gator_workbench import runs, schema, task_registry, task_saving, tasks, validation
from gator_workbench.engine import RunEngine
from gator_workbench.paths import OutputRoots
from gator_workbench.storage import DatasetReader, read_json
import sys
from gator_workbench.connection import ConnectionMonitor, LAYERS
import json
from gator_workbench.storage.atomic import write_json

REPO = Path(__file__).resolve().parents[2]

SMALL_NET = dict(encoder_type='graph_transformer', hidden_dim=16, heads=2, layers=1)


def workbench_app(root, **options):
    """Create the test API app with an allowed output root and optional overrides."""
    from gator_workbench.api import create_app
    return create_app(**{'extra_output_roots': [str(root)], 'serve_frontend': False, 'auto_check_on_start': False, **options})


@contextmanager
def workbench_server(root):
    """Serve the isolated test app on loopback, including streaming responses."""
    import uvicorn
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        instance = uvicorn.Server(uvicorn.Config(workbench_app(root), log_level='warning', lifespan='off'))
        thread = threading.Thread(target=instance.run, kwargs=dict(sockets=[sock]), daemon=True)
        thread.start()
        try:
            for _ in range(300):
                if instance.started:
                    break
                time.sleep(0.02)
            else:
                raise RuntimeError('The test HTTP server did not start')
            yield sock.getsockname()[1]
        finally:
            instance.should_exit = True
            thread.join(timeout=10)


# Two fixtures that several test modules used to write out for themselves (review of 2026-09-23). A module gets one by
# importing it: `from helpers import bridge_is_importable  # noqa: F401` - an imported fixture belongs to that module,
# so the autouse one below applies there and nowhere else.
@pytest.fixture(autouse=True)
def bridge_is_importable(monkeypatch):
    """The Virtuoso bridge package counts as installed, so a real task is not blocked for the want of it."""
    monkeypatch.setattr(tasks, 'bridge_importable', lambda: True)


@pytest.fixture
def bridge_installed(monkeypatch):
    """bridge_is_importable for one test, by @pytest.mark.usefixtures('bridge_installed'), in a module whose other tests
    must not have it: the tests that moved between modules (refactoring package D2/D4) keep the fixtures they ran with."""
    monkeypatch.setattr(tasks, 'bridge_importable', lambda: True)


@pytest.fixture
def bridge_settings(tmp_path):
    """A connection profile's settings: an environment file with a secret in it (redaction is tested on this)."""
    env = tmp_path / 'bridge.env'
    env.write_text('VB_REMOTE_HOST=eda-host\nVB_PASSWORD=super-secret-value\n')
    return dict(env_file=str(env), profile='lab')


class ScriptedBackend(SyntheticSizingBackend):
    """script: {simulation call number (1-based): 'timeout' | 'nan' | 'exception' | 'invalid_design'}."""
    def __init__(self, graph, *, targets, script=None, delay=0.0):
        """Configure injected failures and a per-call delay for the synthetic backend."""
        super().__init__(graph, targets=targets)
        self.script, self.delay, self.seen = dict(script or {}), delay, 0

    def run_simulation(self, request):
        """Evaluate a synthetic candidate with the configured call-number failure or delay."""
        self.seen += 1
        action = self.script.get(self.seen)
        if self.delay:
            time.sleep(self.delay)
        if action == 'exception':
            raise RuntimeError('scripted backend exception')
        if action in ('timeout', 'invalid_design'):
            exported = self.exports[request.netlist.job_id][1]
            directory = request.work_root / uuid4().hex
            directory.mkdir(parents=True)
            status = SimulationStatus.TIMEOUT if action == 'timeout' else SimulationStatus.INVALID_DESIGN
            return SimulationResult(directory.name, 'scripted-mock', 'synthetic', status, f'scripted_{action}',
                                    action == 'timeout', action != 'timeout', {}, {}, {}, dict(exported), directory, 0.0)
        result = super().run_simulation(request)
        if action == 'nan':
            return replace(result, metrics={'score': float('nan')})
        return result


@dataclass
class ScriptedEnvFactory:
    """A lane factory for synthetic environments with independent failure scripts and delays."""
    graph: object
    specs: tuple
    work_root: str
    max_steps: int
    scripts: dict = field(default_factory=dict)     # lane id -> script
    delays: dict = field(default_factory=dict)      # lane id -> seconds per simulation
    stop_on_success: bool = False

    def __call__(self, lane):
        """Create a lane's synthetic environment with its own job directory and failure schedule."""
        from analog_optimizer.envs.sizing import CircuitSizingEnv
        kinds = {g.parameter_kind for g in self.graph.parameter_groups if g.mutable}
        backend = ScriptedBackend(self.graph, targets={k: tasks.MOCK_TARGETS[k] for k in kinds},
                                  script=self.scripts.get(str(lane)), delay=self.delays.get(str(lane), 0.0))
        return CircuitSizingEnv(backend, self.graph, self.specs, Path(self.work_root) / f'worker-{lane}',
                                max_steps=self.max_steps, stop_on_success=self.stop_on_success,
                                expected_origin='synthetic')


MOCK_TASK = 'synthetic:gpdk045_ota5'      # 3 width groups (input pair, mirror pair, tail): 5 rows, 3 action variables

# Other circuits as MOCK circuits a test may add (netlist + device mapping, the mapping's groups): the GPDK045 VCO example
# and the optimizer package's toy LDO and two-stage op-amp (the GPDK045 OTA7 and LDO examples were deleted on 2026-09-30,
# record 7.128).
OTHER_CIRCUITS = dict(
    toy_ldo=dict(netlist='tests/fixtures/synthetic/ldo.scs', config='configs/ldo.json', circuit_class='ldo',
                 pdk_id=tasks.MOCK_PDK),
    toy_opamp_two_stage=dict(netlist='tests/fixtures/synthetic/opamp_two_stage.scs', config='configs/opamp_two_stage.json',
                             circuit_class='opamp', pdk_id=tasks.MOCK_PDK),
    gpdk045_vco=dict(netlist='examples/circuits/gpdk045_vco.scs', config='configs/gpdk045_vco.json', circuit_class='vco',
                     pdk_id='gpdk045'),
)


@contextmanager
def other_circuits(*names):
    """synthetic:<name> for each named OTHER_CIRCUITS entry, in this process only (runs through `execute`, not a detached
    worker, which would not see them). Removed again afterwards."""
    added = {name: dict(OTHER_CIRCUITS[name], description='test only') for name in names}
    task_registry.SYNTHETIC_FIXTURES.update(added)
    try:
        yield [f'synthetic:{name}' for name in names]
    finally:
        for name in added:
            task_registry.SYNTHETIC_FIXTURES.pop(name, None)


def make_config(root, task=MOCK_TASK, *, threshold=0.95, run=None, output=None, research=None,
                advanced=None, project=None, mutate=None):
    """Build a short-run configuration with a small network and test-specific overrides."""
    raw = tasks.starter_config(task)
    raw['targets'][0]['lower'] = threshold
    raw['run'].update(dict(max_evaluations=20, seed=11, network=dict(SMALL_NET)), **(run or {}))
    raw['run']['advanced'] = dict(dict(batch_size=4, warmup_transitions=4, episode_length=3), **(advanced or {}))
    # min_free_bytes=0: a run does not start with less than 1 GiB free on its output file system (engine.py), and
    # pytest's temporary folder may be a small tmpfs or on a nearly full disk (record 7.490). The limit itself:
    # test_wb_engine.py, test_too_little_free_space_stops_a_run_before_its_first_evaluation.
    raw['output'] = dict(dict(output_root=str(root), experiment_name='t', flush_every_evaluations=5,
                              checkpoint_every_evaluations=None, min_free_bytes=0), **(output or {}))
    if research:
        raw['research'] = research
    if project:
        raw['project'].update(project)
    if mutate:
        mutate(raw)
    return schema.WorkbenchConfig.model_validate(raw)


def baselines_without_space_limit(monkeypatch):
    """The baseline a saved task starts is built by the product, with its free-space limit of 1 GiB on the output file
    system (schema.OutputSettings.min_free_bytes), and pytest's temporary folder may have less (record 7.490): in the
    calling test it has no limit, as a `make_config` run. The limit itself: test_wb_engine.py."""
    from gator_workbench.api import task_baseline
    built = task_baseline.configuration

    def configuration(*args, **kwargs):
        config = built(*args, **kwargs)
        config.output.min_free_bytes = 0
        return config

    monkeypatch.setattr(task_baseline, 'configuration', configuration)


def plain_path(path):
    """`path` where the product takes it as a path on a simulator host: letters, digits and _ . / + - only
    (pdk_record.REMOTE_PATH). Elsewhere the test is skipped, with the reason: pytest's temporary folder is under the
    user's name and TMPDIR, and either may hold a space or an @ (a name from a directory service, a folder of a Windows
    profile: record 7.490)."""
    from gator_workbench.pdk_record import REMOTE_PATH
    if not REMOTE_PATH.match(str(path)):
        pytest.skip('the product reads a model file only at a plain path (letters, digits and _ . / + -), and '
                    f"pytest's temporary folder is not one: {path}. Give pytest another: --basetemp=<folder>")
    return path


def runnable(program):
    """`program`, a stand-in a test has written, made executable. Where it cannot be run all the same - pytest's
    temporary folder on a file system mounted noexec, as a hardened /tmp is - the calling test is skipped and says so
    (record 7.490: 13 tests failed there, most with a bare 'Permission denied' or 'not installed')."""
    program.chmod(0o755)
    if not os.access(program, os.X_OK):
        pytest.skip("a program cannot be run from pytest's temporary folder (a file system mounted noexec?): "
                    f'{program}. Give pytest another folder: --basetemp=<folder>')
    return program


def holder_of(lock):
    """Another process that holds the flock on `lock`: a run, as the lock's reader sees one. It ends when it is killed,
    and when its input closes - also when pytest itself is killed, which left a `sleep 60` behind (record 7.490)."""
    import subprocess
    Path(lock).parent.mkdir(parents=True, exist_ok=True)
    program = ('import fcntl, sys\nf = open(sys.argv[1], "a+")\nfcntl.flock(f, fcntl.LOCK_EX)\n'
               'print("held", flush=True)\nsys.stdin.read()')
    process = subprocess.Popen([sys.executable, '-c', program, str(lock)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline() == 'held\n'
    return process


def flock_program():
    """Skip the calling test, with the reason, where the flock program a shell queue takes its lock with is missing."""
    import shutil
    if shutil.which('flock') is None:
        pytest.skip('the flock program (util-linux) is not installed')


# What docs/workbench.md says a shell queue does. flock(1) takes the lock and ends at once; the shell keeps it.
SHELL_QUEUE = 'exec 9>>"$1"; flock -n 9 || exit 3; echo held; read line'


def shell_queue(lock):
    """A queue that holds `lock` as a shell queue does (`SHELL_QUEUE`), until it is killed or its input closes.
    /proc/locks then names flock(1), which has ended - in a pid namespace of its own (a container, WSL) it has no line
    at all - while the shell keeps the lock (record 7.490). The calling test is skipped where the flock program is
    missing."""
    import subprocess
    flock_program()
    Path(lock).parent.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen(['sh', '-c', SHELL_QUEUE, 'sh', str(lock)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline() == 'held\n'
    return process


def let_go(*processes):
    """End the holders `processes` and wait for them; their pipes are closed."""
    for process in processes:
        process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()


_NAMESPACES = dict(pid=('--pid', '--fork', '--mount-proc'), mount=('--mount',))


def in_namespace(kind, script, *arguments):
    """What the Python text `script` prints as its last line (one JSON value) when it runs in a namespace of its own:
    `kind` 'pid' (its own process numbers and /proc, as a container and a WSL distribution have) or 'mount' (its own
    mounts: it may mount file systems nobody else sees). Made with `unshare` and a user namespace, so that no rights
    are needed. The calling test is skipped, with the reason, where such a namespace cannot be made - no unshare
    program, user namespaces switched off, a container that hides parts of /proc - and where the script says that it
    cannot do its work (exit status 77 after one line)."""
    import shutil
    import subprocess
    if shutil.which('unshare') is None:
        pytest.skip('the unshare program (util-linux) is not installed')
    command = ['unshare', '--user', '--map-root-user', *_NAMESPACES[kind]]
    probe = subprocess.run([*command, 'true'], capture_output=True, text=True)
    if probe.returncode:
        pytest.skip(f'a {kind} namespace of its own cannot be made here: '
                    + (probe.stderr.strip().splitlines() or ['unshare refused'])[-1])
    source = os.pathsep.join(filter(None, [str(REPO / 'src'), os.environ.get('PYTHONPATH')]))
    done = subprocess.run([*command, sys.executable, '-c', script, *map(str, arguments)], capture_output=True,
                          text=True, timeout=180, env=dict(os.environ, PYTHONPATH=source))
    if done.returncode == 77:
        pytest.skip(f'not possible in the {kind} namespace made here: '
                    + (done.stdout.strip().splitlines() or ['it did not say why'])[-1])
    assert done.returncode == 0, (done.stdout[-1000:], done.stderr[-3000:])
    return json.loads(done.stdout.strip().splitlines()[-1])


def roots_for(root):
    """Return an output-root allowlist excluding the user's default root."""
    return OutputRoots([Path(root)], include_default=False)


def execute(config, root, *, scripts=None, delays=None, confirm_transfer=False, use_processes=False):
    """prepare + run in-process with thread lanes. Returns (layout, final_state)."""
    roots = roots_for(root)
    layout, _ = runs.prepare_run(config, roots, confirm_transfer=confirm_transfer)
    return layout, run_prepared(layout, scripts=scripts, delays=delays, use_processes=use_processes)


def run_prepared(layout, *, scripts=None, delays=None, use_processes=False):
    """Execute a prepared run with optional synthetic failure scripts and delays."""
    config = schema.WorkbenchConfig.model_validate(read_json(layout.effective_config))
    task = tasks.load_task(config.circuit)
    engine = RunEngine(layout.run_dir, task=task, use_processes=use_processes, lock=runs.take_lock(layout.run_dir))
    if scripts or delays:
        engine._lane_factory = ScriptedEnvFactory(engine.compiled.graph, engine.compiled.specs, str(layout.work),
                                                  config.run.advanced.episode_length, scripts or {}, delays or {},
                                                  config.run.advanced.episode_terminates_on_success)
    return engine.run()


def rows(layout, table, columns=None):
    """Read recorded rows from one table in the run's data directory."""
    return DatasetReader(layout.data).rows(table, columns)


def summary(layout):
    """Read the run's saved summary."""
    return read_json(layout.summary)


def probe(tmp_path, **states):
    """Create a subprocess connection probe that returns preset layer states."""
    layers = [dict(layer=n, state=states.get(n, 'ok'), reason_code=None, diagnostic=None, details={}) for n in LAYERS]
    script = tmp_path / 'probe.py'
    script.write_text(f'import json\nprint(json.dumps(dict(layers={layers!r})))\n')
    return ConnectionMonitor(probe_command=[sys.executable, str(script)])


def wait_for(client, run_dir, states=('completed', 'failed', 'paused', 'stopped', 'cancelled'), timeout=180):
    """Poll run status until a terminal state has no live worker, or fail on timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = client.get('/api/runs/status', params=dict(run_dir=run_dir)).json()
        if status.get('state') in states and not status.get('worker_alive'):
            return status
        time.sleep(0.3)
    raise AssertionError(f'run did not finish: {status}')


def edit_json(path, change):
    """Apply an in-place test mutation to a JSON file."""
    value = json.loads(Path(path).read_text())
    change(value)
    Path(path).write_text(json.dumps(value))


@pytest.fixture(autouse=True)
def _no_save_yet(monkeypatch):
    """The module keeps the running save and the last one for the whole process: each test starts without either."""
    monkeypatch.setattr(task_saving, '_running', None)
    monkeypatch.setattr(task_saving, '_last', None)
    monkeypatch.setattr(task_saving, '_took', {})


def issues(report, level=None):
    """Return validation issue codes filtered by severity when requested."""
    return {i.code for i in report.issues if level is None or i.level == level}


def check(config, task='synthetic:gpdk045_ota5'):
    """Return the validation report and task runtime for a configuration."""
    runtime = tasks.load_task(config.circuit)
    return validation.validate(config, graph=runtime.base_graph, provided_metrics=set(runtime.provided_metrics)), runtime


# ------------------------------------------------------------------------------- pauses for infrastructure failures
def infrastructure_pause(tmp_path):
    """Create a synthetic run paused by repeated infrastructure failures."""
    config = make_config(tmp_path, threshold=1.5, run=dict(max_evaluations=40, concurrency=2,
                                                           max_consecutive_infrastructure_failures=3,
                                                           max_consecutive_failures=50))
    script = {n: 'timeout' for n in range(3, 40)}
    layout, state = execute(config, tmp_path, scripts={'0': script, '1': script})
    assert state == 'paused' and summary(layout)['stop_reason'] == 'infrastructure_failures'
    return config, layout


def prepared(root, **kwargs):
    """A MOCK run as prepare_run leaves it for its worker: state `created`."""
    layout, manifest = runs.prepare_run(make_config(root, **kwargs), roots_for(root))
    return layout, manifest


TOP = 4.2380000000000004e-05


# ---- run folders read many at a time ----------------------------------------------------------------------------------
def fabricate_run(root, name, *, created, kind=None, state='completed', task='real:ring_a'):
    """Write minimal run metadata for run-list tests without starting a worker."""
    run = root / 'exp__0123456789ab' / 'runs' / 'task' / name
    run.mkdir(parents=True)
    write_json(run / 'run_manifest.json', dict(run_id=name, created_utc=created, mock=False, experiment_name='exp',
                                               experiment_id='0123456789ab', task_name='task', run_kind=kind, state=state,
                                               circuit=dict(task_key=task)))
    write_json(run / 'status.json', dict(state=state))
    write_json(run / 'run_summary.json', dict(output=dict(resumability='full_state')))
    return run
