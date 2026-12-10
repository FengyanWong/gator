"""The check before every run of a saved task (Virtuoso task flow, part 4).

The user asked for "frontend backend and virtuoso side consistency" (2026-09-21). A run runs exactly one saved task
on its working copy, so three sides must say the same thing before any costed simulation:

1. the rows of the three editors (Parameters, Probes, Specs) and the saved task file (``task.json``) - offline. Static
   validation says it while you edit (``task_not_saved``, blocking), so Start is not even offered on a difference;
2. the saved task and its working copy in Virtuoso: the run adapter connects (creation receipt, no ADE/Maestro window,
   the copy still has the recorded sizes), Virtuoso exports the testbench netlist and the export is compared with the
   recorded topology and every parameter, and the deck is written without simulating (``profile_preflight``);
3. a task measured by Maestro: the copy's Maestro test, read back, against the task file's ``maestro`` part.

Start, "Baseline simulation" and Resume run parts 2 and 3 right after the connection gate
(``runs.prepare_run``) and create nothing on a difference; "Check now" in the task's block runs all three on its own.
Read-only, no simulation, no budget. It replaces "Check against Virtuoso", which was part 2 alone.

Not compared (yet): the user's own cell against the working copy. A copy is made once; a change of the cell after it
is not taken over.
"""
from __future__ import annotations

from contextlib import contextmanager
import threading

from .connection import named_or_active
from .paths import bridge_cell_lock, bridge_session_lock
from .run_lock import RunLock
from .security import redact
from .storage.dataset import utcnow
from .virtuoso_setup import differences
# re-exported: moved to saved_rows.py by the refactoring (docs/plan-refactoring.md)
from .saved_rows import (SECTIONS, FIX_ROWS, FIX_NEWER, saved_task, QUANTITY_FIELDS, _brief, row_differences,
                         describe_rows, _FILES, _read_json, revision_file, _models, _rows, _file_rows, unsaved_rows,
                         undone_by_saving, undone_lines, describe_undone)

_MAX_MAESTRO_DETAILS = 8


FIX_COPY = (
    'The working copy was changed in Virtuoso after the task was saved: undo the change in Virtuoso, or press Save '
            'as to make a new task from the copy as it is now.')
# Another real run or check holds the run adapter's session lock (record 7.207): nothing is wrong with the task.
FIX_BUSY = (
    'Nothing in the task or its working copy needs changing: check again when that run has ended. A run started '
            'from this page stops with Abort; one started from a command line stops there.')
TITLES = dict(
    editors='The editors hold the rows of the saved task',
    profile='The task\'s files pass the checks of the real backend',
    connect=
        'The run adapter reaches the working copy: its creation record matches, no ADE/Maestro window is open on '
        'it, and it still has the recorded sizes',
    export='The netlist Virtuoso exports from the working copy matches the saved task: topology and every parameter',
    deck='The simulation deck is written (not run)',
    close='The run adapter let go of the working copy',
    maestro='The working copy\'s Maestro test says what the task says: outputs, specs, analyses, variables, bindings',
    gate='The connection allows the check',
    connection='A connection is chosen',
    busy='No other real run is using Virtuoso')
FAILED = dict(
    editors='The editors differ from the saved task',
    profile='The task\'s files do not pass the checks of the real backend',
    connect='The run adapter could not use the working copy',
    export='The working copy in Virtuoso differs from the saved task',
    deck='The simulation deck could not be written',
    close='The run adapter did not let go of the working copy cleanly',
    maestro='The working copy\'s Maestro test differs from the task',
    gate='The connection gate blocked the check',
    connection='No connection is chosen',
    busy='Another real run is using Virtuoso, so the working copy could not be checked')
# What a holder of the session lock is, by its command line: the page's run worker, a command-line run, a Corner check,
# another check (profile_preflight). `lock_holder` names the process that started a multiprocessing lane.
_HOLDERS = (('gator_workbench.worker', 'a run started from a workbench page'),
            ('gator_workbench.cli run', 'a run started from a command line'),
            ('gator-workbench run', 'a run started from a command line'),     # the README's console script
            ('gator_workbench.corner_check', 'a Corner check'),
            ('gator_workbench.profile_preflight', 'another check or a run\'s start check'))


def _step(step, ok, *, detail=None, fix=None, **more) -> dict:
    return dict(step=step, ok=ok, title=TITLES[step] if ok else FAILED[step], detail=detail,
        **({} if ok else dict(fix=fix)), **more)


def editors_step(config, name, saved) -> dict:
    """Report whether the Parameters, Probes, and Specs rows match the saved task revision."""
    differences = row_differences(config, saved)
    if not differences:
        return _step('editors', True,
            detail=f'Parameters, Probes and Specs are those of revision {saved.get("revision")}.')
    return _step('editors', False, fix=FIX_ROWS, detail=' '.join(describe_rows(section, lines, name=name,
        revision=saved.get('revision'))
                                                                  for section, lines in differences.items()))


def _gate_step(exc) -> dict:
    gate = getattr(exc, 'gate', None) or {}
    layers = ', '.join([*(gate.get('blocking') or []),
        *(gate.get('uncertain') or [])]) or gate.get('status') or 'unknown'
    return _step('gate', False, detail=f'{exc} ({layers}).',
        fix='Bring the link up in the Connection window, then check again.')


