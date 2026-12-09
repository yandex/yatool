"""Private, exclusively owned libarchive handles for this package's operations.

The public python-libarchive binding remains serialized. Only native calls that
can read, compress or flush data use our GIL-releasing helpers. Entry conversion
and write buffering follow python-libarchive's Entry and Archive methods.
"""

import math
import os
import stat
import time

import six
import libarchive
from libarchive import _libarchive

from library.python.archive import _archive_native as native

if os.name == 'nt':
    from msvcrt import get_osfhandle


class _Entry(libarchive.Entry):
    @classmethod
    def from_archive(cls, archive, encoding=libarchive.ENCODING):
        entry = _libarchive.archive_entry_new()
        try:
            libarchive.call_and_check(native.archive_read_next_header2_exclusive, archive._a, archive._a, entry)
            mode = _libarchive.archive_entry_filetype(entry) | _libarchive.archive_entry_perm(entry)
            mtime = _libarchive.archive_entry_mtime(entry) + _libarchive.archive_entry_mtime_nsec(entry) / 1000000000.0
            result = libarchive.Entry(
                pathname=_libarchive.archive_entry_pathname(entry).decode(encoding),
                size=_libarchive.archive_entry_size(entry),
                mtime=mtime or time.time(),
                mode=mode,
                hpos=archive.header_position,
            )
            hardlink = _libarchive.archive_entry_hardlink(entry)
            if hardlink:
                result.hardlink = hardlink
            elif result.issym():
                result.linkname = _libarchive.archive_entry_symlink(entry)
            return result
        finally:
            _libarchive.archive_entry_free(entry)

    def to_archive(self, archive):
        entry = _libarchive.archive_entry_new()
        try:
            _libarchive.archive_entry_set_pathname(entry, libarchive.encode(self.pathname, self.encoding))
            # Keep the same metadata and hardlink/symlink precedence as Entry.
            _libarchive.archive_entry_set_filetype(entry, stat.S_IFMT(self.mode))
            _libarchive.archive_entry_set_perm(entry, stat.S_IMODE(self.mode))
            nsec, sec = math.modf(self.mtime)
            _libarchive.archive_entry_set_mtime(entry, int(sec), int(nsec * 1000000000))
            if self.ishardlink():
                _libarchive.archive_entry_set_size(entry, 0)
                _libarchive.archive_entry_set_hardlink(entry, libarchive.encode(self.hardlink, self.encoding))
            elif self.issym():
                _libarchive.archive_entry_set_size(entry, 0)
                _libarchive.archive_entry_set_symlink(entry, libarchive.encode(self.linkname, self.encoding))
            else:
                _libarchive.archive_entry_set_size(entry, self.size)
            libarchive.call_and_check(native.archive_write_header_exclusive, archive._a, archive._a, entry)
        finally:
            _libarchive.archive_entry_free(entry)


