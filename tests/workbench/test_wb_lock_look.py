"""Who holds a lock, read without taking it (`consistency.lock_pids`, `lock_holder`, `_keepers`; record 7.490).

The page asks this of a Virtuoso session's lock, of a queue's lock and of a cell's lock before it sends work anywhere:
a held lock read as a free one sends the page's work into a session that a queue or a run is using. These things made
the look miss a held lock. Each is shown here on the real thing wherever the machine lets it be made:
- stat() and /proc/locks name the file by other devices (btrfs, an overlay whose layers are on two file systems);
- the process that took the lock has ended and left it to another (a shell queue's flock(1));
- in a pid namespace of its own (a container, a WSL distribution) /proc/locks has no line at all for such a lock;
- /proc/locks was longer than one read, and a lock let go meanwhile made the kernel skip a line;
- a lock on a file of ANOTHER file system with the same inode number was taken to explain a line;
- an overlay numbers a file of its lower layer that has two names otherwise than stat() does, once it is written;
- the first thread of the process that keeps the lock has ended; /proc has no list of locks (mounted subset=pid).
And one made it read a free lock as held: a reading of /proc/locks showed a line twice while other locks were taken;
and a process name that the kernel cut inside a character made it raise.
REAL locks of REAL processes in pytest's temporary folder; no Virtuoso, no simulation. Where a test needs what only
another user's process is to the look - one whose descriptors cannot be read - it says so, and stands in for it."""
from collections import Counter
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from gator_workbench import consistency
from helpers import flock_program, holder_of, in_namespace, let_go, SHELL_QUEUE, shell_queue


def steady(reading, tries=50) -> list:
    """What `reading()` gives - lines of /proc/locks -, each line once, once two readings in a row give the same lines:
    a reading can lack the line of a held lock, or show a line twice, while other locks come and go
    (`consistency._lock_list`), never one that is not there, and a test's premise counts lines. Each reading here is
    three, joined: two readings in a row that both lacked a held lock's line agreed on none (1 run of the module in 150
    beside 300 locks taken and let go in a loop), and two that showed one line twice agreed, and a premise counted two
    locks (the third review of record 7.490). A line is its text without its ordinal: two locks with the same text are
    one here."""
    last = None
    for _ in range(tries):
        lines = list({line.split(':', 1)[-1]: line for _ in range(3) for line in reading()}.values())
        seen = sorted(line.split(':', 1)[-1] for line in lines)
        if seen == last:
            return lines
        last = seen
    raise AssertionError(f'/proc/locks said something else at each of {tries} readings')


def listed(lock, pid=None) -> list:
    """The lines /proc/locks has for the file `lock` (those of process `pid` only), each once: held, and waited for
    ("->"). Read until two readings agree (`steady`)."""
    inode = f':{Path(lock).stat().st_ino}'
    return steady(lambda: [line for line in Path('/proc/locks').read_text().splitlines()
                           if line.split()[-3].endswith(inode) and (pid is None or f' {pid} ' in line)])


def proc_locks(monkeypatch, *lines):
    """/proc/locks says `lines` and nothing else, for the rest of the test."""
    monkeypatch.setattr(consistency, '_lock_list', lambda: ''.join(f'{line}\n' for line in lines))


def line_of(pid, key, kind='FLOCK ') -> str:
    """A line of /proc/locks: the process `pid` took a lock on the file `key` ("08:30:143825")."""
    return f'1: {kind} ADVISORY  WRITE {pid} {key} 0 EOF'


@contextmanager
def unreadable(monkeypatch, *pids, same_user=False):
    """Inside, the processes `pids` are what another user's process is to anyone but root: /proc/<pid> is that user's,
    and the kernel refuses to list /proc/<pid>/fd (EACCES). `same_user`: the list is refused all the same, as it is for
    a process of this user whose first thread has ended. The tests run as whoever runs them, often root: a stand-in."""
    refused, owners = {f'/proc/{pid}/fd' for pid in pids}, {f'/proc/{pid}' for pid in pids}
    listdir, stat = os.listdir, os.stat

    def refusing(path='.'):
        if str(path) in refused:
            raise PermissionError(13, os.strerror(13), str(path))
        return listdir(path)

    def owned(path, *arguments, **keywords):
        seen = stat(path, *arguments, **keywords)
        if same_user or str(path) not in owners:
            return seen
        return os.stat_result((*seen[:4], seen.st_uid + 1, *seen[5:10]))
    with monkeypatch.context() as patch:
        patch.setattr(os, 'listdir', refusing)
        patch.setattr(os, 'stat', owned)
        yield


def named_by(monkeypatch, device, *locks):
    """/proc names the files `locks` by `device` ("ff:ff") and their inode numbers, as it names a file of an overlay
    over two file systems or of a btrfs subvolume by its file system's device and not by the one stat() gives:
    `_lock_device` says so, and so do the lock lines of the descriptors. What /proc/locks says is the test's
    (`proc_locks`). Called before `readings`, which then counts these readings too."""
    numbers = {b':%d' % Path(lock).stat().st_ino for lock in locks}
    read = consistency._locked_descriptors
    there = lambda field: device.encode() + field[field.rindex(b':'):] if (
        field.count(b':') == 2 and field[field.rindex(b':'):] in numbers) else field
    monkeypatch.setattr(consistency, '_locked_descriptors', lambda only=None: [
        (pid, link, [[there(field) for field in fields] for fields in lines]) for pid, link, lines in read(only)])
    monkeypatch.setattr(consistency, '_lock_device', lambda path: device)


def readings(monkeypatch) -> list:
    """The readings of the processes' descriptors from here on, each as what it was asked for (None: of everybody)."""
    asked = []
    read = consistency._locked_descriptors
    monkeypatch.setattr(consistency, '_locked_descriptors', lambda only=None: asked.append(only) or read(only))
    return asked


def lists_read(monkeypatch) -> list:
    """The texts of /proc/locks that the looks read from here on (`consistency._lock_list`), each whole: what a test
    expects of a look rests on what that look read, not on a reading made at another moment (the third review of
    record 7.490)."""
    said = []
    read = consistency._lock_list
    monkeypatch.setattr(consistency, '_lock_list', lambda: said.append(read()) or said[-1])
    return said


def key_of(lock) -> str:
    """The file as /proc/locks names it on an ordinary file system: "08:30:143825"."""
    stat = Path(lock).stat()
    return f'{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}'


def wait_until(condition, seconds=10.):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, 'it did not happen in time'
        time.sleep(0.02)


# ---- the device /proc/locks names a file by ------------------------------------------------------------------------
def test_the_device_of_a_lock_is_the_one_proc_locks_names(tmp_path):
    lock = tmp_path / 'session.lock'
    with open(lock, 'a+') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        [line] = listed(lock, os.getpid())
        assert consistency._lock_device(lock) == line.split()[-3].rpartition(':')[0]


def test_the_device_is_that_of_the_files_mount_not_the_one_stat_gives(tmp_path, monkeypatch):
    """On ext4 and tmpfs the two are the same and the test above cannot tell them apart: here every mount is given
    another device in what /proc/self/mountinfo says, as an overlay's or a btrfs subvolume's has."""
    lock = tmp_path / 'session.lock'
    lock.touch()
    read_text = Path.read_text
    monkeypatch.setattr(Path, 'read_text', lambda self, *a, **k:
                        re.sub(r'^(\d+ \d+) \d+:\d+ ', r'\1 255:254 ', read_text(self, *a, **k), flags=re.M)
                        if str(self) == '/proc/self/mountinfo' else read_text(self, *a, **k))
    assert consistency._lock_device(lock) == 'ff:fe'


def test_the_look_lets_go_of_no_lock_of_the_asking_process(tmp_path):
    """A POSIX lock - what a flock is on a Windows drive (record 7.478) - is dropped when its process closes ANY
    ordinary descriptor of the file. The look opens the file for nothing (O_PATH) and reads the rest from /proc:
    the device of its file system, the kernel's inode number, the list of locks and the descriptors."""
    lock = tmp_path / 'session.lock'
    with open(lock, 'a+') as stream:
        fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        own = listed(lock, os.getpid())
        assert len(own) == 1 and 'POSIX' in own[0]
        consistency._lock_device(lock)
        assert consistency._kernel_inode(lock) in (None, lock.stat().st_ino)
        assert consistency.lock_pids(lock) == [os.getpid()]
        assert consistency._keepers(lock.stat()) == ([os.getpid()], Counter())
        assert f'(process {os.getpid()}, started ' in consistency.lock_holder(lock)
        assert len(listed(lock, os.getpid())) == 1, "the look dropped the asking process's own lock"


# ---- who keeps a lock: the descriptors of the processes ------------------------------------------------------------
def test_who_keeps_a_lock_is_read_from_the_descriptors(tmp_path, monkeypatch):
    lock = tmp_path / 'session.lock'
    lock.touch()
    stat = lock.stat()
    with open(lock, 'a+'):                                             # open here, and no lock on it
        assert consistency._keepers(stat) == ([], Counter())
    holder = holder_of(lock)
    try:
        assert consistency._keepers(stat) == ([holder.pid], Counter())
        assert consistency._keepers(stat, [holder.pid]) == ([holder.pid], Counter())
        assert consistency._keepers(stat, [os.getpid()]) == ([], Counter())             # asked of one process only
        # Seen from a file with the same inode number on another device (another overlay layer, another btrfs
        # subvolume), the holder keeps nothing of it: its lock is one on a namesake, and explains a line of its taker.
        namesake = SimpleNamespace(st_ino=stat.st_ino, st_dev=stat.st_dev + 1)
        assert consistency._keepers(namesake) == ([], Counter({holder.pid: 1}))
        # Processes read before the holder - /proc lists them by number - that cannot be read, or have ended
        # meanwhile, end no reading: they are passed over
        with unreadable(monkeypatch, 1, os.getpid()):
            assert consistency._keepers(stat) == ([holder.pid], Counter())
        listdir, ended = os.listdir, ('/proc/1/fd', f'/proc/{os.getpid()}/fd')
        with monkeypatch.context() as patch:
            patch.setattr(os, 'listdir', lambda path='.': (_ for _ in ()).throw(FileNotFoundError(
                2, os.strerror(2), str(path))) if str(path) in ended else listdir(path))
            assert consistency._keepers(stat) == ([holder.pid], Counter())
        # ... and a descriptor closed meanwhile ends no reading of its process: its other descriptors are read
        readlink = os.readlink
        with monkeypatch.context() as patch:
            patch.setattr(os, 'readlink', lambda path, *a, **k: (_ for _ in ()).throw(FileNotFoundError(
                2, os.strerror(2), str(path))) if str(path) == f'/proc/{holder.pid}/fd/0' else readlink(path, *a, **k))
            assert consistency._keepers(stat) == ([holder.pid], Counter())
    finally:
        let_go(holder)
    assert consistency._keepers(stat) == ([], Counter())
    assert consistency._keepers(stat, [holder.pid]) == ([], Counter())                  # a process that has ended


def test_only_a_descriptor_of_a_file_is_read(tmp_path, monkeypatch):
    """A socket, a pipe or an event descriptor carries no lock, and a process may have thousands of them: the look
    reads the lock lines of a descriptor only where its link is a path."""
    lock = tmp_path / 'session.lock'
    read = []
    proc_bytes = consistency._proc_bytes
    monkeypatch.setattr(consistency, '_proc_bytes', lambda path: read.append(str(path)) or proc_bytes(path))
    ends = os.pipe()
    try:
        with socket.socket() as plug, open(lock, 'a+') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            others = {f'/proc/{os.getpid()}/fdinfo/{number}' for number in (*ends, plug.fileno())}
            assert consistency._keepers(lock.stat(), [os.getpid()]) == ([os.getpid()], Counter())
            assert f'/proc/{os.getpid()}/fdinfo/{stream.fileno()}' in read and not others & set(read)
    finally:
        for end in ends:
            os.close(end)


