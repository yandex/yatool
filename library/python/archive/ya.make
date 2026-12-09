PY23_LIBRARY()

STYLE_PYTHON()

PY_SRCS(
    __init__.py
    _archive.py
    SWIG_C
    _archive_native.swg
)

ADDINCL(
    contrib/libs/libarchive/libarchive
)

PEERDIR(
    contrib/libs/libarchive
    contrib/python/pathlib2
    contrib/python/python-libarchive
)

END()

RECURSE_FOR_TESTS(
    benchmark
    test
)
