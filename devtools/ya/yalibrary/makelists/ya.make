PY23_LIBRARY()

PY_SRCS(
    NAMESPACE yalibrary.makelists
    __init__.py
    com_handler.py
    conf_signatures.py
    macro_signatures.py
    macro_definitions.py
    mk_builder.py
    mk_common.py
    mk_parser.py
)

DECLARE_IN_DIRS(
    MAKELISTS_CONF
    *.conf
    SRCDIR ${ARCADIA_ROOT}/build
    RECURSIVE
    DIRS
        conf
)

DECLARE_IN_DIRS(
    MAKELISTS_PLUGINS
    *.py
    SRCDIR ${ARCADIA_ROOT}/build/plugins
    DIRS
        .
)

RUN_PYTHON3(
    conf_signatures.py
        ${ARCADIA_ROOT}/build/ymake.core.conf \${MAKELISTS_CONF_FILES} \${MAKELISTS_PLUGINS_FILES}
    IN
        ${ARCADIA_ROOT}/build/ymake.core.conf
        ${MAKELISTS_CONF_FILES}
        ${MAKELISTS_PLUGINS_FILES}
    STDOUT macro_signatures.py
)

NO_LINT()

IF (PYTHON2)
    PEERDIR(
        contrib/deprecated/python/typing
    )
ENDIF()

PEERDIR_FROM_POLICY(
    ALLOW
    library/python/django
)

END()

RECURSE(
    tests
)
