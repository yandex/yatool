PY3_LIBRARY()

PY_SRCS(
    NAMESPACE yalibrary.runner
    __init__.py
    build_root.py
    lru_store.py
    patterns.py
    result_store.py
    ring_store.py
    runner3.py
    runqueue.py
    statcalc.py
    task_cache.py
    timeline_store.py
    topo.py
    uid_store.py
)

PEERDIR(
    devtools/libs/acdigest/python
    devtools/libs/limits/python
    devtools/executor/python
    devtools/ya/app_config
    devtools/ya/build/graph_description
    devtools/ya/exts
    devtools/ya/yalibrary/active_state
    devtools/ya/yalibrary/formatter
    devtools/ya/yalibrary/runner/command_file/python
    devtools/ya/yalibrary/runner/diagnostics
    devtools/ya/yalibrary/runner/fs
    devtools/ya/yalibrary/runner/sandboxing
    devtools/ya/yalibrary/runner/schedule_strategy
    devtools/ya/yalibrary/runner/tasks
    devtools/ya/yalibrary/status_view
    devtools/ya/yalibrary/status_view
    devtools/ya/yalibrary/store
    devtools/ya/yalibrary/term
    devtools/ya/yalibrary/worker_threads
    library/python/reservoir_sampling
    library/python/windows
)

IF (OS_LINUX)
    PEERDIR(
        library/python/prctl
    )
ENDIF()

IF (NOT YA_OPENSOURCE)
    PEERDIR(
        devtools/ya/yalibrary/runner/tasks/distbuild
    )
ENDIF()

END()

RECURSE(
    diagnostics
    command_file
    fs
    sandboxing
    schedule_strategy
    tasks
    tests
)