def _lock_device(path) -> str | None:
    """The device /proc/locks names the file at `path` by ("00:2a"): that of its mount in /proc/self/mountinfo, the file
    system's own. stat() gives another one on an overlay whose layers are on two file systems (the layer's: stat
    00:2b:9, /proc/locks 00:2a:9, tried 2026-12-01) and on btrfs (the subvolume's). The mount is the one of a descriptor
    opened with O_PATH: opened for nothing - no read, no lock, no copy-up on an overlay, and closing it lets go of no
    lock of this process. None when no mount has that id."""
    import os
    from pathlib import Path
    descriptor = os.open(path, os.O_PATH | os.O_CLOEXEC)
    try:
        info = Path(f'/proc/self/fdinfo/{descriptor}').read_text()
    finally:
        os.close(descriptor)
    mount = next(line.split()[1] for line in info.splitlines() if line.startswith('mnt_id:'))
    for line in Path('/proc/self/mountinfo').read_text(errors='replace').splitlines():
        fields = line.split(' ', 3)
        if fields[0] == mount:
            major, minor = (int(number) for number in fields[2].split(':'))
            return f'{major:02x}:{minor:02x}'
    return None


# The pid namespace every other one descends from (the kernel's PROC_PID_INIT_INO: the same number on every Linux).
INITIAL_PID_NAMESPACE = 'pid:[4026531836]'
# What `lock_holder` adds where a lock is named by its inode number and file system alone (`_look`).
SAME_NUMBER = (' - or the lock is on another file with the same inode number on this file system, which cannot be told '
               'apart from here')
# What `lock_holder` adds where it names the process that took the lock without seeing it keep the lock - and, where
# that process is a lane and the run that started it is named (`_HOLDERS`), what it adds instead.
TAKER_ONLY = ' - it took the lock, and what it has open cannot be read: it may have left the lock to another process'
LANE_TOOK = (' - its lane, process {}, took the lock, and what that lane has open cannot be read: it may have left the '
             'lock to another process')
# What `lock_holder` names a lane by where the process that started it - its run, or a lane of that run - has ended:
# whoever took the lane over has nothing to do with the lock. Which of the two ended cannot be told (the fifth review of
# record 7.490: a lane of a lane whose middle lane was killed was "a lane of a run that is no longer there" while its
# run worked on).
ORPHAN = 'a lane whose run, or the lane that started it, is no longer there'
# The kinds of line, in /proc/locks and in a descriptor's fdinfo, that refuse no taker of a lock: what a file server
# puts on a file it has handed to a client. Every other kind counts - FLOCK, and POSIX and OFDLCK alike: a flock on a
# Windows drive is listed as POSIX (record 7.478), and what kind a file system makes of a flock cannot be asked.
NOT_A_LOCK = ('LEASE', 'DELEG', 'LAYOUT')
_READING = threading.local()                                   # `one_reading`: the descriptors read for this thread


def _lists_every_lock() -> bool:
    """Whether /proc/locks names the locks of every process: the one of the INITIAL pid namespace does. In any other -
    a container, a WSL 2 distribution - the kernel leaves out a lock whose taker it cannot number there: one that has
    ended (a shell queue's flock(1)) and one outside the namespace. Not a line with pid 0: no line, while a second
    taker is refused (tried 2026-12-08 under `unshare --pid --fork --mount-proc`). False where the namespace cannot be
    read. Only the words of `lock_holder` depend on it: even where it is True a reading can lack a line (`_lock_list`),
    so no line is never taken by itself to mean that a lock is free (`_look`)."""
    import os
    try:
        return os.readlink('/proc/self/ns/pid') == INITIAL_PID_NAMESPACE
    except OSError:
        return False


def _lock_list() -> str:
    """/proc/locks, read to its end. The kernel hands this list out about a page a read - some 75 locks - and takes
    each further read up at a position in its list, not at a lock: when a lock before that position is let go between
    two reads, the locks behind it move up and one of them is never shown. Tried 2026-12-08 with 400 other locks that
    came and went: a lock held without a break had no line in 6 of 21,822 readings. That the text came in one read
    does not make it whole: a read ends where the next lock - with the takers that wait for it, one line each - does
    not fit, and when the list has got shorter meanwhile the next read finds nothing (the second review of record
    7.490 forced it: 4,069 bytes, then 0, and the line of a held lock missing, 3 times in 4). And when the list has
    grown between two reads, the next read shows again locks that were shown, once or many times: in a pid namespace
    of its own, where the whole list a process may see comes in one read, a held lock was listed 2 to 27 times in 838
    of 163,237 readings while 300 locks of the initial namespace came and went, and twice in 1,564,481 on a quiet
    machine (2026-12-08). Nothing can tell a reading that is whole from one that is not."""
    import os
    descriptor = os.open('/proc/locks', os.O_RDONLY | os.O_CLOEXEC)
    try:
        parts = [os.read(descriptor, 1 << 20)]
        while parts[-1]:
            parts.append(os.read(descriptor, 1 << 20))
    finally:
        os.close(descriptor)
    return b''.join(parts).decode(errors='replace')


