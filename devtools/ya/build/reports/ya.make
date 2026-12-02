PY3_LIBRARY()

PY_SRCS(
    autocheck_report.py
    build_reports.py
    configure_error.py
    results_listener.py
    results_report.py
    utils.py
)

PEERDIR(
    devtools/ya/test/suite_storage
    devtools/ya/build/owners
    devtools/ya/build/reports/reverse_index
    devtools/ya/build/stat
    devtools/ya/core/error
    devtools/ya/exts
    devtools/ya/test/const
    devtools/ya/test/reports
    devtools/ya/test/result
    devtools/ya/test/test_node
    devtools/ya/test/test_types
    devtools/ya/test/util
    devtools/ya/yalibrary/display
    devtools/ya/yalibrary/formatter
    devtools/ya/yalibrary/graph_node_index
    devtools/ya/yalibrary/platform_matcher
    devtools/ya/yalibrary/sjson
    devtools/ya/yalibrary/term
    library/python/testing/yatest_lib
)

IF (NOT YA_OPENSOURCE)
    PEERDIR(
        devtools/ya/yalibrary/yandex/distbuild
    )
ENDIF()

END()

RECURSE_FOR_TESTS(
    tests
)
