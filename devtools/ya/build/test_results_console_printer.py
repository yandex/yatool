import typing
from collections.abc import Iterable

import devtools.ya.test.const
import devtools.ya.test.reports
import devtools.ya.test.suite_storage.suites as suite_storage
from devtools.ya.test.util.shared import build_filter_message

# A run over a large tree may find many such suites: keep the final report readable
OVERSPLIT_SUITES_SHOWN = 10


class OversplitSuite(typing.NamedTuple):
    project_path: str
    suite_type: str
    chunks: int
    tests: int


def get_skipped_tests_annotations(suites):
    by_message = {}
    for suite in suites:
        if suite.is_skipped():
            skipped_msg = suite.get_comment()
            if skipped_msg not in by_message:
                by_message[skipped_msg] = 0
            by_message[skipped_msg] += 1
    return ["{}: {}".format(msg, count) for msg, count in by_message.items()]


def is_empty_suite(suite):
    return not suite.has_comment() and not any(c.has_comment() for c in suite.chunks) and not suite.tests


def remove_empty_suites(suites):
    '''
    Empty suites may appears if filtering requested
    when test node is launched with user specified filter and it doesn't contain required tests
    '''
    return suite_storage.Suites.from_models(suites).select(lambda suite: not is_empty_suite(suite))


def get_number_of_empty_suites(suites):
    return len(suites) - len(remove_empty_suites(suites))


def get_suites_to_show(suites, fail_fast=False, report_skipped_suites=False):
    suites_to_show = suite_storage.Suites.from_models(suites).select(
        lambda suite: not suite.is_skipped() or report_skipped_suites
    )
    suites_to_show = remove_empty_suites(suites_to_show)
    if fail_fast:
        failed = suites_to_show.select(lambda suite: suite.get_status() != devtools.ya.test.const.Status.GOOD)
        if failed:
            suites_to_show = failed.select_refs([next(failed.refs())])
    return suites_to_show


def _is_test_set_complete(opts) -> bool:
    # -X is not listed: it narrows a suite through its additional filters, which are checked per suite
    narrowed = opts.tests_filters or opts.tests_chunk_filters or opts.test_files_filter
    # Raw runner arguments may select tests on their own (pytest -k, --gtest_filter): ya does not parse them
    runner_args = opts.pytest_args or opts.junit_args or opts.test_binary_args
    return not (narrowed or runner_args or opts.fail_fast)


def find_oversplit_suites(opts, suites: Iterable[suite_storage.Suite]) -> list[OversplitSuite]:
    """Find suites whose ya.make requests more chunks than the suite has tests, most excess chunks first.

    Every chunk is a separate test node that reserves the suite requirements, so the chunks beyond the test
    count are paid for and run nothing. The test count is trusted only for complete runs: filtered,
    interrupted and failed suites are skipped. So are --split-factor and --test-prepare runs, where the chunk
    count does not come from ya.make.
    """
    if opts.testing_split_factor or opts.test_prepare or not _is_test_set_complete(opts):
        return []
    suites = suite_storage.Suites.from_models(suites)
    oversplit = []
    for ref in suites.refs():
        # Nothing is changed here, and a mutable loan would write every visited suite back to the storage
        with suites.read(ref) as suite:
            if suite.is_skipped() or not suite.chunks_partition_tests() or suite.get_additional_filters():
                continue
            if suite.get_errors() or any(chunk.get_errors() for chunk in suite.chunks):
                continue
            # A deselected record is a test the chunk did not run: left to another chunk or dropped by the runner
            tests = sum(test.status != devtools.ya.test.const.Status.DESELECTED for test in suite.tests)
            chunks = len(suite.gen_suite_chunks(opts))
            if 0 < tests < chunks:
                oversplit.append(OversplitSuite(suite.project_path, suite.get_type(), chunks, tests))
    return sorted(oversplit, key=lambda suite: (suite.tests - suite.chunks, suite.project_path))


def format_oversplit_warning(oversplit: list[OversplitSuite]) -> str:
    lines = [
        "More chunks are requested than there are tests, the extra chunks are empty test nodes. "
        "Lower SPLIT_FACTOR or drop FORK_TESTS/FORK_SUBTESTS in ya.make:"
    ]
    for suite in oversplit[:OVERSPLIT_SUITES_SHOWN]:
        tests = "1 test" if suite.tests == 1 else f"{suite.tests} tests"
        lines.append(f"  {suite.project_path} <{suite.suite_type}>: {suite.chunks} chunks for {tests}")
    hidden = len(oversplit) - OVERSPLIT_SUITES_SHOWN
    if hidden > 0:
        lines.append(f"  ... and {hidden} more")
    return "\n".join(lines)


def _make_reporter(opts, display):
    if getattr(display, 'structured', False):
        return devtools.ya.test.reports.JsonlReporter(
            display,
            omitted_test_statuses=opts.omitted_test_statuses,
            show_deselected=opts.show_deselected_tests,
            show_skipped=opts.show_skipped_tests,
            truncate=not opts.inline_diff,
            arc_root=opts.arc_root,
            fail_fast=opts.fail_fast,
            last_failed_tests=opts.last_failed_tests,
            show_slowest=opts.show_slowest_tests,
        )
    return devtools.ya.test.reports.ConsoleReporter(
        show_passed=opts.show_passed_tests,
        show_deselected=opts.show_deselected_tests,
        show_skipped=opts.show_skipped_tests,
        show_test_cwd=opts.keep_temps,
        show_metrics=opts.show_metrics,
        truncate=not opts.inline_diff,
        omitted_test_statuses=opts.omitted_test_statuses,
        show_suite_logs_for_tags=(
            [devtools.ya.test.const.YaTestTags.ForceSandbox] if opts.run_tagged_tests_on_sandbox else []
        ),
        display=display,
        show_slowest=opts.show_slowest_tests,
    )


def print_tests_results_to_console(opts, display, suites):
    filter_description = ", ".join(get_skipped_tests_annotations(suites))
    suites_to_show = get_suites_to_show(suites, opts.fail_fast, opts.report_skipped_suites)
    reporter = _make_reporter(opts, display)

    filter_message = build_filter_message(
        filter_description, opts.tests_filters, get_number_of_empty_suites(suites_to_show)
    )

    if filter_message:
        reporter.on_warning(filter_message)

    for suite in suites_to_show:
        reporter.on_test_suite_finish(suite)

    reporter.on_tests_finish(suites_to_show)

    oversplit = find_oversplit_suites(opts, suites_to_show)
    if oversplit:
        reporter.on_warning(format_oversplit_warning(oversplit))