def _kernel_inode(path) -> int | None:
    """The inode number by which the kernel names the file at `path` in /proc/locks and in a descriptor's lock line:
    the line "ino:" in the fdinfo of a descriptor opened with O_PATH (Linux 5.14; None before it). On an overlay
    stat() gives another number for a file of the lower layer that has two names and was opened for writing: the copy
    has the upper file's number, the kernel's inode keeps the lower one (tried 2026-12-08: stat 31, /proc/locks
    00:2b:26, and the lock of a shell queue was read as free)."""
    import os
    descriptor = os.open(path, os.O_PATH | os.O_CLOEXEC)
    try:
        info = _proc_bytes(f'/proc/self/fdinfo/{descriptor}')
    finally:
        os.close(descriptor)
    return next((int(line.split()[1]) for line in info.splitlines() if line.startswith(b'ino:')), None)


def _proc_bytes(path) -> bytes:
    """An fdinfo file, whole: the kernel hands one out in one piece, however long (tried 2026-12-08 with 4,000 lock
    lines, 257,830 bytes). Not for a list such as /proc/locks or mountinfo, which comes about a page a read
    (`_lock_list`). os.open and os.read: two thirds of the time of open() where thousands are read."""
    import os
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        parts = []
        while True:
            parts.append(os.read(descriptor, 65536))
            if len(parts[-1]) < 65536:
                return b''.join(parts)
    finally:
        os.close(descriptor)


def _proc_stat(pid, part='stat') -> list:
    """What /proc/<pid>/stat - or `part`, a thread's "task/<tid>/stat" - says after the process's name: from field 3 of
    proc(5), the state. The kernel cuts a name at 15 bytes, also inside a character, so the file need not be UTF-8 (the
    third review of record 7.490)."""
    from pathlib import Path
    return Path(f'/proc/{pid}/{part}').read_bytes().decode(errors='replace').rsplit(')', 1)[1].split()


def _first_of_its_namespace(pid) -> bool:
    """Whether process `pid` is process 1 of its pid namespace: 1 here, or a process whose NSpid line - its number in
    each pid namespace from this one down to its own (Linux 4.1) - ends in 1. Seen from outside a container, the
    container's process 1 has another number, and it takes over the lanes of a killed run all the same (the fifth review
    of record 7.490)."""
    if pid == 1:
        return True
    try:
        line = next((line for line in _proc_bytes(f'/proc/{pid}/status').splitlines() if line.startswith(b'NSpid:')),
                    b'')
    except OSError:
        return False
    return line.split()[-1:] == [b'1']


def _pipes(pid):
    """The pipes process `pid` has open above its standard three descriptors ("pipe:[123]"), or None where they cannot
    be read: another user's process, an undumpable one, one that has ended. A process whose first thread has ended while
    another works on lists them under that thread alone. multiprocessing keeps pipes between a lane and the process that
    started it - the run's resource tracker's, and the two each lane is started with - and a process that took the lane
    over has none of them (the fifth review of record 7.490: three such pipes, and none with process 1 once the run was
    killed); stdin, stdout and stderr, which a container's processes may all share, are left out."""
    import os
    base = f'/proc/{pid}'
    try:
        try:
            names = os.listdir(f'{base}/fd')
        except PermissionError:                                # another user's - or this user's, its first thread ended
            if os.stat(base).st_uid != os.geteuid():
                return None
            names = None
        if not names:
            for thread in os.listdir(f'/proc/{pid}/task'):
                if thread != str(pid):
                    try:
                        listed = os.listdir(f'/proc/{pid}/task/{thread}/fd')
                    except OSError:
                        continue
                    base, names = f'/proc/{pid}/task/{thread}', listed
                    if names:
                        break
    except OSError:
        return None                                            # it has ended
    if names is None:
        return None                                            # no list of its could be read: an undumpable process
    found = set()
    for name in names:
        if name not in ('0', '1', '2'):
            try:
                link = os.readlink(f'{base}/fd/{name}')
            except OSError:
                continue                                       # closed meanwhile
            if link.startswith('pipe:'):
                found.add(link)
    return found


def _locked_descriptors(only=None) -> list:
    """Every descriptor that carries a lock, among those of the processes that can be looked at (the processes `only`,
    or all of /proc): (process, the descriptor's link under /proc, its lock lines as fields). A lock belongs to an open
    file, and /proc/<pid>/fdinfo/<n> has a line "lock:" for each lock its descriptor carries: whoever took it, also a
    process that has ended, and in every pid namespace (tried 2026-12-08: "lock:\\t1: FLOCK  ADVISORY  WRITE 0
    fe:00:837619 0 EOF" in a shell queue's descriptor 9, where /proc/locks had no line).
    Only a descriptor of a file is read (its link is a path: no socket, pipe or event descriptor). A process whose
    first thread has ended while another works on lists no descriptor of its own: those of that thread are read. All
    of /proc is listed again after the reading, and a process started meanwhile is read too: a lock passes to a child
    whose parent then ends.
    Not seen: what another user's process keeps; a process that has made itself undumpable, or is outside this user
    namespace; a thread with a descriptor table of its own; a lock kept by a memory mapping alone, or by a descriptor
    on its way through a socket; a lock that passes to a process read before, while the reading goes on.
    About 8 microseconds a descriptor of a file and 3 for any other (2026-12-08: 45 ms for 10,900 descriptors of 300
    processes, a third of them files, on a loaded machine). While a descriptor's fdinfo is read the kernel holds its
    open file: a lock whose last descriptor is closed in that moment is let go a few microseconds later."""
    import os
    kinds = tuple(kind.encode() for kind in NOT_A_LOCK)
    everybody = lambda: [int(name) for name in os.listdir('/proc') if name.isdigit()]
    found, read, pids = [], set(), (everybody() if only is None else list(only))
    for _ in range(4):
        for pid in pids:
            base = f'/proc/{pid}'
            try:
                try:
                    names = os.listdir(f'{base}/fd')
                except PermissionError:                        # another user's - or this user's, its first thread ended
                    if os.stat(base).st_uid != os.geteuid():
                        continue
                    names = []
                if not names:
                    # Nothing open - or the first thread has ended while another works on: its own list is then
                    # empty, and closed to anyone but root. What the process has open is listed under that thread.
                    for thread in os.listdir(f'{base}/task'):
                        if thread != str(pid):
                            try:
                                names = os.listdir(f'{base}/task/{thread}/fd')
                            except OSError:
                                continue
                            if names:
                                base = f'{base}/task/{thread}'
                                break
            except OSError:
                continue                                       # it has ended
            for name in names:
                try:
                    if not os.readlink(f'{base}/fd/{name}').startswith('/'):
                        continue
                    # "lock:  1: FLOCK  ADVISORY  WRITE 3034112 08:30:143825 0 EOF"
                    locks = [fields for fields in (line.split() for line in _proc_bytes(
                        f'{base}/fdinfo/{name}').splitlines() if line.startswith(b'lock:'))
                             if len(fields) > 2 and fields[2] not in kinds]
                except OSError:
                    continue                                   # closed meanwhile
                if locks:
                    found.append((pid, f'{base}/fd/{name}', locks))
        if only is not None:
            break
        read.update(pids)
        pids = [pid for pid in everybody() if pid not in read]
        if not pids:
            break
    return found


