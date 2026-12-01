"""Implement operating-system file locks without resource or daemon policy."""

import errno
import logging
import os
import sys
import time
from io import FileIO

logger = logging.getLogger(__name__)

PERSISTENT = os.name == 'nt'
_WINDOWS_API = None  # type: tuple[object, type] | None
_WINDOWS_RETRY_SECONDS = 0.05

if not PERSISTENT:
    import fcntl

_CLOEXEC = getattr(os, 'O_CLOEXEC', {'linux': 1 << 19, 'linux2': 1 << 19, 'darwin': 0x1000000}.get(sys.platform))


def open_file(path, create, on_created=None):
    # type: (str, bool, object) -> object
    """Open a noninheritable descriptor; report native creation before wrapping it."""
    if PERSISTENT:
        return _open_windows(path, create, on_created=on_created)
    if _CLOEXEC is None:
        raise OSError(errno.ENOTSUP, 'Atomic close-on-exec is unavailable')
    flags = os.O_RDONLY | _CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, 0o666)
    try:
        if create and on_created is not None:
            on_created(path)
        return FileIO(descriptor, 'rb')
    except BaseException:
        _close_failed_descriptor(descriptor)
        raise


def _close_failed_descriptor(descriptor):
    # type: (int) -> None
    """Close the caller-owned descriptor after FileIO initialization fails."""
    try:
        os.close(descriptor)
    except EnvironmentError:
        logger.warning('Could not close the file-lock descriptor after initialization failed', exc_info=True)


def try_lock(stream, write, blocking):
    # type: (object, bool, bool) -> bool
    """Return False for contention and propagate other operating-system errors."""
    if PERSISTENT:
        return _lock_windows(stream, write=write, blocking=blocking)
    flags = fcntl.LOCK_EX if write else fcntl.LOCK_SH
    if not blocking:
        flags |= fcntl.LOCK_NB
    while True:
        try:
            fcntl.flock(stream.fileno(), flags)
            return True
        except IOError as error:
            if error.errno == errno.EINTR:
                continue
            if not blocking and error.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise


def unlock(stream):
    # type: (object) -> None
    """Explicitly release the acquiring process's ownership before closing."""
    if not PERSISTENT:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        return
    import ctypes
    import msvcrt

    api, _ = _windows_api()
    if not api.UnlockFile(msvcrt.get_osfhandle(stream.fileno()), 0, 0, 1, 0):
        raise ctypes.WinError(ctypes.get_last_error())


def _windows_api():
    # type: () -> tuple[object, type]
    """Load the built-in Win32 API lazily, without a pywin32 dependency."""
    global _WINDOWS_API
    if _WINDOWS_API is not None:
        return _WINDOWS_API

    import ctypes
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        """Describe the synchronous byte-range operation required by LockFileEx."""

        _fields_ = [
            ('Internal', ctypes.c_size_t),
            ('InternalHigh', ctypes.c_size_t),
            ('Offset', wintypes.DWORD),
            ('OffsetHigh', wintypes.DWORD),
            ('hEvent', wintypes.HANDLE),
        ]

    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    api.GetFileAttributesW.restype = wintypes.DWORD
    api.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    api.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(Overlapped),
    ]
    api.LockFileEx.restype = wintypes.BOOL
    api.UnlockFile.argtypes = [wintypes.HANDLE] + [wintypes.DWORD] * 4
    api.UnlockFile.restype = wintypes.BOOL
    _WINDOWS_API = (api, Overlapped)
    return _WINDOWS_API


def _open_windows(path, create, on_created):
    # type: (str, bool, object) -> object
    """Allow readers and writers to open the file, with delete sharing disabled."""
    import ctypes
    import msvcrt

    api, _ = _windows_api()
    if hasattr(os, 'fsdecode'):
        path = os.fsdecode(path)
    elif not isinstance(path, type(u'')):
        path = path.decode(sys.getfilesystemencoding())
    attributes = api.GetFileAttributesW(path)
    if attributes != 0xFFFFFFFF and attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
        raise OSError(errno.ELOOP, 'Coordination file is a reparse point', path)
    access = 0x80000000  # GENERIC_READ also permits byte-range locking.
    disposition = 1 if create else 3  # CREATE_NEW / OPEN_EXISTING
    handle = api.CreateFileW(path, access, 3, None, disposition, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if create and on_created is not None:
            on_created(path)
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        api.CloseHandle(handle)
        raise
    try:
        return FileIO(descriptor, 'rb')
    except BaseException:
        _close_failed_descriptor(descriptor)
        raise


def _lock_windows(stream, write, blocking):
    # type: (object, bool, bool) -> bool
    """Lock the same coordination byte for every owner."""
    import ctypes
    import msvcrt

    api, overlapped_type = _windows_api()
    handle = msvcrt.get_osfhandle(stream.fileno())
    # Use immediate requests even for a blocking scope so that waiting does
    # not trap Python in a synchronous Win32 call when the user interrupts it.
    flags = (2 if write else 0) | 1
    while True:
        overlapped = overlapped_type()
        if api.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
            return True
        error = ctypes.get_last_error()
        if error != 33:  # ERROR_LOCK_VIOLATION
            raise ctypes.WinError(error)
        if not blocking:
            return False
        time.sleep(_WINDOWS_RETRY_SECONDS)
