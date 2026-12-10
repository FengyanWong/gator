"""A Virtuoso session's lock and a cell's, looked at without taking them: Corner check's busy test and Save folders
(record 7.491).

Every process that takes one of these locks takes it with LOCK_EX | LOCK_NB and waits for nothing: a real run or corner
check at its connect - the cell's lock (`cdf_write.cell_lock`), then the session's (the optimizer's adapter, under the
source digest) - and Save task's write process (`bridge_setup`). Until this record two questions of the page looked at
those locks with `RunLock.held`, which takes a SHARED lock for a moment: Corner check's "is Virtuoso in use?"
(`corner_check.bridge_busy`) and Save folders' "does anything hold a lock in the adapter's state folder?"
(`bridge_connect.save_directories`). A taker that came in that moment was refused as if a run held the lock: a run or
check failed at its connect, Save task's write said "A real run or a check is using Virtuoso right now". Only the taker
of a run's own lock waits such a probe out (`RunLock.acquire`, 0.2 s). Both questions now ask `consistency.lock_held`:
the look of record 7.490, which takes no lock; only where that look cannot say is the lock asked as before, so that a
held lock never reads as free. REAL locks of REAL processes in pytest's temporary folder; no Virtuoso, no simulation."""
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from gator_workbench import bridge_connect, cdf_write, connection, consistency, corner_check, paths, profile_store
from gator_workbench import profiles
from gator_workbench.run_lock import RunLock
from helpers import bridge_installed  # noqa: F401 - a fixture its marked test uses
from helpers import flock_program, holder_of, in_namespace, let_go, SHELL_QUEUE
from cdf_write_support import make
from fakes_virtuoso import backend_of

CELL = ('COPY', 'cell')                                                # a task's working copy: its library and cell


def wait_until(condition, seconds=10.):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, 'it did not happen in time'
        time.sleep(0.02)


@contextmanager
def probe_in_its_moment(lock):
    """Inside, `lock` is held as `RunLock.held` holds it between its two calls: a shared lock, on an open file of its
    own."""
    with open(lock, 'a+') as stream:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield


def probes(monkeypatch) -> list:
    """The locks `RunLock.held` takes to look at from here on: the probe, which `consistency.lock_held` asks only where
    the look cannot say."""
    asked, held = [], RunLock.held
    monkeypatch.setattr(RunLock, 'held', staticmethod(lambda path: asked.append(Path(path)) or held(path)))
    return asked


def connection_with_folder(tmp_path, monkeypatch) -> Path:
    """A connection `lab` (the first Virtuoso session) whose adapter state folder is set in the connection file, as Save
    folders writes it - not by GATOR_BRIDGE_STATE_DIR, which the tests' set-up gives and under which that folder cannot
    be moved; `~` is a folder of the test. Returns the folder; nothing is made in it."""
    monkeypatch.delenv('GATOR_BRIDGE_STATE_DIR')
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    (tmp_path / 'home').mkdir()
    settings, folder = tmp_path / 'bridge.env', tmp_path / 'state-now'
    settings.write_text('VB_REMOTE_HOST=simhost\nVB_REMOTE_PORT=65001\n')
    target = connection.connection_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(dict(active='lab', directories=dict(adapter_state=str(folder)), profiles=dict(
        lab=dict(env_file=str(settings), profile=None, library='GATOR_TESTS', model_file='/pdk/model.scs')))))
    assert paths.bridge_state_dir() == folder
    return folder


def a_task_on(monkeypatch, library, cell):
    """The saved task that a corner check's run ran is one on `library`/`cell` (`profile_store.profile_entry`)."""
    monkeypatch.setattr(profile_store, 'profile_entry', lambda name: dict(library=library, core_cell=cell))


# ---- the probe, caught in its moment, refuses each taker of these locks ------------------------------------------
@pytest.mark.usefixtures('bridge_installed')
def test_a_probe_caught_in_its_moment_refuses_a_run_that_connects(tmp_path, monkeypatch):
    """The run adapter of a real run or corner check takes the cell's lock (`cdf_write.cell_lock`) and then the
    optimizer's session lock, both with LOCK_NB and no patience: the shared lock that `RunLock.held` holds for a moment
    makes its connect fail."""
    made = make(tmp_path)
    profile = profiles.load_profile('ring_cdf')
    backend, _ = backend_of(tmp_path, monkeypatch, profile, Path(made['directory']))
    root = backend.config.state_root
    session = root / 'session.lock'
    cell = paths.bridge_cell_lock(backend.config.library, profile.design['core_cell'], root)
    for lock in (session, cell):
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
    with probe_in_its_moment(session), pytest.raises(BlockingIOError):
        backend.connect()                                              # the optimizer's adapter waits for nothing
    with probe_in_its_moment(cell), pytest.raises(cdf_write.CellBusy, match='is in use by another run'):
        backend.connect()
    assert backend.client is None
    backend.connect()                                                  # nothing else was in the way
    backend.close()


