"""Who holds a lock, read without taking it (`consistency.lock_pids`, `lock_holder`, `_keepers`; record 7.490).

The page asks this of a Virtuoso session's lock, of a queue's lock and of a cell's lock before it sends work anywhere:
a held lock read as a free one sends the page's work into a session that a queue or a run is using. Three things made
the look miss a held lock. Each is shown here on the real thing wherever the machine lets it be made:
- stat() and /proc/locks name the file by other devices (btrfs, an overlay whose layers are on two file systems);
- the process that took the lock has ended and left it to another (a shell queue's flock(1));
- in a pid namespace of its own (a container, a WSL distribution) /proc/locks has no line at all for such a lock.
REAL locks of REAL processes in pytest's temporary folder; no Virtuoso, no simulation."""
from collections import Counter
import fcntl
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

from gator_workbench import consistency
from helpers import flock_program, holder_of, in_namespace, let_go, SHELL_QUEUE, shell_queue


def listed(lock, pid=None) -> list:
    """The lines /proc/locks has for the file `lock` (those of process `pid` only): held, and waited for ("->")."""
    inode = f':{Path(lock).stat().st_ino}'
    return [line for line in Path('/proc/locks').read_text().splitlines()
            if line.split()[-3].endswith(inode) and (pid is None or f' {pid} ' in line)]


