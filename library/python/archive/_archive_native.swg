%module _archive_native

%{
#include <archive.h>
#include <archive_entry.h>
#include <errno.h>
#include <fcntl.h>
#ifdef _WIN32
#include <io.h>
#include <windows.h>
#else
#include <unistd.h>
#endif
%}

/* Match the opaque pointer types exported by libarchive._libarchive. */
struct archive;
struct archive_entry;

/* The caller must exclusively own the archive, entry and descriptors until
 * return. The public python-libarchive entrypoints remain under the GIL.
 */
%inline %{
/* Acquire a non-inheritable duplicate from a POSIX fd or a Win32 handle. */
static PyObject *duplicate_archive_fd(PyObject *descriptor) {
    int duplicate;
    PyObject *result;
#ifdef _WIN32
    HANDLE source = (HANDLE)PyLong_AsVoidPtr(descriptor);
    HANDLE process = GetCurrentProcess();
    HANDLE handle;
    if (PyErr_Occurred())
        return NULL;
    if (!DuplicateHandle(process, source, process, &handle, 0, FALSE, DUPLICATE_SAME_ACCESS))
        return PyErr_SetFromWindowsErr(0);
    duplicate = _open_osfhandle((intptr_t)handle, _O_BINARY | _O_NOINHERIT);
    if (duplicate < 0) {
        PyErr_SetFromErrno(PyExc_OSError);
        CloseHandle(handle);
        return NULL;
    }
#else
    int fd;
    if (!PyArg_Parse(descriptor, "i:duplicate_archive_fd", &fd))
        return NULL;
    do {
        duplicate = fcntl(fd, F_DUPFD_CLOEXEC, 0);
    } while (duplicate < 0 && errno == EINTR);
    if (duplicate < 0)
        return PyErr_SetFromErrno(PyExc_OSError);
#endif
    result = PyLong_FromLong(duplicate);
    if (result == NULL) {
#ifdef _WIN32
        _close(duplicate);
#else
        close(duplicate);
#endif
    }
    return result;
}

static int archive_read_open_fd_exclusive(struct archive *archive, int fd, size_t block_size) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_read_open_fd(archive, fd, block_size);
    Py_END_ALLOW_THREADS
    return result;
}

static int archive_read_next_header2_exclusive(struct archive *archive, struct archive_entry *entry) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_read_next_header2(archive, entry);
    Py_END_ALLOW_THREADS
    return result;
}

static int archive_read_data_into_fd_exclusive(struct archive *archive, int fd) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_read_data_into_fd(archive, fd);
    Py_END_ALLOW_THREADS
    return result;
}

static int archive_read_close_exclusive(struct archive *archive) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_read_close(archive);
    Py_END_ALLOW_THREADS
    return result;
}

static int archive_read_free_exclusive(struct archive *archive) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_read_free(archive);
    Py_END_ALLOW_THREADS
    return result;
}

static int archive_write_open_fd_exclusive(struct archive *archive, int fd) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_write_open_fd(archive, fd);
    Py_END_ALLOW_THREADS
    return result;
}

static int archive_write_header_exclusive(struct archive *archive, struct archive_entry *entry) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_write_header(archive, entry);
    Py_END_ALLOW_THREADS
    return result;
}

static int archive_write_finish_entry_exclusive(struct archive *archive) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_write_finish_entry(archive);
    Py_END_ALLOW_THREADS
    return result;
}

static int archive_write_close_exclusive(struct archive *archive) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_write_close(archive);
    Py_END_ALLOW_THREADS
    return result;
}

static int archive_write_free_exclusive(struct archive *archive) {
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = archive_write_free(archive);
    Py_END_ALLOW_THREADS
    return result;
}

static PyObject *archive_write_data_from_str_exclusive(struct archive *archive, PyObject *data) {
    char *buffer;
    Py_ssize_t size;
    la_ssize_t result;
    /* Accept immutable bytes only, keeping their Python argument alive while
     * the native compressor reads the buffer without the GIL. */
    if (PyBytes_AsStringAndSize(data, &buffer, &size) < 0)
        return NULL;
    if (size == 0)
        return PyLong_FromLong(0);
    Py_BEGIN_ALLOW_THREADS
    result = archive_write_data(archive, buffer, (size_t)size);
    Py_END_ALLOW_THREADS
    if (result == ARCHIVE_FATAL) {
        PyErr_Format(PyExc_RuntimeError,
            "Could not write requested data - most likely no space left on device (error code: %ld)", (long)result);
        return NULL;
    }
    if (result <= 0) {
        PyErr_Format(PyExc_RuntimeError, "Could not write requested data (error code: %ld)", (long)result);
        return NULL;
    }
    return PyLong_FromSsize_t((Py_ssize_t)result);
}
%}