def test_a_probe_caught_in_its_moment_refuses_save_tasks_write(tmp_path, monkeypatch):
    """Save task's write process (`bridge_setup`) takes the session's lock and its cells' with LOCK_NB and no patience:
    in the probe's moment it says that a run is using Virtuoso, or a cell through another session."""
    from gator_workbench import bridge_setup
    connection_with_folder(tmp_path, monkeypatch)

    class Stop(Exception):
        """The write got its locks and went on to the bridge."""

    def bridge(settings):
        raise Stop
    monkeypatch.setattr(bridge_setup, 'RealBridge', bridge)
    argv = ['--profile-id', 'lab', '--op', 'read_setup', '--library', 'LIB', '--cell', CELL[1], '--testbench', 'tb',
            '--copy-library', CELL[0], '--output', str(tmp_path)]
    session, cell = paths.bridge_session_lock(), paths.bridge_cell_lock(*CELL)
    for lock in (session, cell):
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
    with probe_in_its_moment(session), pytest.raises(SystemExit, match='A real run or a check is using Virtuoso right'):
        bridge_setup._main(argv)
    with probe_in_its_moment(cell), pytest.raises(SystemExit, match='is working on COPY/cell through another Virtuoso'):
        bridge_setup._main(argv)
    with pytest.raises(Stop):
        bridge_setup._main(argv)                                       # nothing else was in the way


# ---- the collision: a question asked over and over beside a taker that waits for nothing ---------------------------
# What every taker of a session's or a cell's lock does - the run adapter at its connect, `cdf_write.cell_lock`, Save
# task's write process: LOCK_EX | LOCK_NB, no patience. Here the two locks in turn, over and over, from "go" until
# "stop", or until its first refusal with "first"; two minutes at most, and a closed pipe stops it as "stop" does, so
# nothing is left working when the test or pytest ends.
TAKER = r'''
import fcntl, sys, threading, time
until, *locks = sys.argv[1:]
print('ready', flush=True)
if sys.stdin.readline() != 'go\n':
    sys.exit()
stop = threading.Event()
threading.Thread(target=lambda: (sys.stdin.readline(), stop.set()), daemon=True).start()
taken = refused = 0
deadline = time.monotonic() + 120
while not stop.is_set() and time.monotonic() < deadline and not (refused and until == 'first'):
    with open(locks[(taken + refused) % len(locks)], 'a+') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            refused += 1
            continue
        taken += 1
        fcntl.flock(stream, fcntl.LOCK_UN)
print(taken, refused, flush=True)
'''


def askers(folder, monkeypatch) -> dict:
    """The questions that looked at a session's and a cell's lock, each giving whether it found one held: the probe as
    both asked it until this record, Corner check's busy test, and Save folders (a move of the adapter's state folder
    whose write is left out, so that each press looks at the same two folders again)."""
    a_task_on(monkeypatch, *CELL)
    monkeypatch.setattr(bridge_connect, '_write_connection_file', lambda *arguments: None)
    locks = (paths.bridge_session_lock(), paths.bridge_cell_lock(*CELL))

    def save_folders() -> bool:
        try:
            bridge_connect.save_directories(dict(adapter_state=str(folder.parent / 'state-new')))
        except bridge_connect.FolderBusy:
            return True
        return False
    return {'the probe': lambda: any(RunLock.held(lock) for lock in locks),
            'corner check': lambda: corner_check.bridge_busy('lab', 'real:ring'),
            'save folders': save_folders}