def test_a_process_that_waits_for_the_lock_holds_nothing(tmp_path):
    lock = tmp_path / 'session.lock'
    holder = holder_of(lock)
    waiter = subprocess.Popen([sys.executable, '-c', 'import fcntl, sys\nf = open(sys.argv[1], "a+")\n'
                               'fcntl.flock(f, fcntl.LOCK_EX)\nprint("held", flush=True)\nsys.stdin.read()', str(lock)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        wait_until(lambda: any('->' in line for line in listed(lock, waiter.pid)))       # it waits in flock()
        assert consistency.lock_pids(lock) == [holder.pid]
        assert consistency._keepers(lock.stat()) == ([holder.pid], Counter())
        assert f'(process {holder.pid}, started ' in consistency.lock_holder(lock)
        let_go(holder)
        assert waiter.stdout.readline() == 'held\n'                                      # now it holds the lock
        assert consistency.lock_pids(lock) == [waiter.pid]
    finally:
        let_go(holder, waiter)
    assert consistency.lock_pids(lock) == []


def test_a_lock_whose_taker_has_ended_is_still_held_and_its_keeper_is_named(tmp_path, monkeypatch):
    """A shell queue (`helpers.SHELL_QUEUE`): flock(1) takes the lock and ends at once, the shell keeps it. /proc/locks
    names flock(1) - and in a pid namespace of its own it has no line for the lock."""
    queue = tmp_path / 'queue.lock'
    shell = shell_queue(queue)
    try:
        with monkeypatch.context() as patch:
            said = lists_read(patch)
            pids = consistency.lock_pids(queue)
        assert pids, 'a held lock was read as a free one'
        # The number is the one /proc/locks gives - flock(1), which has ended - where the look's first reading of that
        # list names the file as stat() does; where it does not, the process seen to keep the lock: no line at all in
        # a container or WSL, a line under another device on an overlay over two file systems (the sweep of record
        # 7.490 ran there), no line in a reading that skipped it (`consistency._lock_list`).
        [pid] = pids
        if said[:1] and key_of(queue) in said[0].split():
            assert pid != shell.pid and not Path(f'/proc/{pid}').exists(), pid
        else:
            assert pid == shell.pid, pid
        if not consistency._lists_every_lock():
            assert listed(queue) == []                                 # the premise: no line at all there
        assert consistency._keepers(queue.stat()) == ([shell.pid], Counter())
        holder = consistency.lock_holder(queue)
        assert holder and holder.startswith(f'a process (process {shell.pid}, started '), holder
    finally:
        let_go(shell)
    assert consistency.lock_pids(queue) == [] and consistency.lock_holder(queue) is None


# A queue's shell and a run it started, which inherited the shell's descriptor 9 and ends when the shell has ended.
QUEUE_WITH_A_RUN = ('exec 9>>"$1"; flock -n 9 || exit 3; '
                    'sh -c \'while kill -0 "$1" 2>/dev/null; do sleep 0.1; done\' sh $$ & echo held $!; read line')


def test_of_several_keepers_the_one_started_first_is_named(tmp_path, monkeypatch):
    """Whatever a queue starts inherits the descriptor that carries its lock: the queue's shell is the one to name."""
    flock_program()
    queue = tmp_path / 'queue.lock'
    shell = subprocess.Popen(['sh', '-c', QUEUE_WITH_A_RUN, 'sh', str(queue)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        run = int(shell.stdout.readline().split()[1])
        keepers = consistency._keepers(queue.stat())[0]
        assert keepers[:2] == [shell.pid, run], keepers                # and perhaps a `sleep` the run has just started
        assert consistency.lock_holder(queue).startswith(f'a process (process {shell.pid}, started ')
        # By the time each started (field 22 of /proc/<pid>/stat), not by its number - numbers are given out again
        # from the start once they reach the end - and one whose time cannot be read comes last
        proc_stat = consistency._proc_stat

        def started(pid, part='stat'):                                 # field 22: the 20th after the name
            if (pid, part) == (shell.pid, 'stat') and late == 'unreadable':
                raise PermissionError(13, os.strerror(13), f'/proc/{pid}/stat')
            fields = proc_stat(pid, part)
            if (pid, part) == (run, 'stat'):
                fields[19] = '1'
            return fields
        monkeypatch.setattr(consistency, '_proc_stat', started)
        late = 'started later'                                         # the run started at the boot, now
        assert consistency._keepers(queue.stat())[0][:2] == [run, shell.pid]
        late = 'unreadable'
        keepers = consistency._keepers(queue.stat())[0]
        assert keepers[0] == run and keepers[-1] == shell.pid, keepers
    finally:
        let_go(shell)
    wait_until(lambda: consistency.lock_pids(queue) == [])


HAND_OVER = '''
import fcntl, os, sys
stream = open(sys.argv[1], 'a+')
fcntl.flock(stream, fcntl.LOCK_EX)
keeper = os.fork()
if keeper:
    stream.close()                               # the lock stays with the child's descriptor
    print('held', keeper, flush=True)
sys.stdin.read()
'''


def test_the_process_named_is_one_that_keeps_the_lock(tmp_path, monkeypatch):
    """A lock handed over as `RunLock` hands one over: its taker passes the descriptor to a child and closes its own.
    /proc/locks goes on naming the taker, which lives and keeps nothing."""
    lock = tmp_path / 'session.lock'
    taker = subprocess.Popen([sys.executable, '-c', HAND_OVER, str(lock)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        keeper = int(taker.stdout.readline().split()[1])
        # the taker where the look's first reading of /proc/locks names the file as stat() does, the keeper where the
        # descriptors had to be asked: on an overlay or btrfs, or after a reading that skipped the line
        with monkeypatch.context() as patch:
            said = lists_read(patch)
            pids = consistency.lock_pids(lock)
        assert pids == ([taker.pid] if said[:1] and key_of(lock) in said[0].split() else [keeper]), pids
        assert consistency._keepers(lock.stat()) == ([keeper], Counter())
        assert f'(process {keeper}, started ' in consistency.lock_holder(lock)
    finally:
        let_go(taker)                                                  # the child ends with the input they shared
    wait_until(lambda: consistency.lock_pids(lock) == [])


FIRST_THREAD_ENDS = """
import ctypes, fcntl, os, sys, threading
stream = open(sys.argv[1], 'a+')
fcntl.flock(stream, fcntl.LOCK_EX)
def work():
    sys.stdin.read()                         # until the test lets go
    os._exit(0)
threading.Thread(target=work).start()
print('held', flush=True)
ctypes.CDLL(None).pthread_exit(None)         # the first thread ends; the process lives on in the other one
"""


def test_a_keeper_whose_first_thread_has_ended_is_seen(tmp_path, monkeypatch):
    """A program that hands its work to a thread and ends its first one keeps what it has open, and /proc/<pid>/fd
    lists nothing of it: empty for root, closed to anyone else. The descriptors are listed under the thread that
    works on. Until the second review of record 7.490 such a keeper was not seen, and in a container its lock read as
    free."""
    lock = tmp_path / 'session.lock'
    keeper = subprocess.Popen([sys.executable, '-c', FIRST_THREAD_ENDS, str(lock)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    try:
        assert keeper.stdout.readline() == 'held\n'
        state = lambda: Path(f'/proc/{keeper.pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
        wait_until(lambda: keeper.poll() is not None or state() == 'Z')
        if keeper.poll() is not None:
            pytest.skip('a process cannot end its first thread alone here (pthread_exit ended all of it)')
        try:
            own = os.listdir(f'/proc/{keeper.pid}/fd')
        except PermissionError:
            own = []
        assert own == [] and len(os.listdir(f'/proc/{keeper.pid}/task')) == 2          # the premise
        from gator_workbench import session_routing
        assert session_routing._alive(keeper.pid)          # it still runs (the fourth review of record 7.490)
        for look in ('as root sees it', 'as anyone else does'):
            with unreadable(monkeypatch, *([keeper.pid] if look == 'as anyone else does' else []), same_user=True):
                assert consistency._keepers(lock.stat()) == ([keeper.pid], Counter()), look
                assert consistency._keepers(lock.stat(), [keeper.pid]) == ([keeper.pid], Counter()), look
                holder = consistency.lock_holder(lock)
                assert holder.startswith(f'a process (process {keeper.pid}, started '), (look, holder)
                assert f': {Path(sys.executable).name} -c' in holder and holder.endswith(')'), (look, holder)
                with monkeypatch.context() as patch:                   # a container's list of locks: no line
                    patch.setattr(consistency, '_lists_every_lock', lambda: False)
                    proc_locks(patch)
                    assert consistency.lock_pids(lock) == [keeper.pid], look
        # Another user's: its threads are not listed (the next test), and nobody is seen to keep the lock. It took the
        # lock and lives on in a thread, so it is named, as a taker that may have left the lock to another process.
        # (Until the third review of record 7.490 its first thread's "Z" was taken for its end: it was not named.)
        with unreadable(monkeypatch, keeper.pid):
            assert consistency._keepers(lock.stat()) == ([], Counter())
            holder = consistency.lock_holder(lock)
            assert holder.startswith(f'a process (process {keeper.pid}, started '), holder
            assert f': {Path(sys.executable).name} -c' in holder and consistency.TAKER_ONLY in holder, holder
    finally:
        let_go(keeper)
    wait_until(lambda: consistency.lock_pids(lock) == [])
    assert not session_routing._alive(keeper.pid)


def test_another_users_process_is_not_listed_thread_by_thread(tmp_path, monkeypatch):
    """Where a process's list of descriptors is refused, its threads' lists are read only where it is this user's
    process - its first thread has ended. Another user's threads are refused alike: listing them would cost a reading
    of each thread of every such process, and see nothing."""
    holder = holder_of(tmp_path / 'session.lock')
    try:
        listed = []
        with unreadable(monkeypatch, holder.pid):
            refusing = os.listdir
            with monkeypatch.context() as patch:
                patch.setattr(os, 'listdir', lambda path='.': listed.append(str(path)) or refusing(path))
                assert consistency._locked_descriptors([holder.pid]) == []
        assert listed == [f'/proc/{holder.pid}/fd'], listed
    finally:
        let_go(holder)


def test_a_process_started_while_the_descriptors_are_read_is_read_too(tmp_path, monkeypatch):
    """A lock passes to a child whose parent then ends. Read one after the other - the parent's place first, the child
    not yet started - neither showed the lock (the second review of record 7.490): /proc is listed again after the
    reading, and whoever is new is read."""
    lock = tmp_path / 'session.lock'
    holder = holder_of(lock)
    try:
        listdir, listings = os.listdir, []

        def first_without_the_holder(path='.'):
            names = listdir(path)
            if str(path) == '/proc':
                listings.append(len(names))
                if len(listings) == 1:                                 # as if it started a moment later
                    names = [name for name in names if name != str(holder.pid)]
            return names
        monkeypatch.setattr(os, 'listdir', first_without_the_holder)
        assert consistency._keepers(lock.stat()) == ([holder.pid], Counter())
        assert len(listings) >= 2
    finally:
        let_go(holder)


def test_a_lock_on_a_namesake_explains_one_line_whoever_shares_its_descriptor(tmp_path, monkeypatch):
    """A queue's shell and the run it started share ONE descriptor and so one lock: seen in both, it explains one line
    of /proc/locks, not two - or the line of a held lock beside it would be explained away. Here the descriptors are
    made to show a lock on a namesake (a file of another overlay layer with the lock file's number)."""
    lock, namesake = tmp_path / 'session.lock', tmp_path / 'namesake'
    lock.touch()
    namesake.touch()
    number, taker = lock.stat().st_ino, os.getpid()
    names = {f'ff:ff:{number}'.encode()}
    shown = lambda kind: f'lock: 1: {kind} ADVISORY WRITE {taker} ff:ff:{number} 0 EOF'.encode().split()
    monkeypatch.setattr(consistency, '_locked_descriptors', lambda only=None: [
        (taker, str(namesake), [shown('FLOCK')]), (taker + 1, str(namesake), [shown('FLOCK')])])
    assert consistency._keepers(lock.stat(), None, names) == ([], Counter({taker: 1}))
    monkeypatch.setattr(consistency, '_locked_descriptors', lambda only=None: [
        (taker, str(namesake), [shown('FLOCK'), shown('POSIX')])])     # two locks of one process: two lines
    assert consistency._keepers(lock.stat(), None, names) == ([], Counter({taker: 2}))


LANE = """
import fcntl, os, sys, time


def lane(path):
    stream = open(path, 'a+')                    # a lane of a run takes the session lock itself
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print('held', os.getpid(), flush=True)
    deadline = time.monotonic() + 120
    while os.path.exists(path + '.working') and time.monotonic() < deadline:
        time.sleep(0.05)


if __name__ == '__main__':                       # the run: it starts one lane (spawn) and waits for it
    import multiprocessing
    process = multiprocessing.get_context('spawn').Process(target=lane, args=(sys.argv[1],))
    process.start()
    process.join()
"""


ORPHAN_LANE = r'''
import json, os, subprocess, sys, time
from pathlib import Path
from gator_workbench import consistency

lock, program = sys.argv[1:3]
working = Path(lock + '.working')
working.touch()
run = subprocess.Popen([sys.executable, program, lock], stdout=subprocess.PIPE, text=True)
lane = int(run.stdout.readline().split()[1])
run.kill()
run.wait()
parent = lambda: int(Path(f'/proc/{lane}/stat').read_text().rsplit(')', 1)[1].split()[1])
deadline = time.monotonic() + 10
while parent() == run.pid:                        # process 1 of this namespace, this program, takes the lane over
    assert time.monotonic() < deadline
    time.sleep(0.02)
also = open(lock)                                 # a file it has open as the lane has is no tie, as a pipe is
answer = dict(me=os.getpid(), lane=lane, parent=parent(), holder=consistency.lock_holder(lock))
Path(lock + '.asked').touch()                     # it has looked: the test may look from outside meanwhile
while not os.path.exists(lock + '.looked'):
    assert time.monotonic() < deadline + 120
    time.sleep(0.02)
working.unlink()
os.waitpid(lane, 0)                               # the lane ends, and its new parent collects it
answer['after'] = consistency.lock_pids(lock)
print(json.dumps(answer))
'''


def test_a_lane_whose_run_was_killed_is_named_itself(tmp_path, monkeypatch):
    """`lock_holder` names the process that started a lane: the run. A lane whose run was killed lives on and belongs to
    whoever took it over - process 1, a session manager - and THAT process was named as the holder of the lock (the
    second review of record 7.490: "a process (process 1, started 09:12: /sbin/init)")."""
    lock = tmp_path / 'session.lock'
    program = tmp_path / 'a_run.py'
    program.write_text(LANE)
    working = Path(f'{lock}.working')
    working.touch()
    run = subprocess.Popen([sys.executable, str(program), str(lock)], stdout=subprocess.PIPE, text=True, cwd=tmp_path)
    try:
        lane = int(run.stdout.readline().split()[1])
        parent = lambda: int(Path(f'/proc/{lane}/stat').read_text().rsplit(')', 1)[1].split()[1])
        assert parent() == run.pid and consistency.lock_pids(lock) == [lane]
        holder = consistency.lock_holder(lock)
        assert holder.startswith(f'a process (process {run.pid}, started ') and 'a_run.py' in holder, holder
        # Where what the lane has open cannot be read (another user's), the run is named all the same, with the words
        # that its lane took the lock: they said the run took it until the third review of record 7.490
        with unreadable(monkeypatch, lane):
            holder = consistency.lock_holder(lock)
            assert holder.startswith(f'a process (process {run.pid}, started ') and 'a_run.py' in holder, holder
            assert consistency.LANE_TOOK.format(lane) in holder and consistency.TAKER_ONLY not in holder, holder
        run.kill()
        run.wait()
        wait_until(lambda: parent() != run.pid)                        # somebody took the lane over
        holder = consistency.lock_holder(lock)
        assert holder.startswith(f'{consistency.ORPHAN} (process {lane}, started '), holder
        assert 'multiprocessing' in holder
        with unreadable(monkeypatch, lane):                            # ... and the lane named took the lock itself
            holder = consistency.lock_holder(lock)
            assert holder.startswith(f'{consistency.ORPHAN} (process {lane}, started '), holder
            assert consistency.TAKER_ONLY in holder, holder
    finally:
        working.unlink()                                               # the lane ends
        run.kill()
        run.wait()
        run.stdout.close()
    wait_until(lambda: consistency.lock_pids(lock) == [])


RUN_THEN_KILLED = """
import fcntl, os, signal, sys, time


def lane(path):
    stream = open(path, 'a+')                    # the run's lane takes the session lock
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    deadline = time.monotonic() + 60
    while os.path.exists(path + '.working') and time.monotonic() < deadline:
        time.sleep(0.05)


if __name__ == '__main__':                       # the run: it starts a lane, and is killed once the lane has the lock
    import multiprocessing
    lock = sys.argv[-1]                          # last, after the words that stand in for the run's command line
    open(lock + '.working', 'w').close()
    process = multiprocessing.get_context('spawn').Process(target=lane, args=(lock,))
    process.start()
    deadline = time.monotonic() + 60
    while True:                                  # a shared take is refused once the lane holds the lock
        assert time.monotonic() < deadline
        with open(lock, 'a+') as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(probe, fcntl.LOCK_UN)
            except BlockingIOError:
                break
        time.sleep(0.05)
    os.kill(os.getpid(), signal.SIGKILL)
"""

ASK = """
import json, os, sys, time
from gator_workbench import consistency
lock = sys.argv[1]
answer = dict(holder=consistency.lock_holder(lock), exe=os.path.realpath('/proc/1/exe'),
              one=[a for a in open('/proc/1/cmdline', 'rb').read().decode().split('\\0') if a])
open(lock + '.asked', 'w').close()               # it has looked: the test looks from outside meanwhile
deadline = time.monotonic() + 120
while not os.path.exists(lock + '.looked'):
    assert time.monotonic() < deadline
    time.sleep(0.02)
os.unlink(lock + '.working')
print(json.dumps(answer))
"""


def looked_at_from_outside(look, lock, script, *arguments):
    """`in_namespace('pid', script, *arguments)`, and `look()` asked by this process - outside that namespace, where
    its process 1 has another number - while the script waits: the script makes `<lock>.asked` once it has looked
    itself, and goes on once `<lock>.looked` is there. (What the script printed, what `look()` said.)"""
    asked, looked = Path(f'{lock}.asked'), Path(f'{lock}.looked')
    said, failed = [], []

    def inside():
        try:
            said.append(in_namespace('pid', script, *arguments))
        except BaseException as error:                                 # a skip as well: raised below
            failed.append(error)
    thread = threading.Thread(target=inside)
    thread.start()
    try:
        wait_until(lambda: asked.exists() or not thread.is_alive(), 120)
        outside = look() if asked.exists() else None
    finally:
        looked.touch()
        thread.join()
    if failed:
        raise failed[0]
    return said[0], outside


def test_a_lane_taken_over_by_process_1_is_named_itself(tmp_path, monkeypatch):
    """In a container, process 1 may be the workbench itself - a Python program, as a run is -, or a shell that runs
    the run (a container's command in shell form, "sh -c '... run ...; ...'"). A lane whose run was killed belongs to
    process 1 then, and process 1 is not the run that holds the lock: the lane is named itself, also by a look from
    outside the container, where process 1 has another number. The shell's command line names the run: the shell was
    taken for it until the fourth review of record 7.490, and from outside until the fifth, which also found that the
    test's shell named no run with the console script, and that bash - /bin/sh on some systems - made the look
    process 1."""
    def look(lock):                                # from outside; and as another user's processes are seen
        lane = consistency.lock_pids(lock)[0]
        seen = dict(lane=lane, holder=consistency.lock_holder(lock))
        with unreadable(monkeypatch, lane, int(consistency._proc_stat(lane)[1])):
            seen['unreadable'] = consistency.lock_holder(lock)
        return seen
    program, lock = tmp_path / 'a_run.py', tmp_path / 'session.lock'
    program.write_text(LANE)
    answer, outside = looked_at_from_outside(lambda: look(lock), lock, ORPHAN_LANE, lock, program)
    assert answer['me'] == 1 and answer['parent'] == 1, answer
    assert answer['holder'].startswith(f"{consistency.ORPHAN} (process {answer['lane']}, started "), answer['holder']
    assert answer['after'] == []
    for holder in (outside['holder'], outside['unreadable']):
        assert holder.startswith(f"{consistency.ORPHAN} (process {outside['lane']}, started "), (holder, outside)
    (tmp_path / 'ask.py').write_text(ASK)
    python = shlex.quote(sys.executable)
    for shell in dict.fromkeys(os.path.realpath(shell) for shell in ('/bin/sh', shutil.which('bash') or '/bin/sh')):
        for name, words in (('a_run.py', '-m gator_workbench.cli run --task demo'),
                            ('gator-workbench', 'run --task demo')):
            program, lock = tmp_path / name, tmp_path / f'{Path(shell).name}-{name}.lock'
            program.write_text(RUN_THEN_KILLED)
            # "; true": the look is not the last command, which bash runs in its own place - process 1 would be the
            # look then, not the shell. The program's name stays out of the quotes: where the temporary folder's path
            # must be quoted (a space, an "@"), a closing quote stood between "gator-workbench" and "run"
            line = (f'{python} {shlex.quote(str(tmp_path))}/{name} {words} {shlex.quote(str(lock))}; '
                    f'{python} {shlex.quote(str(tmp_path / "ask.py"))} {shlex.quote(str(lock))}; true')
            answer, outside = looked_at_from_outside(lambda: look(lock), lock,
                                                     f"import os\nos.execv({shell!r}, ['sh', '-c', {line!r}])")
            assert answer['exe'] == shell and answer['one'][:2] == ['sh', '-c'], (shell, name, answer)
            assert any(marker in answer['one'][2] for marker, _ in consistency._HOLDERS), (shell, name, answer)
            assert answer['holder'].startswith(f'{consistency.ORPHAN} (process '), (shell, name, answer)
            for holder in (outside['holder'], outside['unreadable']):
                assert holder.startswith(f"{consistency.ORPHAN} (process {outside['lane']}, "), (shell, name, outside)


A_RUN_AS_PROCESS_1 = """
import fcntl, json, os, sys, time


def lane(path):
    stream = open(path, 'a+')                    # the run's lane takes the session lock
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    deadline = time.monotonic() + 120
    while os.path.exists(path + '.working') and time.monotonic() < deadline:
        time.sleep(0.05)


if __name__ == '__main__':                       # the run, process 1 of its namespace: it starts a lane, and looks
    import multiprocessing
    from gator_workbench import consistency
    lock = sys.argv[1]
    open(lock + '.working', 'w').close()
    process = multiprocessing.get_context('spawn').Process(target=lane, args=(lock,))
    process.start()
    deadline = time.monotonic() + 60
    while not consistency.lock_pids(lock):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    answer = dict(me=os.getpid(), lane=process.pid, holder=consistency.lock_holder(lock))
    open(lock + '.asked', 'w').close()           # it has looked: the test looks from outside meanwhile
    while not os.path.exists(lock + '.looked'):
        assert time.monotonic() < deadline + 60
        time.sleep(0.02)
    os.unlink(lock + '.working')
    process.join()
    answer['after'] = consistency.lock_pids(lock)
    print(json.dumps(answer))
"""


def test_a_lane_of_a_run_that_is_process_1_names_the_run(tmp_path, monkeypatch):
    """A container whose command is the run - "gator-workbench run ..." as the README has it, or "python -m
    gator_workbench.cli run ..." - without an init makes the run process 1. The look took process 1 for whoever takes
    over a lane whose run has ended, and named the working run's lane "a lane of a run that is no longer there" (the
    third review of record 7.490). Process 1 is the lane's run where it keeps a pipe of the lane's, also seen from
    outside, where it has another number; where what the two have open cannot be read, where its command line names a
    run and a Python program - first, or second after an emulator or the loader, which this Python is started through
    here as qemu-user starts an amd64 image's on an arm64 machine ("/usr/bin/qemu-x86_64 /usr/local/bin/python3 ...",
    the fifth review). (The words after the program stand in for the run's command line.)"""
    program = tmp_path / 'a_run.py'
    program.write_text(A_RUN_AS_PROCESS_1)
    loader = next((line.split()[-1] for line in Path('/proc/self/maps').read_text().splitlines()
                   if re.search(r'/ld-(linux|musl)[^/]*\.so[.0-9]*$', line)), None)
    forms = [((), ('-m', 'gator_workbench.cli', 'run')), ((), ('/usr/local/bin/gator-workbench', 'run'))]
    forms += [((loader,), ('-m', 'gator_workbench.cli', 'run'))] if loader else []        # none for a static Python
    for number, (first, command) in enumerate(forms):
        lock = tmp_path / f'session-{number}.lock'

        def look():
            lane = consistency.lock_pids(lock)[0]
            run = int(consistency._proc_stat(lane)[1])
            seen = dict(lane=lane, run=run, holder=consistency.lock_holder(lock))
            with unreadable(monkeypatch, lane, run):
                seen['unreadable'] = consistency.lock_holder(lock)
            with unreadable(monkeypatch, run, same_user=True):                 # undumpable: no list of it is read
                seen['undumpable'] = consistency.lock_holder(lock)
            return seen
        answer, outside = looked_at_from_outside(look, lock, 'import os, sys\nos.execv(sys.argv[1], sys.argv[1:])',
                                                 *first, sys.executable, program, lock, *command, '--task', 'demo')
        assert answer['me'] == 1 and answer['lane'] != 1, (first, command, answer)
        holder = answer['holder']
        assert holder.startswith('a run started from a command line (process 1, started '), (first, command, holder)
        assert answer['after'] == [], command
        run = outside['run']
        assert outside['holder'].startswith(f'a run started from a command line (process {run}, started '), (
            first, command, outside)
        assert outside['unreadable'].startswith(f'a run started from a command line (process {run}, started '), (
            first, command, outside)
        assert consistency.LANE_TOOK.format(outside['lane']) in outside['unreadable'], (first, command, outside)
        assert outside['undumpable'].startswith(f'a run started from a command line (process {run}, started '), (
            first, command, outside)


A_RUN_TAKES_A_LANE_OVER = """
import fcntl, json, os, subprocess, sys, time


def lane(path):
    stream = open(path, 'a+')                    # the run's lane takes the session lock
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    deadline = time.monotonic() + 120
    while os.path.exists(path + '.working') and time.monotonic() < deadline:
        time.sleep(0.05)


if __name__ == '__main__':                       # process 1, a run: its lane holds one lock
    import multiprocessing
    from gator_workbench import consistency
    mine, other, theirs = sys.argv[1:4]
    open(mine + '.working', 'w').close()
    process = multiprocessing.get_context('spawn').Process(target=lane, args=(mine,))
    process.start()
    # A second run, started in the same container ("docker exec"): its lane takes the other lock, and it is killed
    subprocess.run([sys.executable, other, '-m', 'gator_workbench.cli', 'run', theirs])
    deadline = time.monotonic() + 60
    while not (consistency.lock_pids(mine) and consistency.lock_pids(theirs)):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    taken = consistency.lock_pids(theirs)[0]
    answer = dict(me=os.getpid(), lane=process.pid, taken=taken, parent=int(consistency._proc_stat(taken)[1]),
                  mine=consistency.lock_holder(mine), theirs=consistency.lock_holder(theirs))
    os.unlink(mine + '.working')
    os.unlink(theirs + '.working')
    process.join()
    print(json.dumps(answer))
"""


def test_a_run_that_is_process_1_is_not_named_for_a_lane_it_took_over(tmp_path):
    """Process 1 of a container may be a run, and a second run started in it ("docker exec") that is killed leaves its
    lane to process 1: that lane is named itself, and process 1 is named for its own lane alone. A Python process 1
    whose command line names a run was taken for the run of every lane it took over until the fifth review of record
    7.490."""
    program, other = tmp_path / 'a_run.py', tmp_path / 'another_run.py'
    program.write_text(A_RUN_TAKES_A_LANE_OVER)
    other.write_text(RUN_THEN_KILLED)
    answer = in_namespace('pid', 'import os, sys\nos.execv(sys.executable, [sys.executable, *sys.argv[1:]])', program,
                          tmp_path / 'session.lock', other, tmp_path / 'other.lock', '-m', 'gator_workbench.cli', 'run')
    assert answer['me'] == 1 and answer['parent'] == 1 and answer['taken'] != answer['lane'], answer
    assert answer['mine'].startswith('a run started from a command line (process 1, started '), answer
    assert answer['theirs'].startswith(f"{consistency.ORPHAN} (process {answer['taken']}, started "), answer


FIRST_THREADS_END = """
import ctypes, fcntl, os, sys, threading, time


def work(path):                                  # until the test lets go, two minutes at most; the process ends with it
    deadline = time.monotonic() + 120
    while os.path.exists(path + '.working') and time.monotonic() < deadline:
        time.sleep(0.05)
    os._exit(0)


def lane(path, ends):
    stream = open(path, 'a+')                    # the run's lane takes the session lock
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if ends:
        threading.Thread(target=work, args=(path,)).start()
        ctypes.CDLL(None).pthread_exit(None)     # its first thread ends; it works on in the other one
    work(path)


if __name__ == '__main__':                       # the run: it starts a lane, and waits
    import multiprocessing
    lock, ends = sys.argv[1:3]
    process = multiprocessing.get_context('spawn').Process(target=lane, args=(lock, 'lane' in ends))
    process.start()
    print('lane', process.pid, flush=True)
    if 'run' in ends:
        threading.Thread(target=work, args=(lock,)).start()
        ctypes.CDLL(None).pthread_exit(None)     # its first thread ends; it waits in the other one
    process.join()
"""


def test_a_run_or_lane_whose_first_thread_has_ended_is_named_right(tmp_path):
    """/proc/<pid>/cmdline is empty once a process's first thread has ended while another works on: a working run was
    then taken for one that is no longer there, and a lane was named in its run's place (the fifth review of record
    7.490). The command line is read from a thread, and so is what the process has open."""
    program = tmp_path / 'a_run.py'
    program.write_text(FIRST_THREADS_END)
    for ends in ('run', 'lane', 'run and lane'):
        lock = tmp_path / f'{ends.replace(" ", "-")}.lock'
        working = Path(f'{lock}.working')
        working.touch()
        run = subprocess.Popen([sys.executable, str(program), str(lock), ends, '-m', 'gator_workbench.cli', 'run'],
                               stdout=subprocess.PIPE, text=True)
        try:
            lane = int(run.stdout.readline().split()[1])
            ended = [pid for pid, which in ((run.pid, 'run'), (lane, 'lane')) if which in ends]
            wait_until(lambda: consistency.lock_pids(lock) == [lane] and all(
                consistency._proc_stat(pid)[0] == 'Z' for pid in ended) or run.poll() is not None)
            if run.poll() is not None:
                pytest.skip('a process cannot end its first thread alone here (pthread_exit ended all of it)')
            assert all(Path(f'/proc/{pid}/cmdline').read_bytes() == b'' for pid in ended), ends    # the premise
            holder = consistency.lock_holder(lock)
            assert holder.startswith(f'a run started from a command line (process {run.pid}, started '), (ends, holder)
            assert consistency._pipes(lane) & consistency._pipes(run.pid), ends
        finally:
            working.unlink()
            run.wait(timeout=30)
            run.stdout.close()


LANES = """
import fcntl, os, sys, time
import multiprocessing


def inner(path):
    stream = open(path, 'a+')                    # a lane of a lane takes the session lock
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print('held', os.getpid(), flush=True)
    deadline = time.monotonic() + 120
    while os.path.exists(path + '.working') and time.monotonic() < deadline:
        time.sleep(0.05)


def middle(path):                                # a lane that starts a lane of its own, and waits for it
    process = multiprocessing.get_context('spawn').Process(target=inner, args=(path,))
    process.start()
    print('middle', os.getpid(), flush=True)
    process.join()


if __name__ == '__main__':                       # the run
    process = multiprocessing.get_context('spawn').Process(target=middle, args=(sys.argv[1],))
    process.start()
    process.join()
"""

MIDDLE_LANE_KILLED = r'''
import json, os, signal, subprocess, sys, time
from pathlib import Path
from gator_workbench import consistency

lock, program = sys.argv[1:3]
working = Path(lock + '.working')
working.touch()
run = subprocess.Popen([sys.executable, program, lock, '-m', 'gator_workbench.cli', 'run'], stdout=subprocess.PIPE,
                       text=True)
said = dict(run.stdout.readline().split() for _ in range(2))
middle, inner = int(said['middle']), int(said['held'])
parent = lambda: int(consistency._proc_stat(inner)[1])
answer = dict(me=os.getpid(), run=run.pid, inner=inner, before=consistency.lock_holder(lock))
os.kill(middle, signal.SIGKILL)
deadline = time.monotonic() + 10
while parent() == middle:                         # process 1 of this namespace, this program, takes the lane over
    assert time.monotonic() < deadline
    time.sleep(0.02)
answer.update(parent=parent(), after=consistency.lock_holder(lock))
working.unlink()
os.waitpid(inner, 0)
run.wait()
print(json.dumps(answer))
'''


def test_a_lane_of_a_lane_names_the_run_until_the_lane_between_is_killed(tmp_path):
    """A lane may start a lane of its own: the one that holds the lock names the run, through the lane between. Where
    that lane is killed, the one that holds the lock belongs to process 1, and the run works on: the words said "a lane
    of a run that is no longer there" until the fifth review of record 7.490."""
    program = tmp_path / 'a_run.py'
    program.write_text(LANES)
    answer = in_namespace('pid', MIDDLE_LANE_KILLED, tmp_path / 'session.lock', program)
    assert answer['before'].startswith(f"a run started from a command line (process {answer['run']}, started "), answer
    assert answer['me'] == 1 and answer['parent'] == 1, answer
    assert answer['after'].startswith(
        f"a lane whose run, or the lane that started it, is no longer there (process {answer['inner']}, "), answer


def test_a_command_line_that_holds_the_word_multiprocessing_is_no_lane(tmp_path):
    """A lane is a process that multiprocessing started ("-c 'from multiprocessing.spawn import spawn_main; ...'
    --multiprocessing-fork"). A run whose command line holds the word elsewhere - in its folder's name, its task's -
    was taken for a lane, and the process that started it was named in its place (record 7.490)."""
    holder = holder_of(tmp_path / 'multiprocessing' / 'session.lock')
    try:
        said = consistency.lock_holder(tmp_path / 'multiprocessing' / 'session.lock')
        assert said.startswith(f'a process (process {holder.pid}, started '), said
    finally:
        let_go(holder)


# ---- one question, one reading of the descriptors -------------------------------------------------------------------
def test_one_question_reads_the_descriptors_of_all_processes_once(tmp_path, monkeypatch):
    """A look at a lock that /proc/locks does not name as stat() names the file - a free one anywhere, and any on btrfs
    or an overlay over two file systems - reads what every process has open, and one question of the page looks at
    several locks: ten readings and 0.7 s for one start in a container (the second review of record 7.490). Inside
    `one_reading` the looks of one thread share one reading, made once more where a look finds lines that only the
    descriptors can explain and the reading is older than the list (below)."""
    monkeypatch.setattr(consistency, '_lists_every_lock', lambda: False)
    proc_locks(monkeypatch)                                            # no line, as for a shell queue's lock there
    locks = [tmp_path / name for name in ('session.lock', 'queue.lock', 'cell.lock')]
    holder = holder_of(locks[0])
    late = None
    try:
        for lock in locks[1:]:
            lock.touch()
        asked = readings(monkeypatch)
        assert [consistency.lock_pids(lock) for lock in locks] == [[holder.pid], [], []]
        assert asked == [None, None, None]                             # outside: every look reads them
        del asked[:]
        with consistency.one_reading():
            assert [consistency.lock_pids(lock) for lock in locks] == [[holder.pid], [], []]
            assert f'(process {holder.pid}, started ' in consistency.lock_holder(locks[0])
            with consistency.one_reading():                            # inside another one: the outer reading serves
                assert consistency.lock_holder(locks[1]) is None
            assert consistency.lock_pids(locks[2]) == [] and asked == [None]
            elsewhere = []                                             # another thread is not inside
            thread = threading.Thread(target=lambda: elsewhere.append(consistency.lock_pids(locks[1])))
            thread.start()
            thread.join()
            assert elsewhere == [[]] and asked == [None, None]
            # A lock taken after the reading and named by /proc/locks: the process named is read now, not looked up in
            # the reading made before it took the lock
            late = holder_of(locks[2])
            proc_locks(monkeypatch, line_of(late.pid, key_of(locks[2])))
            assert f'(process {late.pid}, started ' in consistency.lock_holder(locks[2])
            assert asked == [None, None, [late.pid]]
            # ... and where its line can only be told from a namesake's by the descriptors (an overlay, btrfs), a
            # reading made before the list was read explains nothing: all are read once more
            with monkeypatch.context() as patch:
                named_by(patch, 'ff:ff', locks[2])
                proc_locks(patch, line_of(late.pid, f'ff:ff:{locks[2].stat().st_ino}'))
                assert consistency._lock_look(locks[2]) == ([late.pid], False)
                assert asked == [None, None, [late.pid], None]
                assert f'(process {late.pid}, started ' in consistency.lock_holder(locks[2])
                assert asked == [None, None, [late.pid], None]         # that reading serves the next look
            proc_locks(monkeypatch)
        del asked[:]
        assert consistency.lock_pids(locks[1]) == [] and asked == [None]                # over: read anew
        with pytest.raises(ZeroDivisionError):
            with consistency.one_reading():
                assert consistency.lock_pids(locks[1]) == [] and 1 / 0
        del asked[:]
        assert [consistency.lock_pids(locks[1]) for _ in range(2)] == [[], []] and asked == [None, None]
    finally:
        let_go(*filter(None, (holder, late)))


def test_the_busy_step_reads_the_descriptors_once_for_all_its_words(tmp_path, monkeypatch):
    """Check now's busy step asks its two locks up to three times between them for its sentence - here, the cell's
    being held, the session's once and the cell's twice -: one reading of the descriptors serves them all."""
    monkeypatch.setattr(consistency, '_lists_every_lock', lambda: False)
    session, cell = tmp_path / 'session.lock', tmp_path / 'cell.lock'
    session.touch()
    working = holder_of(cell)
    try:
        proc_locks(monkeypatch)
        asked = readings(monkeypatch)
        step = consistency._busy_step(locks=(session, cell))
        assert (f'The cell is in use through another Virtuoso session: its lock ({cell}) is held by a process '
                f'(process {working.pid}, started ') in step['detail']
        assert asked == [None]
    finally:
        let_go(working)


# ---- what /proc/locks says, and what it cannot say -----------------------------------------------------------------
def test_the_list_of_locks_is_read_to_its_end(monkeypatch):
    def read_in(*parts):
        parts = list(parts)
        opened, read, close = os.open, os.read, os.close
        with monkeypatch.context() as patch:
            patch.setattr(os, 'open', lambda path, *a, **k: -7 if path == '/proc/locks' else opened(path, *a, **k))
            patch.setattr(os, 'read', lambda fd, size: (parts.pop(0) if parts else b'') if fd == -7 else read(fd, size))
            patch.setattr(os, 'close', lambda fd: None if fd == -7 else close(fd))
            return consistency._lock_list()
    assert read_in() == '' and read_in(b'1: FLOCK\n') == '1: FLOCK\n'
    assert read_in(b'1: FLOCK\n', b'2: POSIX\n', b'3: FLOCK\n') == '1: FLOCK\n2: POSIX\n3: FLOCK\n'


def test_no_line_in_the_list_is_never_taken_for_a_free_lock(tmp_path, monkeypatch):
    """The kernel hands /proc/locks out about a page a read - some 75 locks - and finds its place for the next read by
    counting: a lock let go between two reads makes it skip the line of a lock that is HELD (tried 2026-12-08: 6 of
    21,822 looks at a lock held throughout said "free" while 400 other locks came and went). Whether a reading is whole
    cannot be told - one that came in a single read need not be (the second review of record 7.490) - so where the list
    has no line for the file, the descriptors are asked, also where it lists every lock. Here 150 real locks make the
    real list longer than one read, and the line of a held lock is taken out of what the look reads."""
    monkeypatch.setattr(consistency, '_lists_every_lock', lambda: True)                 # a machine, not a container
    lock = tmp_path / 'session.lock'
    streams = [open(tmp_path / f'held{number:03d}.lock', 'a+') for number in range(150)]
    holder = None
    try:
        for stream in streams:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The premise: more than one read. One reading can come short while other processes let go of locks.
        assert any(len(consistency._lock_list()) > 4096 for _ in range(50))
        holder = holder_of(lock)
        skipped = lambda: ''.join(line + '\n' for line in Path('/proc/locks').read_text().splitlines()
                                  if f' {holder.pid} ' not in line)
        monkeypatch.setattr(consistency, '_lock_list', skipped)
        asked = readings(monkeypatch)
        assert consistency.lock_pids(lock) == [holder.pid] and asked == [None]
        assert f'(process {holder.pid}, started ' in consistency.lock_holder(lock)
        # Another user's holder, which the descriptors do not show: its line is in the next readings of the list. (The
        # holder's line is read until two readings agree; the whole list need not read the same twice in a row while
        # other processes take and let go locks: 50 readings in a row differed beside another pytest.)
        own_line = listed(lock, holder.pid)
        assert own_line                                                # the premise: the holder has a line
        whole = skipped() + ''.join(f'{line}\n' for line in own_line)
        said = iter([skipped(), whole, whole, whole])
        monkeypatch.setattr(consistency, '_lock_list', lambda: next(said))
        with unreadable(monkeypatch, holder.pid):
            # (by the device stat() gives: the second reading answers; or - an overlay over two file systems - by its
            # file system's: two readings disagree, two more are read, and the answer rests on the inode number)
            exact = any(key_of(lock) in line.split() for line in own_line)
            assert consistency._lock_look(lock) == ([holder.pid], not exact)
            assert len(list(said)) == (2 if exact else 0)
            # ... also where that line names the file by its file system's device (an overlay, btrfs)
            number = lock.stat().st_ino
            said = iter(['', *[line_of(holder.pid, f'ff:ff:{number}') + '\n'] * 3])
            monkeypatch.setattr(consistency, '_lock_device', lambda path: 'ff:ff')
            assert consistency._lock_look(lock) == ([holder.pid], True) and next(said, None) is None
        monkeypatch.undo()
        monkeypatch.setattr(consistency, '_lists_every_lock', lambda: True)
        let_go(holder)
        asked = readings(monkeypatch)
        listings = []
        lock_list = consistency._lock_list
        monkeypatch.setattr(consistency, '_lock_list', lambda: listings.append(1) or lock_list())
        assert consistency.lock_pids(lock) == [] and asked == [None] and len(listings) == 2   # free: asked, then said
        for stream in streams[::10]:                                   # held by this process, with a line each
            assert consistency.lock_pids(stream.name) == [os.getpid()]
    finally:
        for stream in streams:
            stream.close()
        if holder is not None:
            let_go(holder)


def test_a_line_shown_twice_by_one_reading_is_no_second_lock(tmp_path, monkeypatch):
    """When the list of locks grows between two reads, the next read shows again locks that were shown: in a pid
    namespace of its own a lock held throughout was listed 2 to 27 times in 838 of 163,237 readings while 300 locks of
    the initial namespace came and went (2026-12-08). Where a lock seen on a namesake explains one line - btrfs, an
    overlay over two file systems - a second copy of that line read a free lock as held, and the overlay test below
    failed about once in 200 runs. Each reading is now counted on its own, and where two disagree, two more are read:
    a taker counts where at least half of the readings leave it a line. Readings that show it more than once - the
    first two both, or one of them and one of the two more then read - read the free lock as held still: what cannot
    be told from a lock (`consistency.lock_pids`), and while other processes take and let go locks fast, no rarity
    (the third review of record 7.490: 85 looks in 13,021). The overlay test makes its looks again where a reading was
    such a one."""
    lock = tmp_path / 'session.lock'
    lock.touch()
    line = line_of(os.getpid(), f'ff:ff:{lock.stat().st_ino}')
    once, twice = f'{line}\n', f'{line}\n{line.replace("1:", "2:", 1)}\n'
    monkeypatch.setattr(consistency, '_lock_device', lambda path: 'ff:ff')
    explained = Counter({os.getpid(): 1})                              # a lock seen on a namesake: one line explained
    monkeypatch.setattr(consistency, '_keepers', lambda stat, only=None, names=None, number=None: ([], explained))

    def look(*said):
        """`_lock_look` where /proc/locks says `said`, one reading after the other - an exception is raised -: (its
        answer, the readings made)."""
        said, made = iter(said), []

        def reading():
            made.append(1)
            item = next(said)
            if isinstance(item, Exception):
                raise item
            return item
        monkeypatch.setattr(consistency, '_lock_list', reading)
        return consistency._lock_look(lock), len(made)
    free, held = ([], False), ([os.getpid()], True)
    assert look(once, once) == (free, 2)                               # the namesake's line, explained in each
    assert look(twice, once, once, once) == (free, 4)                  # shown twice by the first reading
    assert look(once, twice, once, once) == (free, 4)                  # ... by the second
    assert look(twice, twice) == (held, 2)                             # ... by two in a row: what cannot be told apart
    assert look(twice, once, twice, once) == (held, 4)                 # ... or by one of them and one of the two more:
    assert look(once, twice, once, twice) == (held, 4)                 # a tie
    assert look(once, once, twice, twice) == (free, 2)                 # (two that agree end the look)
    # The lock held by a process that cannot be read: a reading that lacks its line is outvoted, and the line of the
    # file as stat() names it answers at once
    explained.clear()
    assert look('', once, once, once) == (held, 4)
    assert look(once, '', '', '') == (free, 4)                         # let go after the first reading
    assert look(once, '', once, '') == (held, 4)                       # two of four
    assert look('', once, f'{line_of(os.getpid(), key_of(lock))}\n') == (([os.getpid()], False), 3)
    # A line of another file system's file with that inode number counts in no reading
    elsewhere = f'{line_of(os.getpid(), f"fe:fe:{lock.stat().st_ino}")}\n'
    assert look(once, '', elsewhere, elsewhere) == (free, 4)
    # A reading that cannot be made counts for nothing - it is no reading without the line
    failed = OSError(24, os.strerror(24), '/proc/locks')
    assert look(once, failed, failed, failed) == (held, 4)
    assert look(once, failed, '', '') == (free, 4)
    assert look('', failed, once, failed) == (held, 4)


def test_a_lock_on_a_file_of_another_file_system_explains_nothing_and_is_not_looked_at(tmp_path, monkeypatch):
    """A file of ANOTHER file system can have the lock file's inode number. A lock on it was taken for one on a
    namesake of this file system: it cancelled the line of a held lock, and the look stat()ed the file it is on - a
    network or FUSE mount that no longer answers kept the page waiting (the second review of record 7.490). Here the
    descriptors are made to show such a lock; the real thing is in the overlay test below."""
    lock, other = tmp_path / 'session.lock', tmp_path / 'a-file-elsewhere'
    lock.touch()
    other.touch()
    number, taker = lock.stat().st_ino, os.getpid()
    shown = lambda key: [(taker, str(other), [f'lock: 1: FLOCK ADVISORY WRITE {taker} {key} 0 EOF'.encode().split()])]
    proc_locks(monkeypatch, line_of(taker, f'ff:ff:{number}'))
    monkeypatch.setattr(consistency, '_lock_device', lambda path: 'ff:ff')
    looked_at, stat = [], os.stat
    monkeypatch.setattr(os, 'stat', lambda path, *a, **k: looked_at.append(str(path)) or stat(path, *a, **k))
    monkeypatch.setattr(consistency, '_locked_descriptors', lambda only=None: shown(f'ee:ee:{number}'))
    assert consistency._lock_look(lock) == ([taker], True)             # the line counts: held, for all that is seen
    assert str(other) not in looked_at
    monkeypatch.setattr(consistency, '_locked_descriptors', lambda only=None: shown(f'ff:ff:{number}'))
    assert consistency._lock_look(lock) == ([], False)                 # a namesake of THIS file system explains it
    assert str(other) in looked_at


def test_without_a_list_of_locks_the_descriptors_answer(tmp_path, monkeypatch):
    """A /proc mounted subset=pid - a sandbox, systemd's ProcSubset=pid - has the processes and no /proc/locks. The
    look said "cannot be said" for every lock there, which the choice of a session takes for free, while the
    descriptors showed who keeps the lock (the second review of record 7.490). The real mount is in a test below."""
    lock = tmp_path / 'session.lock'
    monkeypatch.setattr(consistency, '_lock_list', lambda: (_ for _ in ()).throw(FileNotFoundError(
        2, os.strerror(2), '/proc/locks')))
    assert consistency.lock_pids(lock) == []                           # never made: nobody can hold it
    holder = holder_of(lock)
    try:
        assert consistency.lock_pids(lock) == [holder.pid]
        assert f'(process {holder.pid}, started ' in consistency.lock_holder(lock)
        with unreadable(monkeypatch, holder.pid):                      # nobody is seen, and no list could say "nobody"
            assert consistency.lock_pids(lock) is None and consistency.lock_holder(lock) is None
    finally:
        let_go(holder)
    assert consistency.lock_pids(lock) is None and consistency.lock_holder(lock) is None


def test_a_lease_on_the_file_is_no_lock(tmp_path):
    """What a file server puts on a file it has handed to a client - a lease - refuses no taker of the flock, and it
    was counted as a holder (the second review of record 7.490)."""
    lock = tmp_path / 'session.lock'
    lock.touch()
    descriptor = os.open(lock, os.O_RDONLY)
    try:
        try:
            fcntl.fcntl(descriptor, fcntl.F_SETLEASE, fcntl.F_RDLCK)
        except OSError as refused:
            pytest.skip(f'no lease can be taken on a file of {tmp_path}: {refused}')
        assert [line.split()[1] for line in listed(lock, os.getpid())] == ['LEASE']     # the premise: it is listed
        assert consistency.lock_pids(lock) == [] and consistency.lock_holder(lock) is None
        assert consistency._keepers(lock.stat()) == ([], Counter())    # nor is the lease line of a descriptor a lock
        with open(lock, 'rb') as stream:                               # a lock beside the lease counts
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert consistency.lock_pids(lock) == [os.getpid()]
            assert consistency._keepers(lock.stat()) == ([os.getpid()], Counter())
    finally:
        os.close(descriptor)


def test_a_process_with_two_locks_on_the_file_is_listed_once(tmp_path):
    lock = tmp_path / 'session.lock'
    with open(lock, 'a+') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)             # a POSIX lock beside the flock: a second line
        assert len(listed(lock, os.getpid())) == 2
        assert consistency.lock_pids(lock) == [os.getpid()]


def test_the_inode_number_is_the_one_the_kernel_names_the_file_by(tmp_path):
    """/proc names a file by the kernel's own number of it, which a descriptor's fdinfo gives ("ino:"). On an ordinary
    file system it is stat()'s; an overlay's differs for a written file of its lower layer that has two names (the
    overlay test below)."""
    lock = tmp_path / 'session.lock'
    with open(lock, 'a+') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        number = consistency._kernel_inode(lock)
        if number is None:
            pytest.skip('this kernel does not say the inode number of a descriptor (before Linux 5.14)')
        [line] = listed(lock, os.getpid())
        assert line.split()[-3].endswith(f':{number}') and number == lock.stat().st_ino


def test_a_line_of_the_file_systems_device_counts_unless_a_namesake_explains_it(tmp_path, monkeypatch):
    """btrfs, and an overlay whose layers are on two file systems: stat() names the file by another device than
    /proc/locks does (stat 00:2b:9, /proc/locks 00:2a:9), and /proc/locks names a file of another layer or subvolume
    with the same inode number alike. Here /proc/locks is made to say what an overlay's would; the real thing is
    test_on_an_overlay_over_two_file_systems_the_holder_is_told_from_a_namesakes."""
    lock = tmp_path / 'session.lock'
    number = lambda: lock.stat().st_ino
    holder = holder_of(lock)
    try:
        proc_locks(monkeypatch, line_of(holder.pid, f'ff:ff:{number()}'))
        named_by(monkeypatch, 'ff:ff', lock)                                            # the file system's own device
        assert consistency._lock_look(lock) == ([holder.pid], False)
        assert f'(process {holder.pid}, started ' in consistency.lock_holder(lock)
    finally:
        let_go(holder)
    # Nobody holds it now, and a line names its inode number:
    line = line_of(os.getpid(), f'ff:ff:{number()}')
    proc_locks(monkeypatch, line)
    monkeypatch.setattr(consistency, '_lock_device', lambda path: 'fe:fe')              # on another file system: free
    assert consistency._lock_look(lock) == ([], False) and consistency.lock_holder(lock) is None
    monkeypatch.setattr(consistency, '_lock_device', lambda path: 'ff:ff')              # on this one, and no keeper
    assert consistency._lock_look(lock) == ([os.getpid()], True)                        # is seen: counted
    assert consistency.lock_holder(lock).endswith(consistency.SAME_NUMBER)
    monkeypatch.setattr(consistency, '_lock_device', lambda path: (_ for _ in ()).throw(OSError('no fdinfo')))
    assert consistency.lock_pids(lock) == [os.getpid()]                                 # the device unknown: counted
    # a lock seen on a namesake explains the line; a taker explains as many lines as it has locks there
    monkeypatch.setattr(consistency, '_lock_device', lambda path: 'ff:ff')
    monkeypatch.setattr(consistency, '_keepers', lambda stat, only=None, names=None, number=None: (
        [], Counter({os.getpid(): 1})))
    assert consistency._lock_look(lock) == ([], False) and consistency.lock_holder(lock) is None
    proc_locks(monkeypatch, line, line.replace('1:', '2:', 1))                         # the line's number only
    assert consistency._lock_look(lock) == ([os.getpid()], True)
    # ... and only the lines of the taker it names: a namesake's lock of another process explains none of these
    proc_locks(monkeypatch, line)
    monkeypatch.setattr(consistency, '_keepers', lambda stat, only=None, names=None, number=None: (
        [], Counter({os.getpid() + 1: 1})))
    assert consistency._lock_look(lock) == ([os.getpid()], True)
    # where the descriptors cannot be read at all, the lines count; where there is none either, nothing can be said
    monkeypatch.setattr(consistency, '_keepers', lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, '/proc')))
    assert consistency._lock_look(lock) == ([os.getpid()], True)
    proc_locks(monkeypatch, line_of(os.getpid(), f'fe:fe:{number()}'))
    assert consistency._lock_look(lock) == (None, False)


def test_a_shared_lock_of_a_process_that_cannot_be_read_is_held(tmp_path, monkeypatch):
    """A lock taken shared (READ in /proc/locks) refuses a taker of the exclusive one as any other does; held by a
    process whose descriptors cannot be read, its line is all that shows it."""
    lock = tmp_path / 'session.lock'
    reader = subprocess.Popen([sys.executable, '-c', 'import fcntl, sys\nf = open(sys.argv[1], "a+")\n'
                               'fcntl.flock(f, fcntl.LOCK_SH)\nprint("held", flush=True)\nsys.stdin.read()', str(lock)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert reader.stdout.readline() == 'held\n'
        assert [line.split()[3] for line in listed(lock, reader.pid)] == ['READ']                # the premise
        with unreadable(monkeypatch, reader.pid):
            assert consistency.lock_pids(lock) == [reader.pid]
            assert consistency.lock_holder(lock).startswith(f'a process (process {reader.pid}, started ')
    finally:
        let_go(reader)


def test_a_line_that_cannot_be_read_says_nothing_and_raises_nothing(tmp_path, monkeypatch):
    lock = tmp_path / 'session.lock'
    lock.touch()
    proc_locks(monkeypatch, f'1: FLOCK  ADVISORY  WRITE someone {key_of(lock)} 0 EOF')
    assert consistency.lock_pids(lock) is None and consistency.lock_holder(lock) is None


def test_only_the_initial_pid_namespace_lists_every_lock(monkeypatch):
    """/proc/self/ns/pid names the namespace (the initial one is PROC_PID_INIT_INO, the same on every Linux); where it
    cannot be read, the list is not taken to name every lock."""
    try:
        here = os.readlink('/proc/self/ns/pid')
    except OSError:
        here = None
    assert consistency._lists_every_lock() is (here == consistency.INITIAL_PID_NAMESPACE)
    readlink = os.readlink
    for said, every in ((consistency.INITIAL_PID_NAMESPACE, True), ('pid:[4026532264]', False), (None, False)):
        monkeypatch.setattr(os, 'readlink', lambda path, *a, said=said, **k: (said if said else (_ for _ in ()).throw(
            PermissionError(13, os.strerror(13), str(path)))) if str(path) == '/proc/self/ns/pid' else readlink(path))
        assert consistency._lists_every_lock() is every, said


def test_the_device_of_a_mount_that_is_not_listed_is_unknown(tmp_path, monkeypatch):
    """A mount that /proc/self/mountinfo does not list - the file's own mount namespace is another one - gives no
    device; every line of the inode number counts then (test_a_line_of_the_file_systems_device_counts...)."""
    lock = tmp_path / 'session.lock'
    lock.touch()
    read_text = Path.read_text
    monkeypatch.setattr(Path, 'read_text', lambda self, *a, **k: '' if str(self) == '/proc/self/mountinfo'
                        else read_text(self, *a, **k))
    assert consistency._lock_device(lock) is None


def test_a_holder_that_cannot_be_looked_at_holds_the_lock_all_the_same(tmp_path, monkeypatch):
    """A lock nobody who can be looked at keeps: the answer is words, never None and never an error. With /proc
    mounted hidepid=1 `lock_holder` raised PermissionError for another user's holder (the review of record 7.490).
    The words say what is known: who took the lock, and that what keeps it now cannot be read."""
    lock = tmp_path / 'session.lock'
    lock.touch()
    ended = subprocess.Popen([sys.executable, '-c', 'pass'])
    ended.wait()                                                       # a process number that nobody has now
    proc_locks(monkeypatch, line_of(ended.pid, key_of(lock)))
    assert consistency.lock_pids(lock) == [ended.pid]
    took = lambda pid: (f'a process that cannot be looked at (process {pid} took the lock; what keeps it now cannot be '
                        "read from here: another user's process")
    monkeypatch.setattr(consistency, '_lists_every_lock', lambda: True)
    assert consistency.lock_holder(lock) == took(ended.pid) + ', as a rule)'
    monkeypatch.setattr(consistency, '_lists_every_lock', lambda: False)                # a container: said only there
    assert consistency.lock_holder(lock) == took(ended.pid) + ' or one outside this container, as a rule)'
    proc_locks(monkeypatch, line_of(-1, key_of(lock), 'OFDLCK'))                        # no process is named
    assert consistency.lock_pids(lock) == [-1]
    assert consistency.lock_holder(lock) == ('a process that cannot be looked at (the lock names no process: it is '
                                             'one of an open file description, or one taken from another machine)')
    other = subprocess.Popen([sys.executable, '-c', 'import sys\nsys.stdin.read()'], stdin=subprocess.PIPE)
    try:
        # A process that lives, can be read and keeps nothing: the taker's number was given out again, or the taker
        # passed the lock on. It is not named as the holder.
        proc_locks(monkeypatch, line_of(other.pid, key_of(lock)))
        assert consistency.lock_holder(lock).startswith(took(other.pid))
        # Another user's process that lives: its descriptors are not this user's to read. It is named, as the process
        # that TOOK the lock - whether it still keeps it cannot be seen
        with unreadable(monkeypatch, other.pid):
            holder = consistency.lock_holder(lock)
            assert holder.startswith(f'a process (process {other.pid}, started '), holder
            assert holder.endswith(')' + consistency.TAKER_ONLY), holder
            read_bytes = Path.read_bytes                               # hidepid=1: nothing of it can be read
            monkeypatch.setattr(Path, 'read_bytes', lambda self: (_ for _ in ()).throw(PermissionError(
                1, os.strerror(1), str(self))) if str(self) == f'/proc/{other.pid}/cmdline' else read_bytes(self))
            assert consistency.lock_holder(lock).startswith(took(other.pid))
    finally:
        let_go(other)


def test_of_the_takers_listed_the_one_that_cannot_be_read_is_named(tmp_path, monkeypatch):
    """Two lines name two living takers, and nobody is seen to keep the lock: the first can be read and keeps nothing,
    the second cannot be read. The second is named, with the words that it may have passed the lock on. Where the
    descriptors cannot be read at all, the answer is words all the same."""
    lock = tmp_path / 'session.lock'
    lock.touch()
    first, second = (subprocess.Popen([sys.executable, '-c', 'import sys\nsys.stdin.read()'], stdin=subprocess.PIPE)
                     for _ in range(2))
    try:
        # the second line's number only: the key holds "1:" too where the device's minor number ends in 1, as a
        # disk's first partition's (08:01) does: the test failed so on GitHub
        proc_locks(monkeypatch, line_of(first.pid, key_of(lock)),
                   line_of(second.pid, key_of(lock)).replace('1:', '2:', 1))
        with unreadable(monkeypatch, second.pid):
            holder = consistency.lock_holder(lock)
            assert holder.startswith(f'a process (process {second.pid}, started '), holder
            assert holder.endswith(consistency.TAKER_ONLY)
        monkeypatch.setattr(consistency, '_locked_descriptors', lambda only=None: (_ for _ in ()).throw(
            PermissionError(13, os.strerror(13), '/proc')))
        assert consistency.lock_pids(lock) == [first.pid, second.pid]
        assert consistency.lock_holder(lock).startswith(
            f'a process that cannot be looked at (process {first.pid} took the lock;')
    finally:
        let_go(first, second)


def test_a_taker_that_has_ended_and_was_not_collected_is_not_named(tmp_path, monkeypatch):
    """A process that has ended and that its parent has not asked after (a zombie) holds nothing. To anyone but root
    its /proc/<pid>/fd is closed as another user's is, and it was named as the holder: "a process (process N, started
    18:49: ?)" (the second review of record 7.490)."""
    lock = tmp_path / 'session.lock'
    lock.touch()
    ended = subprocess.Popen([sys.executable, '-c', 'pass'])
    try:
        state = lambda: Path(f'/proc/{ended.pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
        wait_until(lambda: state() == 'Z')
        proc_locks(monkeypatch, line_of(ended.pid, key_of(lock)))
        with unreadable(monkeypatch, ended.pid):
            assert consistency.lock_pids(lock) == [ended.pid]
            assert consistency.lock_holder(lock).startswith(
                f'a process that cannot be looked at (process {ended.pid} took the lock;')
    finally:
        ended.wait()


NAMED = """
import fcntl, sys
try:                                             # the name, given in hex; the kernel keeps 15 bytes of it
    with open('/proc/self/comm', 'wb') as name:
        name.write(bytes.fromhex(sys.argv[2]))
except OSError as refused:
    print('refused', refused, flush=True)
    sys.exit()
stream = open(sys.argv[1], 'a+')
fcntl.flock(stream, fcntl.LOCK_EX)
print('held', flush=True)
sys.stdin.read()
"""


def named_holder(lock, name: bytes):
    """A process that holds the lock and has named itself `name` (/proc/<pid>/comm); skips where it cannot."""
    holder = subprocess.Popen([sys.executable, '-c', NAMED, str(lock), name.hex()], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    said = holder.stdout.readline()
    if said.startswith('refused'):
        let_go(holder)
        pytest.skip(f'a process cannot name itself here: {said.split(None, 1)[-1].strip()}')
    assert said == 'held\n'
    return holder


def test_a_process_whose_name_is_cut_inside_a_character_is_named(tmp_path, monkeypatch):
    """The kernel keeps 15 bytes of a process's name and may cut a character in two: /proc/<pid>/stat is then no UTF-8
    text. The look read it as text (the third review of record 7.490): `lock_holder` raised for another user's taker
    with such a name - and so did a choice of session -, it called a keeper of this user one that cannot be looked at,
    and `session_routing._alive` raised for a run with such a name."""
    from gator_workbench import session_routing
    lock = tmp_path / 'session.lock'
    holder = named_holder(lock, b'warteschlange-\xc3\xbcber-nacht')   # kept: "warteschlange-", half a character
    try:
        with pytest.raises(UnicodeDecodeError):                        # the premise: the kernel cut the character
            Path(f'/proc/{holder.pid}/stat').read_bytes().decode()
        named = f'a process (process {holder.pid}, started '
        assert consistency.lock_holder(lock).startswith(named)        # a keeper this user can read
        with unreadable(monkeypatch, holder.pid):                      # another user's taker
            words = consistency.lock_holder(lock)
            assert words.startswith(named) and consistency.TAKER_ONLY in words, words
        assert session_routing._alive(holder.pid)
    finally:
        let_go(holder)
    assert not session_routing._alive(holder.pid)


def test_a_process_whose_name_has_a_closing_parenthesis_is_named(tmp_path, monkeypatch):
    """A process may name itself anything of 15 bytes, spaces and ")" too. /proc/<pid>/stat is split after its LAST
    ")": split after the first, the name "q) Z 1 1 1 1" makes a living taker read as one that has ended, by the look
    and by the routing (the fourth review of record 7.490 changed the code so, and no test failed)."""
    from gator_workbench import session_routing
    lock = tmp_path / 'session.lock'
    holder = named_holder(lock, b'q) Z 1 1 1 1')
    try:
        assert Path(f'/proc/{holder.pid}/comm').read_bytes() == b'q) Z 1 1 1 1\n'   # the premise: so named
        named = f'a process (process {holder.pid}, started '
        assert consistency.lock_holder(lock).startswith(named)        # a keeper this user can read
        with unreadable(monkeypatch, holder.pid):                      # another user's taker
            words = consistency.lock_holder(lock)
            assert words.startswith(named) and consistency.TAKER_ONLY in words, words
        assert session_routing._alive(holder.pid)
    finally:
        let_go(holder)
    assert not session_routing._alive(holder.pid)


def test_no_name_and_no_number_makes_the_look_raise_nothing(tmp_path, monkeypatch):
    """A name no file can have, and a start time no clock can show: an answer, not an error (found by the second
    review of record 7.490 with made-up /proc texts)."""
    assert consistency.lock_pids('no\0file') is None and consistency.lock_holder('no\0file') is None
    lock = tmp_path / 'session.lock'
    holder = holder_of(lock)
    try:
        proc_stat = consistency._proc_stat

        def absurd(pid, part='stat'):                                  # field 22, the start: 400 digits
            fields = proc_stat(pid, part)
            if (pid, part) == (holder.pid, 'stat'):
                fields[19] = '9' * 400
            return fields
        monkeypatch.setattr(consistency, '_proc_stat', absurd)
        assert f'(process {holder.pid}, started ?: ' in consistency.lock_holder(lock)
    finally:
        let_go(holder)


# ---- the real thing: a pid namespace of its own, and an overlay over two file systems ------------------------------
OWN_PID_NAMESPACE = r'''
import json, os, subprocess, sys
from gator_workbench import consistency

lock, queue_line = sys.argv[1:3]
shell = subprocess.Popen(['sh', '-c', queue_line, 'sh', lock], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert shell.stdout.readline() == 'held\n'
inode = f':{os.stat(lock).st_ino}'
answer = dict(namespace=os.readlink('/proc/self/ns/pid'), shell=shell.pid, every=consistency._lists_every_lock(),
              lines=[line for line in open('/proc/locks') if line.split()[-3].endswith(inode)],
              pids=consistency.lock_pids(lock), holder=consistency.lock_holder(lock),
              refused=subprocess.run(['flock', '-n', lock, 'true']).returncode == 1)
shell.kill()
shell.wait()
answer['after'] = consistency.lock_pids(lock)
print(json.dumps(answer))
'''


def test_a_shell_queues_lock_is_seen_in_a_pid_namespace_of_its_own(tmp_path):
    """A container and a WSL distribution run in a pid namespace of their own, where /proc/locks leaves out a lock
    whose taker it cannot number: until record 7.490's second look, a shell queue's lock read as free there."""
    flock_program()
    answer = in_namespace('pid', OWN_PID_NAMESPACE, tmp_path / 'queue.lock', SHELL_QUEUE)
    assert answer['namespace'] != consistency.INITIAL_PID_NAMESPACE and answer['every'] is False
    assert answer['lines'] == [] and answer['refused']                 # held, and /proc/locks does not say so
    assert answer['pids'] == [answer['shell']]
    assert answer['holder'].startswith(f"a process (process {answer['shell']}, started "), answer['holder']
    assert answer['after'] == []


NO_LIST_OF_LOCKS = r'''
import json, os, subprocess, sys
from gator_workbench import consistency

lock, queue_line = sys.argv[1:3]
shell = subprocess.Popen(['sh', '-c', queue_line, 'sh', lock], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert shell.stdout.readline() == 'held\n'
done = subprocess.run(['mount', '-t', 'proc', '-o', 'subset=pid', 'proc', '/proc'], capture_output=True, text=True)
if done.returncode or os.path.exists('/proc/locks'):
    shell.kill()
    print('a /proc with the processes alone (subset=pid) cannot be mounted: ' + ' '.join(done.stderr.split()))
    sys.exit(77)
answer = dict(shell=shell.pid, pids=consistency.lock_pids(lock), holder=consistency.lock_holder(lock),
              refused=subprocess.run(['flock', '-n', lock, 'true']).returncode == 1)
shell.kill()
shell.wait()
answer['after'] = consistency.lock_pids(lock)
print(json.dumps(answer))
'''


def test_a_shell_queues_lock_is_seen_where_proc_has_no_list_of_locks(tmp_path):
    """The real thing of test_without_a_list_of_locks_the_descriptors_answer: /proc mounted subset=pid (Linux 5.8)."""
    flock_program()
    answer = in_namespace('pid', NO_LIST_OF_LOCKS, tmp_path / 'queue.lock', SHELL_QUEUE)
    assert answer['refused'] and answer['pids'] == [answer['shell']]   # held, and seen without the list
    assert answer['holder'].startswith(f"a process (process {answer['shell']}, started "), answer['holder']
    assert answer['after'] is None                                     # nobody is seen: "free" cannot be said there


OVERLAY = r'''
import contextlib, fcntl, json, os, subprocess, sys, time
from pathlib import Path
from gator_workbench import consistency

root, queue_line = Path(sys.argv[1]), sys.argv[2]
HOLD = """
import fcntl, os, struct, sys
kind, path = sys.argv[1:3]
if kind in ('handover', 'handover_and_hold'):    # takes the lock, leaves it to a child, and opens another file itself
    stream = open(path, 'ab')
    fcntl.flock(stream, fcntl.LOCK_EX)
    keeper = os.fork()
    if keeper:
        stream.close()
        other = open(sys.argv[3], 'rb')
        if kind == 'handover_and_hold':          # ... and holds a lock on that one
            fcntl.flock(other, fcntl.LOCK_EX)
        print('held', keeper, flush=True)
else:
    stream = open(path, 'rb' if kind in ('read', 'ofd') else 'ab')     # 'rb': a file of the lower layer stays there
    try:
        if kind == 'ofd':                    # a lock of the open file description: /proc/locks names no process (-1).
            # F_OFD_SETLK is 37 on Linux; a Python built against an older C library has no name for it
            fcntl.fcntl(stream, getattr(fcntl, 'F_OFD_SETLK', 37), struct.pack('hhqqi', fcntl.F_RDLCK, 0, 0, 0, 0))
        else:
            fcntl.flock(stream, fcntl.LOCK_EX)
        print('held', os.getpid(), flush=True)
    except OSError as refused:
        print('refused', refused, flush=True)
sys.stdin.read()
"""


def mount(*arguments):
    done = subprocess.run(['mount', *map(str, arguments)], capture_output=True, text=True)
    if done.returncode:
        print(f'mount -t {arguments[1]} was refused: ' + ' '.join(done.stderr.split()))
        sys.exit(77)


def hold(*arguments):
    process = subprocess.Popen([sys.executable, '-c', HOLD, *map(str, arguments)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
    words = process.stdout.readline().split()
    return process, int(words[1]) if words[:1] == ['held'] else None


def shell_queue(path, opened):
    process = subprocess.Popen(['sh', '-c', queue_line.replace('9>>', opened), 'sh', str(path)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline() == 'held\n'
    return process


def taken(path, mode) -> bool:
    """The truth: whether a second taker is refused. The lock it gets is let go with its descriptor."""
    with open(path, mode) as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def steady(reading):
    """`reading()`, each item once, once two readings in a row agree, each of them three joined: a reading of
    /proc/locks can lack a line or show one twice, never one that is not there."""
    last = None
    for _ in range(50):
        now = sorted({item for _ in range(3) for item in reading()})
        if now == last:
            return now
        last = now
    raise AssertionError('/proc/locks said something else at each reading')


every = int(consistency._lists_every_lock())       # whether the line of a lock whose taker has ended is listed
tries = []


def look(path=None, lines=None, **more):
    """The three looks at `path`, each made again - up to 1000 times - where a reading of /proc/locks that it made
    showed another number of lines for the file than `lines`, the number of the locks on it and on its namesake: a
    reading can lack a line or show one twice while other processes take and let go locks, and two such readings make
    a look answer as `lock_pids` says it can. The vote that keeps one such reading from deciding is pinned by
    test_a_line_shown_twice_by_one_reading_is_no_second_lock."""
    path = path or lock
    name = f'{consistency._lock_device(path)}:{consistency._kernel_inode(path) or path.stat().st_ino}'
    read = consistency._lock_list
    answer = {}
    for key, ask in (('same_number', lambda: consistency._lock_look(path)[1]),
                     ('pids', lambda: consistency.lock_pids(path)), ('holder', lambda: consistency.lock_holder(path))):
        for attempt in range(1, 1001):
            said = []
            consistency._lock_list = lambda: said.append(read()) or said[-1]
            try:
                answer[key] = ask()
            finally:
                consistency._lock_list = read
            if lines is None or all(sum(name in line.split() for line in text.splitlines()) == lines for text in said):
                break
        else:
            attempt = None                          # none of the 1000 had readings without a fault
        tries.append(attempt)
    return dict(answer, free=not taken(path, 'ab'), **more)


def end(*processes):
    for process in processes:
        process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()
    deadline = time.monotonic() + 10                # a child that kept a descriptor ends with the input
    while taken(lock, 'ab') or taken(namesake, 'rb') or taken(two_names, 'ab'):
        assert time.monotonic() < deadline
        time.sleep(0.02)


@contextlib.contextmanager
def hidden(pid):
    """Inside, the process is to the look what another user's is: what it has open cannot be listed. (Here everything
    runs as one user, who may read all of it: a stand-in for the kernel's refusal.)"""
    listdir = os.listdir

    def refusing(path='.'):
        if str(path) == f'/proc/{pid}/fd':
            raise PermissionError(13, os.strerror(13), str(path))
        return listdir(path)
    os.listdir = refusing
    try:
        yield
    finally:
        os.listdir = listdir


mount('-t', 'tmpfs', 'tmpfs', root)
for name in ('lower', 'upper', 'merged', 'third'):
    (root / name).mkdir()
for name in ('lower', 'upper', 'third'):            # `third`: a file system that is no part of the overlay
    mount('-t', 'tmpfs', 'tmpfs', root / name)
for name in ('lower/files', 'upper/files', 'upper/work'):
    (root / name).mkdir()
for number in range(40):
    (root / 'lower/files' / f'low{number:02d}').touch()
(root / 'lower/files/two-names.lock').touch()       # a lock file of the lower layer that has a second name there
os.link(root / 'lower/files/two-names.lock', root / 'lower/files/its-second-name')
mount('-t', 'overlay', 'overlay', '-o',
      f'lowerdir={root}/lower/files,upperdir={root}/upper/files,workdir={root}/upper/work', root / 'merged')
two_names = root / 'merged/two-names.lock'
below = {path.stat().st_ino: path for path in sorted((root / 'merged').glob('low*'))}
for number in range(80):                            # a file made through the overlay is one of the upper layer
    lock = root / 'merged' / f'up{number:02d}'
    lock.touch()
    if lock.stat().st_ino in below:
        break
else:
    print('no two files with the same inode number in the two layers')
    sys.exit(77)
namesake = below[lock.stat().st_ino]
device = lambda path: '%02x:%02x' % (os.major(path.stat().st_dev), os.minor(path.stat().st_dev))
out = dict(stat=device(lock), namesake=device(namesake), inode=lock.stat().st_ino,
           device=consistency._lock_device(lock), free=look(lines=0))

holder, pid = hold('flock', lock)
out['listed'] = steady(lambda: [line.split()[-3] for line in Path('/proc/locks').read_text().splitlines()
                                if f' {pid} ' in line and line.split()[-3].endswith(f':{lock.stat().st_ino}')])
out['held'] = look(lines=1, process=pid)
end(holder)

holder, pid = hold('read', namesake)                # a living process holds the namesake only
out['namesake_held'] = look(lines=1)
end(holder)

shell = shell_queue(namesake, '9<')                 # a shell queue does: its taker has ended
out['namesake_queue'] = look(lines=every)
end(shell)

holder, pid = hold('ofd', namesake)                 # a lock that names no process
out['namesake_ofd'] = look(lines=1) if pid else None  # None: it was refused
end(holder)

taker, keeper = hold('handover', lock, namesake)    # the lock is held; its taker has only the namesake open
out['handed_over'] = look(lines=1, process=keeper)
end(taker)

shell = shell_queue(lock, '9>>')
out['queue'] = look(lines=every, process=shell.pid)
end(shell)

other, _ = hold('read', namesake)                   # both are held, by two processes
holder, pid = hold('flock', lock)
out['both'] = look(lines=2, process=pid)
end(other, holder)

out['after'] = look(lines=0)

# A file of the lower layer with two names, opened for appending: the overlay copies it up, stat() then gives the
# copy's inode number and the kernel goes on naming the file by the old one
numbers = [two_names.stat().st_ino]
shell = shell_queue(two_names, '9>>')
numbers += [two_names.stat().st_ino, consistency._kernel_inode(two_names)]
out['two_names'] = look(two_names, lines=every, process=shell.pid, numbers=numbers)
end(shell)
out['two_names_after'] = look(two_names, lines=0)

# A file with the lock file's inode number on a file system that is no part of the overlay. The lock is taken by a
# process that leaves it to a child and itself holds a lock on that file; what the child has open cannot be read
other = None
for number in range(300):
    (root / 'third' / f'file{number:03d}').touch()
    if (root / 'third' / f'file{number:03d}').stat().st_ino == lock.stat().st_ino:
        other = root / 'third' / f'file{number:03d}'
        break
if other is not None:
    taker, keeper = hold('handover_and_hold', lock, other)
    with hidden(keeper):
        out['elsewhere'] = look(lines=1, process=keeper, taker=taker.pid)
    end(taker)
    deadline = time.monotonic() + 10
    while taken(other, 'rb'):
        assert time.monotonic() < deadline
        time.sleep(0.02)
out['at_the_end'] = look(lines=0)
out['tries'] = tries
print(json.dumps(out))
'''


def test_on_an_overlay_over_two_file_systems_the_holder_is_told_from_a_namesakes(tmp_path):
    """The real thing, in a mount namespace of its own: an overlay whose layers are two tmpfs, the lock file in the
    upper layer and a file with the same inode number in the lower one. Before record 7.490 the look found no holder
    there at all (stat 00:2b:9, /proc/locks 00:2a:9); its first repair read a held lock as free when the taker had
    passed its descriptor on and had the namesake open, and a free one as held while a shell queue held the namesake;
    its second one read as free a lower-layer file with two names, and a lock whose taker held a file with the same
    number on a third file system. Each look is made again where a reading of /proc/locks showed another number of
    lines for the file than it has: beside 300 locks taken and let go in a loop, a free lock read as held in 9 runs of
    20 (the third review of record 7.490); the three looks made again together then needed up to 599 tries in 200
    runs, each made again on its own up to 28 (the fourth review)."""
    flock_program()
    folder = tmp_path / 'overlay'
    folder.mkdir()
    out = in_namespace('mount', OVERLAY, folder, SHELL_QUEUE)
    # the premise: stat() and /proc/locks name the file by other devices, and so do the two layers
    assert out['listed'] == [f"{out['device']}:{out['inode']}"]
    assert len({out['stat'], out['namesake'], out['device']}) == 3
    assert None not in out['tries'], out['tries']                     # each look had readings without a fault
    looks = {name: answer for name, answer in out.items() if isinstance(answer, dict)}
    assert [name for name, answer in looks.items() if not answer['free'] and not answer['pids']] == [], \
        'a held lock was read as a free one'
    free = dict(pids=[], holder=None, same_number=False, free=True)
    assert out['free'] == free and out['after'] == free and out['at_the_end'] == free
    # a lock on the namesake only: this one is free. Until the fourth review of record 7.490 a refused OFD lock passed
    # here, and this machine's Python, which has no name for F_OFD_SETLK, never took one
    for name in ('namesake_held', 'namesake_queue', 'namesake_ofd'):
        assert out[name] == free, (name, out[name])
    for name in ('held', 'handed_over', 'queue', 'both'):              # held, and the process that keeps it is named
        answer = out[name]
        assert not answer['free'] and answer['pids'] and not answer['same_number'], (name, answer)
        assert f"(process {answer['process']}, started " in answer['holder'], (name, answer)
    assert out['held']['pids'] == [out['held']['process']] and out['both']['pids'] == [out['both']['process']]
    # The lower layer's file with two names, held by a shell queue: read as free until the look took the number the
    # kernel names the file by (here stat() gave 31 once it was written, and /proc/locks 00:2b:26)
    answer = out['two_names']
    assert not answer['free'] and answer['pids'] and not answer['same_number'], answer
    assert f"(process {answer['process']}, started " in answer['holder'], answer
    assert out['two_names_after'] == free
    # A lock on a file of a third file system with the same number explains no line: the lock is held, by a process
    # that cannot be read - until then the taker's lock on that other file cancelled the line, and the answer was free
    answer = out.get('elsewhere')
    assert answer, 'no file with the lock file\'s inode number could be made on a third file system'
    assert not answer['free'] and answer['pids'] == [answer['taker']] and answer['same_number'], answer
    assert answer['holder'].startswith(f"a process that cannot be looked at (process {answer['taker']} took the lock;")
    assert answer['holder'].endswith(consistency.SAME_NUMBER), answer