@contextmanager
def one_reading():
    """Inside, the descriptors of all processes are read once (`_locked_descriptors`), and every look at a lock answers
    from that reading: a look at a lock that /proc/locks does not name as stat() names the file reads them all
    (`_look`), and one question of the page asks several locks - one look at the sessions five (2026-12-08, in a pid
    namespace of its own with 300 other processes: ten readings and 0.7 s for one start). /proc/locks is read anew by
    each look, and so are the descriptors of the processes it names (`lock_holder`); where a look finds lines that only
    the descriptors can explain, and those were read before, they are read once more (`_look`)."""
    if getattr(_READING, 'found', False) is not False:         # inside another one: that reading serves
        yield
        return
    _READING.found = None
    try:
        yield
    finally:
        _READING.found = False


def _keepers(stat, only=None, names=None, number=None) -> tuple:
    """Who keeps a lock on the file of `stat`, read from the descriptors that carry a lock (`_locked_descriptors`; of
    the processes `only`, or of all that can be looked at). Returns
    - the processes with a descriptor of this file that carries a lock, the one started first first (a queue's shell
      before the runs that inherited its descriptor), and
    - a Counter {taker: locks} of the locks seen on ANOTHER file that /proc/locks names alike - one of another overlay
      layer or btrfs subvolume with that inode number - by the process /proc/locks names for each.
    `names`: the texts /proc can name the file by (`_look`). Only a descriptor whose lock line has one of them is looked
    at as a file (one stat), so a lock on a file of another file system with the same inode number is neither counted
    nor waited for. None: the inode number (`number`: the kernel's, where it is not the one of `stat`) on any device."""
    import os
    from collections import Counter
    inode = b':%d' % (stat.st_ino if number is None else number)
    shared = getattr(_READING, 'found', False)
    if shared is False or only is not None:                    # asked of a few processes: read now, it costs little
        found = _locked_descriptors(only)
    else:
        if shared is None:
            shared = _READING.found = _locked_descriptors()
        found = shared
    keepers, elsewhere = set(), set()
    for pid, link, locks in found:
        # the file is the field with two colons, the process that took the lock the field before it
        locks = [fields for fields in locks if any(field.count(b':') == 2 and (
            field.endswith(inode) if names is None else field in names) for field in fields)]
        if not locks:
            continue
        try:
            seen = os.stat(link)
        except OSError:
            continue                                           # closed meanwhile
        if (seen.st_dev, seen.st_ino) == (stat.st_dev, stat.st_ino):
            keepers.add(pid)
            continue
        for fields in locks:                                   # a lock on a namesake: one lock, whoever shares the file
            try:
                taker = int(fields[next(n for n, field in enumerate(fields) if field.count(b':') == 2) - 1])
            except (ValueError, StopIteration):
                continue
            elsewhere.add((taker, seen.st_dev, seen.st_ino, *fields[2:]))

    def started(pid):                                          # field 22 of proc(5): clock ticks since the boot
        try:
            return int(_proc_stat(pid)[19]), pid
        except (OSError, ValueError, IndexError):
            return float('inf'), pid
    return sorted(keepers, key=started), Counter(taker for taker, *_ in elsewhere)