class Archive(libarchive.Archive):
    def __init__(self, *args, **kwargs):
        kwargs['entry_class'] = _Entry
        self._native_fd = None
        super(Archive, self).__init__(*args, **kwargs)

    def init(self):
        reading = self.mode.startswith('r')
        self._a = _libarchive.archive_read_new() if reading else _libarchive.archive_write_new()
        self.format_func(self._a)
        self.filter_func(self._a)
        options = (
            (
                (_libarchive.archive_read_set_format_option, self.format_opts),
                (_libarchive.archive_read_set_filter_option, self.filter_opts),
            )
            if reading
            else (
                (_libarchive.archive_write_set_format_option, self.format_opts),
                (_libarchive.archive_write_set_filter_option, self.filter_opts),
            )
        )
        for func, opts in options:
            for name, value in (opts or {}).items():
                libarchive.call_and_check(
                    func,
                    self._a,
                    self._a,
                    None,
                    libarchive.encode(name, self.encoding),
                    libarchive.encode(value, self.encoding),
                )
        # A caller-supplied stream may be closed from another thread. Native
        # callbacks use a descriptor whose lifetime belongs to this Archive.
        descriptor = get_osfhandle(self.fd) if os.name == 'nt' else self.fd
        self._native_fd = native.duplicate_archive_fd(descriptor)
        if reading:
            libarchive.call_and_check(
                native.archive_read_open_fd_exclusive, self._a, self._a, self._native_fd, self.blocksize
            )
        else:
            libarchive.call_and_check(native.archive_write_open_fd_exclusive, self._a, self._a, self._native_fd)
            libarchive.call_and_check(_libarchive.archive_write_set_bytes_in_last_block, self._a, self._a, 1)

    def denit(self):
        handle = getattr(self, '_a', None)
        if handle is None:
            return
        self._a = None
        try:
            if self.mode.startswith('r'):
                try:
                    native.archive_read_close_exclusive(handle)
                finally:
                    native.archive_read_free_exclusive(handle)
            else:
                try:
                    native.archive_write_close_exclusive(handle)
                finally:
                    native.archive_write_free_exclusive(handle)
        finally:
            if self._native_fd is not None:
                fd, self._native_fd = self._native_fd, None
                os.close(fd)

    def write(self, member, data=None):
        if isinstance(member, six.string_types):
            member = self.entry_class(
                pathname=member,
                encoding=self.encoding,
                mtime=time.time() if self.fixed_mtime is None else self.fixed_mtime,
                mode=stat.S_IFREG | 0o755,
            )
        if data:
            member.size = len(data)
        member.to_archive(self)
        if data:
            _write_data(self._a, data)
        native.archive_write_finish_entry_exclusive(self._a)

    def write_from_file_object(self, member, fileobj):
        if isinstance(member, six.string_types):
            member = self.entry_class(pathname=member, encoding=self.encoding, mtime=self.fixed_mtime)
        start = fileobj.tell()
        fileobj.seek(0, os.SEEK_END)
        size = fileobj.tell() - start
        fileobj.seek(start, os.SEEK_SET)
        if size:
            member.size = size
        member.to_archive(self)
        while size:
            data = fileobj.read(libarchive.BLOCK_SIZE)
            if not data:
                break
            size -= len(data)
            if size < 0:
                libarchive.logger.warning(
                    "File (%s) size has changed. Can't write more data than was declared in the tar header (%s). "
                    "(probably file was changed during archiving)",
                    member.pathname,
                    member.size,
                )
                _write_data(self._a, data[:size])
                break
            _write_data(self._a, data)
        native.archive_write_finish_entry_exclusive(self._a)


def _write_data(handle, data):
    # Handle positive short writes too; an immutable bytes argument remains
    # alive for each native call and cannot be modified by another Python thread.
    offset = 0
    while offset < len(data):
        offset += native.archive_write_data_from_str_exclusive(handle, data[offset:])


def is_archive(path):
    with open(path, 'rb') as source:
        handle = _libarchive.archive_read_new()
        try:
            _libarchive.archive_read_support_format_all(handle)
            _libarchive.archive_read_support_filter_all(handle)
            try:
                libarchive.call_and_check(
                    native.archive_read_open_fd_exclusive, handle, handle, source.fileno(), libarchive.BLOCK_SIZE
                )
                return True
            except Exception:
                return False
        finally:
            try:
                native.archive_read_close_exclusive(handle)
            finally:
                native.archive_read_free_exclusive(handle)


def get_archive_filter_names(path):
    with open(path, 'rb') as source:
        handle = _libarchive.archive_read_new()
        try:
            _libarchive.archive_read_support_format_all(handle)
            _libarchive.archive_read_support_filter_all(handle)
            if (
                native.archive_read_open_fd_exclusive(handle, source.fileno(), libarchive.BLOCK_SIZE)
                == _libarchive.ARCHIVE_OK
            ):
                try:
                    return [
                        _libarchive.archive_filter_name(handle, i).decode(libarchive.ENCODING)
                        for i in range(_libarchive.archive_filter_count(handle))
                    ]
                finally:
                    native.archive_read_close_exclusive(handle)
        finally:
            native.archive_read_free_exclusive(handle)
    return []
