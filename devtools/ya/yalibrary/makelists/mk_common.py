import typing as tp

# change extremely carefully
SAFE_JOIN_MACROS = {
    'CFLAGS',
    'CXXFLAGS',
    'OWNER',
    'PEERDIR',
    'PY_SRCS',
    'RECURSE',
    'RECURSE_ROOT_RELATIVE',
    'SRCDIR',
    'SRCS',
}

PROJECT_MACROS = {
    'AAR_CONTRIB',
    'BENCHMARK',
    'BOOSTTEST',
    'BOOSTTEST_WITH_MAIN',
    'CI_GROUP',
    # DTCC-2761 Rust modules need project-level edits, including license updates.
    'CRATE',
    'CRATE_PROC_MACRO',
    'CUDA_DEVICE_LINK_LIBRARY',
    'DEV_DLL_PROXY',
    'DLL',
    'DLL_JAVA',
    'DOCS',
    'DYNAMIC_LIBRARY',
    'ESP_BOOTLOADER',
    'ESP_LIBRARY',
    'ESP_PROGRAM',
    'EXECTEST',
    'EXTERNAL_JAVA_LIBRARY',
    'FAT_OBJECT',
    'GO_LIBRARY',
    'GO_PROGRAM',
    'GO_TEST',
    'GO_TEST_FOR',
    'GTEST',
    'G_BENCHMARK',
    'JAR_LIBRARY',
    'JAVA_CONTRIB',
    'JAVA_CONTRIB_ANNOTATION_PROCESSOR',
    'JAVA_CONTRIB_PROGRAM',
    'JAVA_CONTRIB_PROXY',
    'JAVA_LIBRARY',
    'JAVA_PROGRAM',
    'JAVA_PROTO_LIBRARY',
    'JTEST',
    'JUNIT5',
    'LIBRARY',
    'METAQUERY',
    'PACKAGE',
    'PROGRAM',
    'PROTO_LIBRARY',
    'PY23_LIBRARY',
    'PY23_NATIVE_LIBRARY',
    'PY23_TEST',
    'PY2MODULE',
    'PY2TEST',
    'PY2_LIBRARY',
    'PY2_PROGRAM',
    'PY3TEST',
    'PY3_LIBRARY',
    'PY3_PROGRAM',
    'PYTEST_BIN',
    'PY_LIBRARY',
    'RESOURCES_LIBRARY',
    'RUST_BUILD_SCRIPT',
    'RUST_RUNTIME',
    'SANDBOX_PY23_3_TASK',
    'SANDBOX_PY23_TASK',
    'SANDBOX_PY3_TASK',
    'SANDBOX_TASK',
    'TOOL',
    'TS_LIBRARY',
    'TS_PACKAGE',
    'UDF',
    'UDF_LIB',
    'UNION',
    'UNITTEST',
    'UNITTEST_FOR',
    'UNITTEST_WITH_CUSTOM_ENTRY_POINT',
    'WAR_CONTRIB',
    'YQL_UDF',
}

# A literal argument must never be confused with the end of a call.
V_END = object()


class MkLibException(Exception):
    pass


def literal_argument(value):
    # type: (str) -> tp.Optional[str]
    # makefile_lang.rl6 strips outer quotes and backslashes in a quoted
    # string. Mixed quoting and escaped quotes need the full build lexer.
    if not value:
        return None
    if value[0] in ('"', "'"):
        quote = value[0]
        if len(value) < 2 or value[-1] != quote or quote in value[1:-1]:
            return None
        return value[1:-1].replace('\\', '')
    if '"' in value or "'" in value or '\\' in value:
        return None
    return value
