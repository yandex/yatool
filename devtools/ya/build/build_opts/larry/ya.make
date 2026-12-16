PY3_LIBRARY()

PY_SRCS(
    __init__.py
    channel.py
)

PEERDIR(
    devtools/ya/app_config
    devtools/ya/core/yarg
)

END()
