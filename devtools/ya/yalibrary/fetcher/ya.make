PY3_LIBRARY()

PEERDIR(
    contrib/python/contextlib2
    contrib/python/toolz
    contrib/python/requests
    devtools/ya/app_config
    devtools/ya/exts
    devtools/ya/core/config
    devtools/ya/core/report
    devtools/ya/yalibrary/fetcher/uri_parser
    devtools/ya/yalibrary/fetcher/progress_info
    devtools/ya/yalibrary/fetcher/ufetcher
    devtools/ya/yalibrary/guards
    devtools/ya/yalibrary/platform_matcher
    devtools/ya/yalibrary/toolscache
    devtools/ya/yalibrary/user_agent
    devtools/ya/yalibrary/process_identity
    devtools/ya/yalibrary/singleton_lock/resource
    devtools/libs/universal_fetcher/py
    devtools/libs/yaplatform/python
)

IF (NOT YA_OPENSOURCE)
    PEERDIR(
        devtools/ya/yalibrary/yandex/sandbox
        devtools/ya/yalibrary/snowden
    )
ENDIF()

PY_SRCS(
    NAMESPACE yalibrary.fetcher
    __init__.py
    cache_helper.py
    common.py
    resource_fetcher.py
    registry_install.py
    tool_registry.py
    tool_chain_fetcher.py
)

END()

RECURSE(
    ufetcher
    progress_info
    http_client
)

RECURSE_FOR_TESTS(
    tests
)
