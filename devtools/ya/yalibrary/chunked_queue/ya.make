PY3_LIBRARY()

PY_SRCS(
    NAMESPACE yalibrary.chunked_queue
    __init__.py
    queue.py
)

PEERDIR(
    devtools/ya/exts
    contrib/python/pytz
)

END()

RECURSE_FOR_TESTS(
    tests
)
