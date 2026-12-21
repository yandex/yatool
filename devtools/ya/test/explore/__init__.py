# coding: utf-8

import os
import logging
import pathlib
from collections.abc import Callable

from devtools.ya.test import dartfile
import devtools.ya.test.suite_storage.suites as suite_storage
from devtools.ya.test.test_types import (
    benchmark,
    boost_test,
    clang_tidy,
    common as types_common,
    cov_test,
    custom_lint,
    detekt,
    ext_resource,
    fuzz_test,
    go_test,
    gtest,
    iwyu,
    java_style,
    junit,
    library_ut,
    py_test,
    ts_test,
)
from devtools.ya.test.util import tools

logger = logging.getLogger(__name__)

# Match ytest's entire separator. An ENV continuation can start with '==='.
_TEST_DART_SEPARATOR = '=' * 61

SUITE_MAP: dict[str, type[types_common.AbstractTestSuite]] = {
    'custom_lint': custom_lint.CustomLintTestSuite,
    'boost.test': boost_test.BoostTestSuite,
    'check.data': ext_resource.CheckDataSbrTestSuite,
    'check.resource': ext_resource.CheckResourceTestSuite,
    'clang_tidy': clang_tidy.ClangTidySuite,
    'coverage.extractor': cov_test.CoverageExtractorTestSuite,
    'detekt.report': detekt.DetektReportTestSuite,
    'exectest': py_test.ExecTest,
    'fuzz.test': fuzz_test.FuzzTestSuite,
    'g_benchmark': benchmark.GBenchmarkSuite,
    'go.bench': go_test.GoBenchSuite,
    'go.test': go_test.GoTestSuite,
    'gofmt': py_test.GoFmtTestSuite,
    'govet': py_test.GoVetTestSuite,
    'gunittest': gtest.GUnitTestSuite,
    'iwyu': iwyu.IwyuSuite,
    'java.dependency.test': py_test.ClasspathClashTestSuite,
    'java.style': java_style.JavaStyleTestSuite,
    'junit.test': junit.JavaTestSuite,
    'junit5.test': junit.Junit5TestSuite,
    'junit6.test': junit.Junit6TestSuite,
    'ktlint': java_style.KtlintTestSuite,
    'py.imports': py_test.CheckImportsTestSuite,
    'py3test.bin': py_test.Py3TestBinSuite,
    'pytest.bin': py_test.PyTestBinSuite,
    'ts_check': ts_test.TsCheckSuite,
    'unittest.py': library_ut.UnitTestSuite,
    'y_benchmark': benchmark.YBenchmarkSuite,
}


class MalformedTestDartError(ValueError):
    mute = True


def _error_project_path(entry: dartfile.DartEntry) -> str:
    # Reports also use this path as a directory. Accept only relative project paths on either OS.
    path = entry.get('SOURCE-FOLDER-PATH')
    if not isinstance(path, str) or not path or not path.isprintable():
        return '.'
    project = pathlib.PureWindowsPath(path)
    if project.anchor or '..' in project.parts:
        return '.'
    return path


def generate_tests_by_dart(
    dart_content,
    target_platform_descriptor=None,
    multi_target_platform_run=False,
    opts=None,
    with_wine=None,
    dart_string_pool=None,
    *,
    report_configure_error: Callable[[str, str], None] | None = None,
):
    def report_parse_error(message: str, entry: dartfile.DartEntry) -> None:
        if report_configure_error is None:
            raise MalformedTestDartError(message)
        report_configure_error(message, _error_project_path(entry))

    darts = dartfile.parse_dart(
        dart_content=dart_content.split('\n'),
        string_pool=dart_string_pool,
        record_separator=_TEST_DART_SEPARATOR,
        on_error=report_parse_error,
    )

    suites = suite_storage.Suites()
    darts = dartfile.merge_darts(darts)
    suites_dict: dict[tuple[str, ...], suite_storage.SuiteRef] = {}
    for dart_info in darts:
        suite = gen_suite(dart_info, target_platform_descriptor, multi_target_platform_run, with_wine)
        if suite is None:
            continue
        suite_uid = dartfile.get_suite_id(suite)
        if suite_uid in suites_dict:
            with suites.read(suites_dict[suite_uid]) as existing_suite:
                duplicate_allowed = all(
                    [
                        not existing_suite.is_skipped(),
                        existing_suite.fork_test_files_requested(opts),
                        not suite.is_skipped(),
                        suite.fork_test_files_requested(opts),
                    ]
                )
            if not duplicate_allowed:
                logger.error(
                    'Found duplicate suite %s, name %s in %s; keeping the first',
                    suite_uid,
                    suite.name,
                    suite.project_path,
                )
        else:
            suites_dict[suite_uid] = suites.add(suite)
    return suites


def gen_suite(
    meta, target_platform_descriptor=None, multi_target_platform_run=False, with_wine=None
) -> types_common.AbstractTestSuite:
    # we must have a field 'SCRIPT-REL-PATH' to be able to get a suite
    # regardless of type of meta (dart etc)
    script_rel_path = meta['SCRIPT-REL-PATH']
    suite = SUITE_MAP.get(script_rel_path)

    if suite:
        try:
            _suite = suite(
                meta,
                target_platform_descriptor=target_platform_descriptor,
                multi_target_platform_run=multi_target_platform_run,
            )
            if with_wine:
                assert with_wine == 'wine64', 'unexpected wine type (use wine64)'
                _suite.wine_path = tools.get_wine64_path(_suite.global_resources)
            return _suite
        except Exception as e:
            logger.exception("%s - for %r suite", e, suite)
            raise
    else:
        logger.warning('Unable to detect type of test by SCRIPT-REL-PATH {}'.format(script_rel_path))


def generate_diff_tests(opts, target_platform_descriptor):
    revision = opts.test_diff or "HEAD"
    project_path = os.path.relpath(opts.abs_targets[0], opts.arc_root)
    return suite_storage.Suites.from_models(
        [types_common.DiffTestSuite(project_path, revision, target_platform_descriptor=target_platform_descriptor)]
    )


def configure_platform_runners(suites, tc):
    platform = tc.get('platform', {})
    target_os = platform.get('target', {}).get('os')
    target_arch = platform.get('target', {}).get('arch')

    if target_os == 'IOS':
        for test in suites:
            if (test.binary_path('') or '').endswith('.ios.tar'):
                if not test.get_ios_device_type():
                    continue
                if target_arch == 'x86_64':
                    test.special_runner = 'ios.simctl.x86_64'
                elif target_arch == 'i386':
                    test.special_runner = 'ios.simctl.i386'
            elif target_arch == 'x86_64':
                test.special_runner = 'ios'
    elif target_os == 'IOSSIM':
        for test in suites:
            if (test.binary_path('') or '').endswith('.ios.tar'):
                if not test.get_ios_device_type():
                    continue
                if target_arch == 'arm64':
                    test.special_runner = 'ios.simctl.arm64'
    elif target_os == 'ANDROID':
        for test in suites:
            if not test.get_android_apk_activity():
                continue
            if target_arch == 'x86_64':
                test.special_runner = 'android.x86_64'
            elif target_arch == 'i686':
                test.special_runner = 'android.i686'
            elif target_arch == 'armv8a':
                test.special_runner = 'android.armv8a'
