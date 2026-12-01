"""Best-effort process identity for local diagnostics."""

import enum
import math
import os
import sys
import typing

import psutil


class ProcessState(enum.Enum):
    """State of the recorded process incarnation at observation time."""

    ALIVE = 'alive'
    DEAD = 'dead'
    UNKNOWN = 'unknown'


class ProcessIdentity(typing.TypedDict):
    pid: int
    namespace: str | None
    started_at: float | None


def _valid_pid(pid: object) -> bool:
    return type(pid) is int and pid > 0


def _start_time(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if result > 0 and math.isfinite(result) else None


def get_process_start_time(pid: int | None = None) -> float | None:
    """Return the process creation time, or ``None`` when it cannot be read."""
    pid = os.getpid() if pid is None else pid
    if not _valid_pid(pid):
        return None
    try:
        return _start_time(psutil.Process(pid).create_time())
    except (psutil.Error, OSError, OverflowError, RuntimeError, ValueError):
        return None


def _time_namespace(proc_self: str) -> str | None:
    try:
        return os.readlink(os.path.join(proc_self, 'ns', 'time'))
    except FileNotFoundError:
        kernel = tuple(map(int, os.uname().release.split('.')[:2]))
        if len(kernel) != 2 or kernel >= (5, 6):
            return None
        try:
            # A backport can expose clock offsets even when the namespace link is hidden.
            os.stat(os.path.join(proc_self, 'timens_offsets'))
        except FileNotFoundError:
            return 'time:unsupported'
        return None


def get_namespace() -> str | None:
    """Return the caller's Linux PID and time namespace marker."""
    if not sys.platform.startswith('linux'):
        return None
    try:
        procfs = getattr(psutil, 'PROCFS_PATH', '/proc')
        proc_self = os.path.join(procfs, 'self')
        if int(os.readlink(proc_self)) != os.getpid():
            return None
        pid_namespace = os.readlink(os.path.join(proc_self, 'ns', 'pid'))
        time_namespace = _time_namespace(proc_self)
        return f'{pid_namespace} {time_namespace}' if pid_namespace and time_namespace else None
    except (OSError, TypeError, ValueError):
        return None


def same_namespace(recorded: object) -> bool:
    """Return whether a recorded marker denotes this local observation scope."""
    if recorded is not None and type(recorded) is not str:
        return False
    if not sys.platform.startswith('linux'):
        return recorded is None
    current_namespace = get_namespace()
    return current_namespace is not None and recorded == current_namespace


def current() -> ProcessIdentity:
    """Describe the current process with PID, namespace and creation time."""
    pid = os.getpid()
    return {
        'pid': pid,
        'namespace': get_namespace(),
        'started_at': get_process_start_time(pid),
    }


def get_process_state(record: object) -> ProcessState:
    """Compare a saved identity with the process currently using its PID.

    The result is diagnostic. It must not authorize signalling a process or
    reclaiming a resource without the consumer's own locking mechanism.
    """
    if not isinstance(record, dict) or not {'pid', 'namespace', 'started_at'} <= record.keys():
        return ProcessState.UNKNOWN

    pid = record['pid']
    started_at = _start_time(record['started_at'])
    if not _valid_pid(pid) or started_at is None or not same_namespace(record['namespace']):
        return ProcessState.UNKNOWN

    try:
        observed_start_time = _start_time(psutil.Process(pid).create_time())
    except psutil.NoSuchProcess:
        if os.name != 'posix':
            return ProcessState.DEAD
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return ProcessState.DEAD
        except (OSError, RuntimeError, ValueError):
            pass
        return ProcessState.UNKNOWN
    except (psutil.Error, OSError, OverflowError, RuntimeError, ValueError):
        return ProcessState.UNKNOWN

    if observed_start_time is None:
        return ProcessState.UNKNOWN
    return ProcessState.ALIVE if observed_start_time == started_at else ProcessState.DEAD
