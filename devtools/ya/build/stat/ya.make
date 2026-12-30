PY3_LIBRARY()

PY_SRCS(
    CYTHONIZE_PY
    __init__.py
    cache_statistics.py
    graph.py
    graph_metrics.py
    larry_origins.py
    statistics.py
    changelist_stats.py
)

PEERDIR(
    contrib/python/humanfriendly
    devtools/ya/exts
    devtools/ya/yalibrary/status_view
    devtools/ya/yalibrary/runner/diagnostics
    devtools/ya/yalibrary/fetcher/http_client
    devtools/ya/yalibrary/monitoring
    devtools/ya/core/profiler
    devtools/ya/core/report
    devtools/ya/core/stage_tracer
    devtools/ya/test/const
    devtools/ya/build/node_checks
    devtools/ya/build/graph_description
)

END()

RECURSE(
    tests
)
