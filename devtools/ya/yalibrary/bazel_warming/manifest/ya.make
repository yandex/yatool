PY3_LIBRARY()

PY_NAMESPACE(yalibrary.bazel_warming.manifest)

PY_SRCS(
    __init__.py
    fileio.py
    larry_journal.py
    model.py
    stream.py
    writer.py
)

PEERDIR(devtools/ya/yalibrary/store/bazel_store/protocol)

END()

RECURSE_FOR_TESTS(
    tests
)
