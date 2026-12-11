PY3_LIBRARY()

PY_SRCS(
    NAMESPACE yalibrary.rglob
    __init__.py
)

END()

RECURSE(
    tests
)
