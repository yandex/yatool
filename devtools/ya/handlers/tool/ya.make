PY3_LIBRARY()

PY_SRCS(
    __init__.py
)

PEERDIR(
    contrib/python/pylev
    contrib/python/requests
    devtools/ya/app
    devtools/ya/app/modules/caller_info
    devtools/ya/build/build_opts
    devtools/ya/core/common_opts
    devtools/ya/core/config
    devtools/ya/core/report
    devtools/ya/core/respawn
    devtools/ya/core/yarg
    devtools/ya/exts
    devtools/ya/yalibrary/fetcher
    devtools/ya/yalibrary/platform_matcher
    devtools/ya/yalibrary/tools
    devtools/ya/yalibrary/toolscache
    library/python/windows
)

END()

RECURSE(
    tests
)

RECURSE_FOR_TESTS(
    bin
    tests
)