@pytest.mark.parametrize('asker', ['the probe', 'corner check', 'save folders'])
def test_a_question_asked_beside_a_taker_that_waits_for_nothing(asker, tmp_path, monkeypatch):
    """The collision of record 7.491: one of the page's questions asked over and over while another process takes and
    lets go the session's and the cell's lock as a run's adapter and Save task's write do. The probe's shared lock
    refuses that taker within moments; Corner check's busy test and Save folders, which take no lock to look now,
    never do (until this record both asked the probe, and both refused it)."""
    folder = connection_with_folder(tmp_path, monkeypatch)
    locks = [paths.bridge_session_lock(), paths.bridge_cell_lock(*CELL)]
    for lock in locks:
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
    ask = askers(folder, monkeypatch)[asker]
    assert ask() is False                                              # nobody holds either lock
    taker = subprocess.Popen([sys.executable, '-c', TAKER, 'first' if asker == 'the probe' else 'stop',
                              *map(str, locks)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    asking, answers = threading.Event(), []

    def keep_asking():
        while not asking.is_set():
            answers.append(ask())
    thread = threading.Thread(target=keep_asking)
    try:
        assert taker.stdout.readline() == 'ready\n'
        thread.start()
        wait_until(lambda: answers)
        started, before = time.monotonic(), len(answers)
        taker.stdin.write('go\n')
        taker.stdin.flush()
        if asker != 'the probe':                                       # asked 50 times at least while it took
            wait_until(lambda: len(answers) - before >= 50 and time.monotonic() - started >= 0.5, 120)
            taker.stdin.write('stop\n')
            taker.stdin.flush()
        taken, refused = map(int, taker.stdout.readline().split())
        asked = len(answers) - before
    finally:
        asking.set()
        if thread.ident is not None:
            thread.join()
        let_go(taker)
    if asker == 'the probe':
        assert refused == 1, (taken, refused)                          # refused in the probe's moment
    else:
        assert refused == 0 and taken > 0 and asked >= 50, (taken, refused, asked)


# ---- a held lock never reads as free ------------------------------------------------------------------------------
def test_corner_checks_busy_test_sees_a_held_lock_without_taking_one(tmp_path, monkeypatch):
    """The two locks a real corner check takes - its connection's session's and its cell's (record 7.311) - read as
    held while another process holds either, a shared lock too (the look cannot tell a probe from a holder; the probe
    took it for free), and as free once let go; the probe is not asked: the look can say here."""
    connection_with_folder(tmp_path, monkeypatch)
    a_task_on(monkeypatch, *CELL)
    session, cell = paths.bridge_session_lock(), paths.bridge_cell_lock(*CELL)
    asked = probes(monkeypatch)
    assert not corner_check.bridge_busy('lab', 'real:ring') and not corner_check.bridge_busy()     # never made
    for lock, session_alone in ((session, True), (cell, False)):
        holder = holder_of(lock)
        try:
            assert corner_check.bridge_busy('lab', 'real:ring')
            assert corner_check.bridge_busy() is session_alone         # without a run: the first session's lock alone
        finally:
            let_go(holder)
        assert not corner_check.bridge_busy('lab', 'real:ring') and not corner_check.bridge_busy()
    with open(cell, 'a+') as stream:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert corner_check.bridge_busy('lab', 'real:ring')
    assert asked == []


def test_save_folders_sees_a_held_lock_without_taking_one(tmp_path, monkeypatch):
    """Each lock in the adapter's state folder in use and in the one asked for - the first session's, a further
    session's, a cell's (record 7.311) - refuses a move of the folder while another process holds it (409 folder_busy
    on the page); the folder moves once all are let go; the probe is not asked: the look can say here."""
    folder = connection_with_folder(tmp_path, monkeypatch)
    elsewhere = tmp_path / 'state-new'
    asked = probes(monkeypatch)
    for lock in (folder / 'session.lock', folder / 'sessions' / 's2' / 'session.lock',
                 folder / 'cells' / 'COPY' / 'cell.lock', elsewhere / 'cells' / 'COPY' / 'cell.lock'):
        holder = holder_of(lock)
        try:
            with pytest.raises(bridge_connect.FolderBusy, match='holds the adapter\'s session lock in'):
                bridge_connect.save_directories(dict(adapter_state=str(elsewhere)))
        finally:
            let_go(holder)
    assert paths.bridge_state_dir() == folder and asked == []
    assert bridge_connect.save_directories(dict(adapter_state=str(elsewhere)))['saved']
    assert paths.bridge_state_dir() == elsewhere and asked == []


def test_where_the_look_cannot_say_the_lock_is_asked_as_before(tmp_path, monkeypatch):
    """Where the look cannot say - no /proc/locks and nobody seen to keep the lock (not Linux, a /proc mounted
    subset=pid), a file that cannot be looked at: `lock_pids` gives None - or where it fails, the lock is asked as
    before (`RunLock.held`): a held lock never reads as free, for Corner check's busy test and Save folders alike. Only
    there is a lock still taken to look."""
    folder = connection_with_folder(tmp_path, monkeypatch)
    a_task_on(monkeypatch, *CELL)
    session = paths.bridge_session_lock()
    asked = probes(monkeypatch)

    def save_folders() -> bool:
        try:
            return not bridge_connect.save_directories(dict(adapter_state=str(tmp_path / 'state-new')))['saved']
        except bridge_connect.FolderBusy:
            return True
    monkeypatch.setattr(bridge_connect, '_write_connection_file', lambda *arguments: None)   # the folder stays
    for cannot in (lambda path: None, lambda path: 1 / 0):
        with monkeypatch.context() as patch:
            patch.setattr(consistency, 'lock_pids', cannot)
            assert consistency.lock_held(session) is False and asked == [session]            # never made: free
            holder = holder_of(session)
            try:
                assert consistency.lock_held(session) is True
                assert corner_check.bridge_busy() and corner_check.bridge_busy('lab', 'real:ring')
                assert save_folders()
            finally:
                let_go(holder)
            assert consistency.lock_held(session) is False and not corner_check.bridge_busy('lab', 'real:ring')
            assert not save_folders() and set(asked) >= {session, paths.bridge_cell_lock(*CELL)}   # the probe answered
        asked.clear()
    holder = holder_of(session)                                        # where the look can say, no probe
    try:
        assert consistency.lock_held(session) is True and corner_check.bridge_busy() and save_folders()
    finally:
        let_go(holder)
    assert consistency.lock_held(session) is False and not save_folders() and asked == []
    assert paths.bridge_state_dir() == folder


# ---- the real thing: a pid namespace of its own, with and without a list of locks --------------------------------
QUEUE_IN_A_NAMESPACE = r'''
import json, os, subprocess, sys
from gator_workbench import consistency
from gator_workbench.run_lock import RunLock

lock, queue_line, proc = sys.argv[1:4]
if proc == 'subset=pid':
    done = subprocess.run(['mount', '-t', 'proc', '-o', 'subset=pid', 'proc', '/proc'], capture_output=True, text=True)
    if done.returncode or os.path.exists('/proc/locks'):
        print('a /proc with the processes alone (subset=pid) cannot be mounted: ' + ' '.join(done.stderr.split()))
        sys.exit(77)
asked, held = [], RunLock.held
RunLock.held = staticmethod(lambda path: asked.append(str(path)) or held(path))
shell = subprocess.Popen(['sh', '-c', queue_line, 'sh', lock], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert shell.stdout.readline() == 'held\n'
answer = dict(namespace=os.readlink('/proc/self/ns/pid'), held=consistency.lock_held(lock), asked=list(asked),
              refused=subprocess.run(['flock', '-n', lock, 'true']).returncode == 1)
shell.kill()
shell.wait()
answer.update(after=consistency.lock_held(lock), asked_after=asked[len(answer['asked']):])
print(json.dumps(answer))
'''


@pytest.mark.parametrize('proc', ['whole', 'subset=pid'])
def test_a_shell_queues_session_lock_in_a_pid_namespace_of_its_own(tmp_path, proc):
    """A container, a WSL distribution: /proc/locks has no line for a lock whose taker has ended, as a shell queue's
    flock(1) has (record 7.490). The look sees the queue's shell keep the session's lock, and takes no lock to look.
    Where /proc has no list of locks at all (mounted subset=pid), the held lock is still seen in the descriptors; a free
    one, which nothing can say is free there, is asked as before: the probe, the one lock taken to look."""
    flock_program()
    lock = tmp_path / 'session.lock'
    answer = in_namespace('pid', QUEUE_IN_A_NAMESPACE, lock, SHELL_QUEUE, proc)
    assert answer['namespace'] != consistency.INITIAL_PID_NAMESPACE
    assert answer['refused'] and answer['held'] is True and answer['asked'] == []     # held, and seen without a probe
    assert answer['after'] is False
    assert answer['asked_after'] == ([] if proc == 'whole' else [str(lock)])