def _look(path) -> tuple:
    """(`lock_pids`' answer, whether it rests on the inode number and the file system alone, the keepers the
    descriptors showed - None where they were not read -, the file's stat, the texts /proc can name it by, its inode
    number there). Three steps, each only where the one before cannot say; the second, which reads the descriptors of
    every process (milliseconds), is the dear one:
    1. /proc/locks, the lines with the device stat() gives and the inode number the kernel names the file by (stat()'s
       but where that device has major number 0 - an overlay, a tmpfs, btrfs -: `_kernel_inode`): the process that
       TOOK each lock. On the WSL disk ("FLOCK") and on a Windows drive ("POSIX") alike (tried 2026-11-06, record
       7.478).
    2. Where it has no such line, who keeps a lock is read from the processes' descriptors (`_keepers`): a keeper seen
       there is certain. No line does not say by itself that the lock is free: in a container or WSL the list leaves
       out a lock whose taker it cannot number there (`_lists_every_lock`), and everywhere a reading can skip the line
       of a held lock (`_lock_list`).
    3. Where no keeper is seen, the list is read once more, and the lines of the file's device count: on btrfs and on
       an overlay over two file systems /proc/locks names the file by its file system's device (`_lock_device`), not
       by the one stat() gives, and a file of another layer or subvolume with the same inode number alike, so a line
       counts unless a lock seen on such a namesake explains it. Each reading is counted on its own: one can lack a
       line, one can show a line twice. Where the two disagree, two more readings are made, and a taker counts where at
       least half of them leave it a line, a tie too; a reading that cannot be made counts for nothing."""
    import os
    from collections import Counter
    nothing = None, None, None, None
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return [], False, *nothing
    except (OSError, ValueError):                              # ValueError: no file has such a name
        return None, False, *nothing
    number = stat.st_ino
    if os.major(stat.st_dev) == 0:                             # no block device: an overlay may number it otherwise
        try:
            number = _kernel_inode(path) or number
        except (OSError, ValueError, IndexError, AttributeError):
            pass
    key = f'{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{number}'
    inode = f':{number}'

    def lines() -> list:
        # "19: FLOCK  ADVISORY  WRITE 3034112 08:30:143825 0 EOF"; a process waiting for the lock has "->" before its
        # kind. Only the lines of this inode number are split; its field is the one with two colons, the pid before it.
        split = (line.split() for line in _lock_list().splitlines() if f'{inode} ' in line)
        return [(int(f[i - 1]), f[i]) for f in split if '->' not in f and f[1] not in NOT_A_LOCK
                for i in [next(n for n, field in enumerate(f) if field.count(':') == 2)] if f[i].endswith(inode)]
    try:
        rows, listed = lines(), True
    except OSError:
        rows, listed = [], False                               # no list: only what the descriptors show can be said
    except (ValueError, IndexError, StopIteration):
        return None, False, None, stat, None, number
    try:
        device = _lock_device(path)
    except (OSError, ValueError, IndexError, StopIteration, AttributeError):
        device = None                                          # cannot be told apart: every line counts
    names = None if device is None else {key.encode(), f'{device}{inode}'.encode()}
    exact = [pid for pid, found in rows if found == key]
    if exact:
        return list(dict.fromkeys(exact)), False, None, stat, names, number
    own = lambda rows: [pid for pid, found in rows if device is None or found == f'{device}{inode}']
    rows = own(rows)
    try:
        before = getattr(_READING, 'found', False)
        keepers, elsewhere = _keepers(stat, None, names, number)
        if rows and not keepers and isinstance(before, list):
            # Lines to explain, and the descriptors were read before this list was (`one_reading`): a lock taken or
            # let go since then would be explained by what is no longer true. They are read anew.
            _READING.found = None
            keepers, elsewhere = _keepers(stat, None, names, number)
    except OSError:                                            # /proc cannot be listed: the lines count
        return (list(dict.fromkeys(rows)) or None), bool(rows), None, stat, names, number
    if keepers:
        return keepers, False, keepers, stat, names, number
    if not listed:
        return None, False, keepers, stat, names, number       # nobody seen, and no list that could say "nobody"
    # Each reading is counted on its own - a taker explains as many lines as it has locks seen on namesakes -, for a
    # reading can lack the line of a held lock and can show a line twice (`_lock_list`). The list is read once more;
    # where the two readings disagree, two more are read, and a taker counts where at least half of them leave it a
    # line. A reading that cannot be made counts for nothing: it is no reading without the line.
    left = lambda rows: Counter(rows) - elsewhere
    counted = [left(rows)]
    for more in range(3):
        if more == 1 and len(counted) == 2 and set(counted[0]) == set(counted[1]):
            break
        try:
            found = lines()
        except (OSError, ValueError, IndexError, StopIteration):
            continue
        exact = [pid for pid, seen in found if seen == key]
        if exact:
            return list(dict.fromkeys(exact)), False, keepers, stat, names, number
        counted.append(left(own(found)))
    votes = Counter(pid for left_over in counted for pid in left_over)
    rows = [pid for pid in votes if 2 * votes[pid] >= len(counted)]
    return rows, bool(rows), keepers, stat, names, number


def _lock_look(path) -> tuple:
    """(`lock_pids`' answer, whether it rests on the inode number and the file system alone): `_look`."""
    return _look(path)[:2]


