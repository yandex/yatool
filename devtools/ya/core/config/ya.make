PY23_LIBRARY()

PY_SRCS(
    __init__.py
)

PEERDIR(
    devtools/ya/app_config
    devtools/ya/core/resource
    devtools/ya/exts
    devtools/ya/yalibrary/find_root
    contrib/python/six
    library/python/resource
)

IF (PYTHON3)
    PY_SRCS(
        launch.py
    )

    PEERDIR(
        devtools/ya/core/user
    )
ENDIF()

END()

RECURSE_FOR_TESTS(
    tests
)
