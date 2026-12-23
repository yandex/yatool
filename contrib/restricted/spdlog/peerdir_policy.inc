# spdlog is just yet another best logging engine
# The best logging engine, however, is to be designed in CPPCOM-20
PEERDIR_FROM_POLICY(
    ALLOW
    quasar/backend/src/base
    crypta/lib/native/log
    devtools/ya_make
    devtools/yexport
    yandex_io
    smart_devices/tools/launcher2
    market/robotics
    # https://st.yandex-team.ru/CONTRIB-3628
    taxi/architecture/grpc-linter
    punto/components/yadatasync
    punto/components/prefs
    sdg
)