def lock_pids(path) -> list | None:
    """The processes that hold the flock on `path`, found WITHOUT taking the lock (see `lock_holder`, which names one of
    them): [] when nobody is seen to hold it or the file was never made; None when that cannot be said here - the file
    cannot be looked at, or there is no /proc/locks and no process is seen to keep the lock (not Linux; a /proc
    mounted subset=pid). The numbers are those /proc/locks gives - the process that took each lock, which may have
    ended since; -1 for a lock that names none - or, where that file cannot say (`_look`), the processes seen to keep
    the lock. Any lock on the file counts, whatever its kind, a lease does not (`NOT_A_LOCK`). What cannot be told
    apart is counted as a holder.
    Read as free although it is held:
    - a lock that no process which can be looked at is seen to keep (`_locked_descriptors` says which are not seen),
      where /proc/locks has no line for it either: in a container or WSL it has none for a lock whose taker has ended
      or is outside (`_lists_every_lock`), and everywhere the first two readings can skip the line - on btrfs or
      such an overlay also three of the four (`_look`, `_lock_list`);
    - a flock that a FUSE file system keeps in its own server: the kernel shows it nowhere (tried 2026-12-08).
    Read as held although it is free, on btrfs or an overlay over two file systems: where a lock on a file with the
    same inode number is seen nowhere but in /proc/locks (`_look`); where the descriptors show two identical locks on
    such a file - two shared flocks of one process, OFD locks of two -, which they cannot tell from one lock seen
    through two descriptors; and where readings show the line of a lock on such a file more than once - the first two
    both, or one of them and one of the two more then read -, which while other processes take and let go locks fast
    is no rarity (the third review of record 7.490: 85 looks in 13,021 with 400 locks taken and let go 20,000 times a
    second).
    A look at a lock that /proc/locks does not name as stat() names the file - a free one, and any on btrfs or such an
    overlay - reads the descriptors of every process (`_locked_descriptors`: milliseconds); `one_reading` lets the
    looks inside it share that reading, which a look reads anew where it finds lines that only the descriptors can
    explain and the reading is older than the list (`_look`)."""
    return _look(path)[0]


def lock_held(path) -> bool:
    """Whether a process holds the flock on `path` - a Virtuoso session's lock or a cell's -, found WITHOUT taking the
    lock (`lock_pids`): Corner check's busy test (`corner_check.bridge_busy`) and Save folders
    (`bridge_connect.save_directories`) ask it (record 7.491). Until then both asked `RunLock.held`, which takes a
    shared lock for a moment, and every process that takes these locks does so with LOCK_EX | LOCK_NB and waits for
    nothing: a real run or corner check at its connect (the optimizer's adapter, under the source digest, and the
    cell's lock, `cdf_write.cell_lock`) and Save task's write ("A real run or a check is using Virtuoso right now",
    `bridge_setup`) failed when they came in that moment. Only the taker of a run's own lock waits such a probe out
    (`RunLock.acquire`). Any lock counts, a shared one too, as in `lock_pids`.
    Where the look cannot say - `lock_pids` gives None (not Linux, a /proc without its list of locks where no process
    is seen to keep the lock, a file that cannot be looked at) or fails - the lock is asked as before (`RunLock.held`),
    so that a held lock never reads as free there; only there is a lock still taken to look. What the look reads as
    free although it is held: `lock_pids`."""
    try:
        pids = lock_pids(path)
    except Exception:                                          # a look that fails: the lock is asked, as before
        pids = None
    return RunLock.held(path) if pids is None else bool(pids)


