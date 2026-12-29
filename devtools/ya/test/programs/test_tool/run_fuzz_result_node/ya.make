PY3_LIBRARY()

PY_SRCS(
    run_fuzz_result_node.py
)

PEERDIR(
    devtools/ya/exts
    devtools/ya/test/util
    devtools/ya/yalibrary/vcs
    devtools/ya/yalibrary/vcs/arc
)

END()
