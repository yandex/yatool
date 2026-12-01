"""Coordinate access to a caller-selected resource using one local file."""

import contextlib
import errno
import itertools
import logging
import os
import stat
import time
import uuid

from devtools.ya.yalibrary.singleton_lock.resource import _platform

logger = logging.getLogger(__name__)

# A nonblocking caller retries a few races with creation or retirement without
# waiting for another holder to release its lock.
_IMMEDIATE_ATTEMPTS = 4
_POSIX_RETRY_SECONDS = 0.05


class ResourceLock(object):
    """Provide shared reads and exclusive writes on a single coordination path.

    All participants must use the same path and this protocol on a filesystem
    with effective file locks. The caller creates the parent directory and
    protects the resource itself within the acquired scope.
    """

    def __init__(self, path):
        # type: (str) -> None
        if hasattr(os, 'fspath'):
            path = os.fspath(path)
        nul = b'\x00' if isinstance(path, bytes) else u'\x00'
        if nul in path:
            raise ValueError('Coordination path contains an embedded NUL')
        if _platform.PERSISTENT:
            self._path = os.path.abspath(path)
            return
        # Keep POSIX traversal intact: a symlinked parent can change where
        # the kernel resolves a subsequent "..". Anchor relative paths only.
        if not os.path.isabs(path):
            cwd = os.path.abspath(b'.' if isinstance(path, bytes) else u'.')
            path = os.path.join(cwd, path)
        self._path = path

    @contextlib.contextmanager
    def hold(self, write=False, blocking=True):
        # type: (bool, bool) -> object
        """Yield whether the scope acquired protection.

        Each scope owns an independent descriptor. A nonblocking caller should
        skip the resource if protection cannot be acquired immediately.
        """
        with self.hold_lease(write=write, blocking=blocking) as stream:
            yield stream is not None

    def remove_if_idle(self):
        # type: () -> bool
        """Remove an unused POSIX coordination file without creating it.

        Windows coordination files persist, so reclamation returns False there.
        The caller owns resource cleanup separately.
        """
        if _platform.PERSISTENT:
            return False
        with self.hold_lease(write=True, blocking=False, create=False) as stream:
            if stream is None:
                return False
            os.unlink(self._path)
            return True

    @classmethod
    def supported(cls, directory):
        # type: (str | bytes) -> bool
        """Check creation and exclusion in the directory used for coordination."""
        if hasattr(os, 'fspath'):
            directory = os.fspath(directory)
        probe_name = u'.ya-lock-probe-{}.lock'.format(uuid.uuid4().hex)
        if isinstance(directory, bytes):
            probe_name = probe_name.encode('ascii')
        created = []  # type: list[str | bytes]
        try:
            lock = cls(os.path.join(directory, probe_name))
            try:
                # Register the probe once native creation succeeds. The
                # descriptor can still fail to wrap at this point.
                with _platform.open_file(lock._path, True, on_created=created.append):
                    pass
                with lock.hold(blocking=False) as reader:
                    if not reader:
                        return False
                    with lock.hold(blocking=False) as another_reader:
                        if not another_reader:
                            return False
                    with lock.hold(write=True, blocking=False) as writer:
                        if writer:
                            return False
                with lock.hold(write=True, blocking=False) as writer:
                    if not writer:
                        return False
                    with lock.hold(blocking=False) as reader:
                        return not reader
            finally:
                if created:
                    try:
                        os.unlink(created[0])
                    except OSError as error:
                        if error.errno != errno.ENOENT:
                            raise
        except (EnvironmentError, ImportError) as error:
            logger.info('File locking unavailable in %s: %s', directory, error)
            return False

    @contextlib.contextmanager
    def hold_lease(self, write=False, blocking=True, create=True):
        # type: (bool, bool, bool) -> object
        """Yield the held stream, or None if unavailable.

        The descriptor is non-inheritable. POSIX callers can explicitly pass it
        through exec at the point where they transfer resource ownership.
        """
        attempts = itertools.count() if blocking else range(_IMMEDIATE_ATTEMPTS)
        for _ in attempts:
            try:
                stream = _platform.open_file(self._path, False)
            except EnvironmentError as error:
                if error.errno != errno.ENOENT:
                    raise
                if not create:
                    break
                try:
                    stream = _platform.open_file(self._path, True)
                except EnvironmentError as create_error:
                    if create_error.errno != errno.EEXIST:
                        raise
                    continue
            with stream:
                opened = os.fstat(stream.fileno())
                if not stat.S_ISREG(opened.st_mode):
                    raise OSError(errno.EINVAL, 'Coordination path must be a regular file', self._path)
                owner_pid = os.getpid()
                acquired = False
                try:
                    if blocking and not _platform.PERSISTENT:
                        if not self._wait_for_lock(stream, opened, write):
                            continue
                    elif not _platform.try_lock(stream, write=write, blocking=blocking):
                        break
                    acquired = True
                    current = _platform.PERSISTENT or self._is_current(opened)
                    if current:
                        yield stream
                except BaseException:
                    # POSIX can release this scope's own descriptor even if acquisition was interrupted.
                    if os.getpid() == owner_pid and (acquired or not _platform.PERSISTENT):
                        self._unlock_after_error(stream)
                    raise
                else:
                    # An inherited Python context may exit in the child too.
                    # Only the acquiring process releases shared ownership.
                    if os.getpid() == owner_pid:
                        _platform.unlock(stream)
                if current:
                    return
            # A waiting descriptor can refer to an inode retired by a collector.
            # Retry on the current identity.
        yield None

    def _wait_for_lock(self, stream, opened, write):
        # type: (object, os.stat_result, bool) -> bool
        while not _platform.try_lock(stream, write=write, blocking=False):
            # A busy descriptor can outlive the name it originally opened.
            if not self._is_current(opened):
                return False
            time.sleep(_POSIX_RETRY_SECONDS)
        return True

    def _unlock_after_error(self, stream):
        # type: (object) -> None
        """Report a release failure without replacing the original exception."""
        try:
            _platform.unlock(stream)
        except EnvironmentError:
            logger.warning('Failed to release %s while handling an error', self._path, exc_info=True)

    def _is_current(self, opened):
        # type: (os.stat_result) -> bool
        try:
            current = os.stat(self._path)
        except OSError as error:
            if error.errno == errno.ENOENT:
                return False
            raise
        return (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)