def lock_holder(path) -> str | None:
    """Who holds the flock on `path` (the run adapter's session lock), found WITHOUT taking the lock: a probe that took
    it, even shared, would make a real run that connects at that moment fail. "a run started from a command line
    (process 123, started 18:49: python -m gator_workbench.cli run ...)", or None: nobody is seen to (`lock_pids`), or
    it cannot be said here.
    The process named is one seen to keep the lock (`_keepers`) or, where none is seen, the living taker whose
    descriptors cannot be read - with the words that it may have passed the lock on; for a lane of a run
    (multiprocessing), the run that started it, and a lane whose run has ended itself, with the words `ORPHAN`. It
    need not be the one /proc/locks names: that file gives the process that TOOK a flock, and a shell queue's
    `exec 9>>"$QUEUE_LOCK"; flock -n 9` takes it in flock(1), which ends at once and leaves the lock to the shell
    (tried 2026-12-01: "a queue works in this session" was not said, and the page's work went into the queue's
    session). A lock that nobody who can be looked at keeps is held all the same, and the answer says so."""
    import os
    from datetime import datetime
    from pathlib import Path
    process_file = lambda pid, part: Path(f'/proc/{pid}/{part}')
    command_of = lambda pid, part='cmdline': [a for a in process_file(pid, part).read_bytes().decode(
        errors='replace').split('\0') if a]

    def argv_of(pid) -> list:
        """Its command line - from one of its threads where its first thread has ended, which leaves its own empty (the
        fifth review of record 7.490: a living run was then taken for one that is no longer there)."""
        argv = command_of(pid)
        if not argv:
            for thread in os.listdir(f'/proc/{pid}/task'):
                try:
                    argv = command_of(pid, f'task/{thread}/cmdline')
                except OSError:
                    continue
                if argv:
                    break
        return argv
    # A lane: what multiprocessing starts its processes with, "-c 'from multiprocessing.spawn import spawn_main; ...'
    # --multiprocessing-fork" - not a command line that holds the word elsewhere, in a folder's name or a task's
    # (record 7.490: a run in a folder of that name was taken for a lane, and the process that started it named).
    lane = lambda argv: '--multiprocessing-fork' in argv or any(a.startswith('from multiprocessing.') for a in argv)
    pids, same_number, keepers, stat, names, number = _look(path)
    if not pids:
        return None
    doubt = SAME_NUMBER if same_number else ''
    listed = [pid for pid in dict.fromkeys(pids) if pid > 0]
    if keepers is None:                                        # /proc/locks answered alone: who keeps the lock?
        try:
            keepers = _keepers(stat, listed, names, number)[0] or _keepers(stat, None, names, number)[0]
        except OSError:
            keepers = []

    def unreadable(pid) -> bool:                               # it lives, and its descriptors are not ours to read
        try:
            os.listdir(f'/proc/{pid}/fd')
        except PermissionError:
            # One that has ended, not yet collected, is refused alike: each of its threads says "Z". One whose first
            # thread has ended while another works on says so of the first alone (the third review of record 7.490)
            try:
                threads = os.listdir(f'/proc/{pid}/task')
                return any(_proc_stat(pid, f'task/{thread}/stat')[0] != 'Z' for thread in threads)
            except (OSError, ValueError, IndexError):
                return True
        except OSError:
            pass
        return False
    # Nobody seen to keep it: the taker is named when it lives and cannot be read; one that can be read and keeps
    # nothing has passed the lock on, or its number belongs to another process by now.
    pid = keepers[0] if keepers else next((p for p in listed if unreadable(p)), None)
    taker = None if keepers else pid                           # named without being seen to keep the lock
    unseen = ('a process that cannot be looked at (' + (
        f'process {listed[0]} took the lock; what keeps it now cannot be read from here: another user\'s process'
        + ('' if _lists_every_lock() else ' or one outside this container') + ', as a rule' if listed else
        'the lock names no process: it is one of an open file description, or one taken from another machine')
              + f'){SAME_NUMBER if same_number else ""}')
    if pid is None:
        return unseen
    orphan = False
    try:
        argv = argv_of(pid)
        for _ in range(3):                                         # a lane of a run: name the process that started it
            if not lane(argv):
                break
            parent = int(_proc_stat(pid)[1])
            try:
                above = argv_of(parent) if parent > 0 else []
            except OSError:
                above = []
            # ... while that is a program of the same kind: a lane whose run was killed belongs to whoever took it
            # over - process 1, a session manager - which has nothing to do with the lock. Process 1 of a pid
            # namespace, also one seen from outside it (`_first_of_its_namespace`), is the lane's run where it keeps
            # a pipe of the lane's (`_pipes`): a container whose command is the run (the third review of record
            # 7.490). A shell that runs the run - a container's command "sh -c '... run ...; ...'" -, and a Python
            # process 1 that names a run, take over the lanes of a run that was killed (the fourth and fifth reviews).
            # Where what either has open cannot be read, process 1 is the run where it is a Python program whose
            # command line names one (python* first, or second after an emulator or a loader).
            python = any(Path(a).name.startswith('python') for a in above[:2])
            names_a_run = any(marker in ' '.join(above) for marker, _ in _HOLDERS)
            if _first_of_its_namespace(parent):
                mine, its = _pipes(pid), _pipes(parent)
                takes = python and names_a_run if mine is None or its is None else bool(mine & its)
            else:
                takes = names_a_run or python or lane(above)
            if not (above and takes):
                orphan = True
                break
            pid, argv = parent, above
        fields = _proc_stat(pid)
    except (OSError, ValueError, IndexError):
        return unseen
    try:
        boot = next(int(line.split()[1]) for line in Path('/proc/stat').read_text().splitlines() if line.startswith(
            'btime '))
        started = datetime.fromtimestamp(boot + int(fields[19]) / os.sysconf('SC_CLK_TCK')).strftime('%H:%M')
    except (OSError, ValueError, IndexError, StopIteration, OverflowError):
        started = '?'                                              # a /proc without the time of the boot
    if taker is not None:
        doubt = (TAKER_ONLY if pid == taker else LANE_TOOK.format(taker)) + doubt
    command = ' '.join([Path(argv[0]).name, *argv[1:]]) if argv else '?'
    kind = ORPHAN if orphan else next(
        (label for marker, label in _HOLDERS if marker in command), 'a process')
    return redact(f'{kind} (process {pid}, started {started}: {command}', 300) + f'){doubt}'


@one_reading()
def _busy_step(reason=None, locks=None) -> dict:
    """Another real run or check holds the lock of the task's Virtuoso session, or of its cell: one process at a time
    drives a Virtuoso session, and one works on a cell whatever the session (record 7.311). The two locks are asked
    more than once for the words: one reading of the processes' descriptors serves them all (`one_reading`)."""
    session, cell = locks or (bridge_session_lock(), None)
    if cell is not None and not lock_holder(session) and (lock_holder(cell) or 'is in use by another run' in (
        reason or '')):
        holder = lock_holder(cell) or f'another process ({reason})'
        return _step('busy', False, fix=FIX_BUSY,
            detail=
                f"The cell is in use through another Virtuoso session: its lock ({cell}) is held by {holder}. "
                f'Only one real run or check works on a cell at a time; nothing was read from it.')
    holder = lock_holder(session) or f'another process ({reason or "it did not say which"})'
    return _step('busy', False, fix=FIX_BUSY,
        detail=f'The run adapter\'s session lock ({session}) is held by {holder}. Only one real '
                 'run or check works in a Virtuoso session at a time; nothing was read from it.')


def task_locks(profile_id, entry) -> tuple:
    """(session lock, cell lock) a real run or check of this task takes: the lock of the Virtuoso session its connection
    reaches and the lock of its cell (record 7.311). The first session's lock when the connection cannot be read."""
    try:
        settings = named_or_active(profile_id)[2] or {}
    except Exception:
        settings = {}
    session = bridge_session_lock(settings.get('env_file'),
        settings.get('profile')) if settings.get('env_file') else bridge_session_lock()
    cell = bridge_cell_lock(entry['library'],
        entry['core_cell']) if entry and entry.get('library') and entry.get('core_cell') else None
    return session, cell


