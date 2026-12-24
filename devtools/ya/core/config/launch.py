import enum
import os
import stat
import sys

from library.python import func

SOURCE_ENV = 'YA_LAUNCH_SOURCE'
_MARKER_SUFFIX = '.ya-bootstrap'


class Source(enum.Enum):
    CLASSIC = 'classic'
    LAUNCHER = 'launcher'
    UNKNOWN = 'unknown'


def _is_launcher_runtime(executable: str) -> bool:
    if not os.path.isabs(executable):
        return False
    try:
        marker = os.lstat(executable + _MARKER_SUFFIX)
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(marker.st_mode) and marker.st_size == 0


@func.lazy
def source() -> Source:
    """Consume the entry point once, then fall back to the installed executable's marker."""
    value, _, target = os.environ.pop(SOURCE_ENV, '').partition(':')
    if os.path.isabs(target):
        # Older ya-bin versions may forward the marker to another executable.
        try:
            origin = Source(value)
            if target == sys.executable or os.path.samefile(target, sys.executable):
                return origin
        except (OSError, ValueError):
            pass
    return Source.LAUNCHER if _is_launcher_runtime(sys.executable) else Source.UNKNOWN
