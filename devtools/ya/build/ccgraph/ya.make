PY3_LIBRARY()

SRCS(
    ccgraph.cpp
    graph_view.cpp
)

PY_SRCS(
    __init__.py
    cpp_string_wrapper.pyx
    ccgraph.pyx
    compile_commands.pyx
)

PEERDIR(
    devtools/ya/cpp/graph
    devtools/ya/cpp/lib/edl/json
    devtools/ya/cpp/lib/edl/python
    devtools/ya/yalibrary/sjson
    library/cpp/blockcodecs
    library/cpp/json
    library/cpp/threading/future
    library/cpp/ucompress
)

END()