def _connect_fix(detail) -> str:
    text = (detail or '').lower()
    if 'ade/maestro window' in text:
        return (
            'Close those ADE/Maestro windows in Virtuoso (the run exports through OCEAN, which they block), then '
            'check again.'
        )
    if 'tunnel' in text:
        return 'Bring the link up in the Connection window, then check again.'
    if 'creation receipt' in text or 'receipt' in text:
        return 'The task\'s files and its creation record disagree: save it as a new task (Save as).'
    return FIX_COPY


def copy_steps(monitor, profile_id, name, entry, saved, *, acknowledge_unknown=False, commands=None) -> list:
    """Parts 2 and 3: the saved task against its working copy in Virtuoso. Read-only; each step says what it found."""
    from . import profile_preflight, profiles, working_copy  # lazy: profiles imports the optimizer (torch)
    commands = commands or {}
    locks = task_locks(profile_id, entry)
    # record 7.207: the adapter could not take a lock
    with one_reading():                                            # the busy step asks the same locks for its words
        if any(lock is not None and lock_holder(lock) for lock in locks):
            return [_busy_step(locks=locks)]
    try:
        result = profile_preflight.preflight(monitor, name, profile_id, acknowledge_unknown=acknowledge_unknown,
                                             command=commands.get('preflight'))
    except PermissionError as exc:
        return [_gate_step(exc)]
    except Exception as exc:                                       # timeout, no answer: the check itself could not run
        return [_step('connect', False, detail=redact(f'{type(exc).__name__}: {exc}', 600),
            fix='Try again; if it persists, '
                      'use "Test" in the Connection window.')]
    steps = []
    for item in result['steps']:
        step = item['step'] if item['step'] in TITLES else 'connect'
        if step == 'connect' and not item['ok'] and (item.get('detail') or '').startswith(('BlockingIOError',
            'CellBusy')):
            steps.append(_busy_step(item.get('detail'), locks))    # taken between the look above and the connect
        elif item['ok']:
            steps.append(_step(step, True, detail=item.get('detail'),
                **({'skipped': True} if item.get('skipped') else {})))
        else:
            fix = (_connect_fix(item.get('detail')) if step == 'connect' else FIX_COPY if step == 'export'
                   else
                       'Save it as a new task (Save as).' if step ==
                       'profile' else
                       'See the reason; then check again.')
            steps.append(_step(step, False, detail=item.get('detail'), fix=fix))
    # ---- Compare Maestro setup only after the working-copy preflight succeeds.
    if entry.get('recipe') == profiles.MAESTRO and all(s['ok'] for s in steps):
        expected = saved.get('maestro') or {}
        try:
            found = working_copy.read_setup_on(monitor, profile_id, entry['copy_target'],
                                               acknowledge_unknown=acknowledge_unknown,
                                               command=commands.get('setup'))
        except PermissionError as exc:
            steps.append(_gate_step(exc))
            return steps
        except Exception as exc:
            steps.append(_step('maestro', False, detail=redact(f'{type(exc).__name__}: {exc}', 600), fix='Try again.'))
            return steps
        told = ['the working copy has no Maestro test GATOR any more'] if not found.get('test') else differences(
            expected, found)
        steps.append(_step('maestro', True,
            detail='Read back from the working copy: it matches the task file.') if not told else
                     _step('maestro', False,
                         detail='; '.join(told[:_MAX_MAESTRO_DETAILS]) + (
                         f'; and {len(told) - _MAX_MAESTRO_DETAILS} more' if len(told) > _MAX_MAESTRO_DETAILS else ''),
                         fix=
                             'Undo the change in Maestro, or press Save as: it makes a new task and writes '
                             "these rows' setup into its own copy. If the change in Maestro is what you want, "
                             'make it in Probes and Specs (or the Task file) first.'))
    return steps


def check(monitor, profile_id, config, *, rows=True, acknowledge_unknown=False, commands=None) -> dict:
    """The whole check of the saved task `config` runs. `rows=False`: the rows were compared already (static
    validation, before a start). Raises KeyError when the configuration runs no saved task."""
    found = saved_task(config)
    if found is None:
        raise KeyError('Only a saved task is checked: choose one in the Tasks window')
    name, entry, saved = found
    steps = [editors_step(config, name, saved)] if rows else []
    if not profile_id:
        steps.append(_step('connection', False, detail='Nothing was read from Virtuoso.',
            fix='Choose a connection in the Connection window.'))
    else:
        steps += copy_steps(monitor, profile_id, name, entry, saved, acknowledge_unknown=acknowledge_unknown,
            commands=commands)
    return dict(consistency_check=True, task=f'real:{name}', revision=saved.get('revision'),
                ok=all(s['ok'] for s in steps),
                steps=steps, simulated=False, checked_utc=utcnow().isoformat())


def summary(result) -> str:
    """One sentence for a refused start: what differs first, and what to do."""
    failed = [s for s in result['steps'] if not s['ok']]
    if not failed:
        return f'{result["task"]} is consistent.'
    first = failed[0]
    return ' '.join(filter(None, [f'Not started: {first["title"][0].lower()}{first["title"][1:]}.', first['detail'],
        first['fix']]))