def proc_locks(monkeypatch, *lines):
    """/proc/locks says `lines` and nothing else, for the rest of the test."""
    read_text = Path.read_text
    monkeypatch.setattr(Path, 'read_text', lambda self, *a, **k: ''.join(f'{line}\n' for line in lines)
                        if str(self) == '/proc/locks' else read_text(self, *a, **k))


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
    ordinary descriptor of the file. The look opens the file for nothing (O_PATH) and reads the rest from /proc."""
    lock = tmp_path / 'session.lock'
    with open(lock, 'a+') as stream:
        fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert len(listed(lock, os.getpid())) == 1 and 'POSIX' in listed(lock, os.getpid())[0]
        consistency._lock_device(lock)
        assert consistency.lock_pids(lock) == [os.getpid()]
        assert consistency._keepers(lock.stat()) == ([os.getpid()], Counter())
        assert f'(process {os.getpid()}, started ' in consistency.lock_holder(lock)
        assert len(listed(lock, os.getpid())) == 1, "the look dropped the asking process's own lock"


# ---- who keeps a lock: the descriptors of the processes ------------------------------------------------------------
def test_who_keeps_a_lock_is_read_from_the_descriptors(tmp_path):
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


def test_a_lock_whose_taker_has_ended_is_still_held_and_its_keeper_is_named(tmp_path):
    """A shell queue (`helpers.SHELL_QUEUE`): flock(1) takes the lock and ends at once, the shell keeps it. /proc/locks
    names flock(1) - and in a pid namespace of its own it has no line for the lock."""
    queue = tmp_path / 'queue.lock'
    shell = shell_queue(queue)
    try:
        pids = consistency.lock_pids(queue)
        assert pids, 'a held lock was read as a free one'
        if consistency._lists_every_lock():                 # the initial pid namespace: the taker's number stays listed
            [taker] = pids
            assert taker != shell.pid and not Path(f'/proc/{taker}').exists()
        else:                                               # a container, WSL: no line, and the keeper is found
            assert listed(queue) == [] and pids == [shell.pid]
        assert consistency._keepers(queue.stat()) == ([shell.pid], Counter())
        holder = consistency.lock_holder(queue)
        assert holder and holder.startswith(f'a process (process {shell.pid}, started '), holder
    finally:
        let_go(shell)
    assert consistency.lock_pids(queue) == [] and consistency.lock_holder(queue) is None


# A queue's shell and a run it started, which inherited the shell's descriptor 9 and ends when the shell has ended.
QUEUE_WITH_A_RUN = ('exec 9>>"$1"; flock -n 9 || exit 3; '
                    'sh -c \'while kill -0 "$1" 2>/dev/null; do sleep 0.1; done\' sh $$ & echo held $!; read line')


def test_of_several_keepers_the_one_started_first_is_named(tmp_path):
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


def test_the_process_named_is_one_that_keeps_the_lock(tmp_path):
    """A lock handed over as `RunLock` hands one over: its taker passes the descriptor to a child and closes its own.
    /proc/locks goes on naming the taker, which lives and keeps nothing."""
    lock = tmp_path / 'session.lock'
    taker = subprocess.Popen([sys.executable, '-c', HAND_OVER, str(lock)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        keeper = int(taker.stdout.readline().split()[1])
        assert consistency.lock_pids(lock) == [taker.pid]
        assert consistency._keepers(lock.stat()) == ([keeper], Counter())
        assert f'(process {keeper}, started ' in consistency.lock_holder(lock)
    finally:
        let_go(taker)                                                  # the child ends with the input they shared
    wait_until(lambda: consistency.lock_pids(lock) == [])


# ---- what /proc/locks says, and what it cannot say -----------------------------------------------------------------
def test_a_line_of_the_file_systems_device_counts_unless_a_namesake_explains_it(tmp_path, monkeypatch):
    """btrfs, and an overlay whose layers are on two file systems: stat() names the file by another device than
    /proc/locks does (stat 00:2b:9, /proc/locks 00:2a:9), and /proc/locks names a file of another layer or subvolume
    with the same inode number alike. Here /proc/locks is made to say what an overlay's would; the real thing is
    test_on_an_overlay_over_two_file_systems_the_holder_is_told_from_a_namesakes."""
    lock = tmp_path / 'session.lock'
    number = lambda: lock.stat().st_ino
    holder = holder_of(lock)
    try:
        proc_locks(monkeypatch, f'1: FLOCK  ADVISORY  WRITE {holder.pid} ff:ff:{number()} 0 EOF')
        monkeypatch.setattr(consistency, '_lock_device', lambda path: 'ff:ff')          # the file system's own device
        assert consistency._lock_look(lock) == ([holder.pid], False)
        assert f'(process {holder.pid}, started ' in consistency.lock_holder(lock)
    finally:
        let_go(holder)
    # Nobody holds it now, and a line names its inode number:
    line = f'1: FLOCK  ADVISORY  WRITE {os.getpid()} ff:ff:{number()} 0 EOF'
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
    monkeypatch.setattr(consistency, '_keepers', lambda stat, only=None: ([], Counter({os.getpid(): 1})))
    assert consistency._lock_look(lock) == ([], False) and consistency.lock_holder(lock) is None
    proc_locks(monkeypatch, line, line.replace('1:', '2:'))
    assert consistency._lock_look(lock) == ([os.getpid()], True)


def test_a_holder_that_cannot_be_looked_at_holds_the_lock_all_the_same(tmp_path, monkeypatch):
    """A lock nobody who can be looked at keeps: the answer is words, never None and never an error. With /proc
    mounted hidepid=1 `lock_holder` raised PermissionError for another user's holder (the review of record 7.490)."""
    lock = tmp_path / 'session.lock'
    lock.touch()
    ended = subprocess.Popen([sys.executable, '-c', 'pass'])
    ended.wait()                                                       # a process number that nobody has now
    proc_locks(monkeypatch, f'1: FLOCK  ADVISORY  WRITE {ended.pid} {key_of(lock)} 0 EOF')
    assert consistency.lock_pids(lock) == [ended.pid]
    assert consistency.lock_holder(lock) == (
        f'a process that cannot be looked at (process {ended.pid} took the lock; it, or the process it left the lock '
        "to, is another user's or runs outside this container)")
    proc_locks(monkeypatch, f'1: OFDLCK ADVISORY  WRITE -1 {key_of(lock)} 0 EOF')        # no process is named
    assert consistency.lock_pids(lock) == [-1]
    assert consistency.lock_holder(lock) == ('a process that cannot be looked at (the lock names no process: it is '
                                             'one of an open file description, or one taken from another machine)')
    other = subprocess.Popen([sys.executable, '-c', 'import sys\nsys.stdin.read()'], stdin=subprocess.PIPE)
    try:
        # A process that lives, can be read and keeps nothing: the taker's number was given out again, or the taker
        # passed the lock on. It is not named as the holder.
        proc_locks(monkeypatch, f'1: FLOCK  ADVISORY  WRITE {other.pid} {key_of(lock)} 0 EOF')
        assert consistency.lock_holder(lock).startswith(
            f'a process that cannot be looked at (process {other.pid} took the lock;')
        # Another user's process that lives: its descriptors are not this user's to read, and it is named
        refuse = lambda code, path: (_ for _ in ()).throw(PermissionError(code, os.strerror(code), str(path)))
        listdir = os.listdir
        monkeypatch.setattr(os, 'listdir', lambda path='.': refuse(13, path)
                            if str(path) == f'/proc/{other.pid}/fd' else listdir(path))
        assert consistency.lock_holder(lock).startswith(f'a process (process {other.pid}, started ')
        read_bytes = Path.read_bytes                                   # hidepid=1: nothing of it can be read
        monkeypatch.setattr(Path, 'read_bytes', lambda self: refuse(1, self)
                            if str(self) == f'/proc/{other.pid}/cmdline' else read_bytes(self))
        assert consistency.lock_holder(lock).startswith(
            f'a process that cannot be looked at (process {other.pid} took the lock;')
    finally:
        let_go(other)


