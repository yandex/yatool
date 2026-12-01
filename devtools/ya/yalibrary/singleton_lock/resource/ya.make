PY23_LIBRARY()

PY_SRCS(
    __init__.py
    _platform.py
)

END()

RECURSE_FOR_TESTS(tests)