# ---- the real thing: a pid namespace of its own, and an overlay over two file systems ------------------------------
OWN_PID_NAMESPACE = r'''
import json, os, subprocess, sys
from gator_workbench import consistency

lock, queue_line = sys.argv[1:3]
shell = subprocess.Popen(['sh', '-c', queue_line, 'sh', lock], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
assert shell.stdout.readline() == 'held\n'
inode = f':{os.stat(lock).st_ino}'
answer = dict(namespace=os.readlink('/proc/self/ns/pid'), shell=shell.pid,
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
    assert answer['namespace'] != consistency.INITIAL_PID_NAMESPACE
    assert answer['lines'] == [] and answer['refused']                 # held, and /proc/locks does not say so
    assert answer['pids'] == [answer['shell']]
    assert answer['holder'].startswith(f"a process (process {answer['shell']}, started "), answer['holder']
    assert answer['after'] == []


OVERLAY = r'''
import fcntl, json, os, subprocess, sys, time
from pathlib import Path
from gator_workbench import consistency

root, queue_line = Path(sys.argv[1]), sys.argv[2]
HOLD = """
import fcntl, os, struct, sys
kind, path = sys.argv[1:3]
if kind == 'handover':                       # takes the lock, leaves it to a child, and opens the namesake itself
    stream = open(path, 'ab')
    fcntl.flock(stream, fcntl.LOCK_EX)
    keeper = os.fork()
    if keeper:
        stream.close()
        other = open(sys.argv[3], 'rb')
        print('held', keeper, flush=True)
else:
    stream = open(path, 'rb' if kind in ('read', 'ofd') else 'ab')     # 'rb': a file of the lower layer stays there
    try:
        if kind == 'ofd':                    # a lock of the open file description: /proc/locks names no process (-1)
            fcntl.fcntl(stream, fcntl.F_OFD_SETLK, struct.pack('hhqqi', fcntl.F_RDLCK, 0, 0, 0, 0))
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


def look(**more):
    same_number = consistency._lock_look(lock)[1]
    return dict(pids=consistency.lock_pids(lock), holder=consistency.lock_holder(lock), same_number=same_number,
                free=not taken(lock, 'ab'), **more)


def end(*processes):
    for process in processes:
        process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()
    deadline = time.monotonic() + 10                # a child that kept a descriptor ends with the input
    while taken(lock, 'ab') or taken(namesake, 'rb'):
        assert time.monotonic() < deadline
        time.sleep(0.02)


mount('-t', 'tmpfs', 'tmpfs', root)
for name in ('lower', 'upper', 'merged'):
    (root / name).mkdir()
mount('-t', 'tmpfs', 'tmpfs', root / 'lower')
mount('-t', 'tmpfs', 'tmpfs', root / 'upper')
for name in ('lower/files', 'upper/files', 'upper/work'):
    (root / name).mkdir()
for number in range(40):
    (root / 'lower/files' / f'low{number:02d}').touch()
mount('-t', 'overlay', 'overlay', '-o',
      f'lowerdir={root}/lower/files,upperdir={root}/upper/files,workdir={root}/upper/work', root / 'merged')
below = {path.stat().st_ino: path for path in sorted((root / 'merged').iterdir())}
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
           device=consistency._lock_device(lock), free=look())

holder, pid = hold('flock', lock)
out['listed'] = [line.split()[-3] for line in open('/proc/locks')
                 if f' {pid} ' in line and line.split()[-3].endswith(f':{lock.stat().st_ino}')]
out['held'] = look(process=pid)
end(holder)

holder, pid = hold('read', namesake)                # a living process holds the namesake only
out['namesake_held'] = look()
end(holder)

shell = shell_queue(namesake, '9<')                 # a shell queue does: its taker has ended
out['namesake_queue'] = look()
end(shell)

holder, pid = hold('ofd', namesake)                 # a lock that names no process
out['namesake_ofd'] = look() if pid else None
end(holder)

taker, keeper = hold('handover', lock, namesake)    # the lock is held; its taker has only the namesake open
out['handed_over'] = look(process=keeper)
end(taker)

shell = shell_queue(lock, '9>>')
out['queue'] = look(process=shell.pid)
end(shell)

other, _ = hold('read', namesake)                   # both are held, by two processes
holder, pid = hold('flock', lock)
out['both'] = look(process=pid)
end(other, holder)

out['after'] = look()
print(json.dumps(out))
'''


def test_on_an_overlay_over_two_file_systems_the_holder_is_told_from_a_namesakes(tmp_path):
    """The real thing, in a mount namespace of its own: an overlay whose layers are two tmpfs, the lock file in the
    upper layer and a file with the same inode number in the lower one. Before record 7.490 the look found no holder
    there at all (stat 00:2b:9, /proc/locks 00:2a:9); its first repair read a held lock as free when the taker had
    passed its descriptor on and had the namesake open, and a free one as held while a shell queue held the namesake."""
    flock_program()
    folder = tmp_path / 'overlay'
    folder.mkdir()
    out = in_namespace('mount', OVERLAY, folder, SHELL_QUEUE)
    # the premise: stat() and /proc/locks name the file by other devices, and so do the two layers
    assert out['listed'] == [f"{out['device']}:{out['inode']}"]
    assert len({out['stat'], out['namesake'], out['device']}) == 3
    looks = {name: answer for name, answer in out.items() if isinstance(answer, dict)}
    assert [name for name, answer in looks.items() if not answer['free'] and not answer['pids']] == [], \
        'a held lock was read as a free one'
    free = dict(pids=[], holder=None, same_number=False, free=True)
    assert out['free'] == free and out['after'] == free
    for name in ('namesake_held', 'namesake_queue', 'namesake_ofd'):   # a lock on the namesake only: this one is free
        assert out[name] in (free, None), (name, out[name])
    assert out['namesake_held'] and out['namesake_queue']
    for name in ('held', 'handed_over', 'queue', 'both'):              # held, and the process that keeps it is named
        answer = out[name]
        assert not answer['free'] and answer['pids'] and not answer['same_number'], (name, answer)
        assert f"(process {answer['process']}, started " in answer['holder'], (name, answer)
    assert out['held']['pids'] == [out['held']['process']] and out['both']['pids'] == [out['both']['process']]
