import collections
import logging
import os
import time
import typing

from library.python import windows, tmp
import exts.yjson as json

from yalibrary.store import new_store
from yalibrary.runner import uid_store
from devtools.ya.test.test_types.common import AbstractTestSuite
import devtools.ya.test.suite_storage.suites as suite_storage

if typing.TYPE_CHECKING:
    import yalibrary.runner.tasks.result as result_tasks

logger = logging.getLogger(__name__)
STATUS_STORE_SIZE = 10 * 1024 * 1024  # 10MB
STATUS_STORE_TTL = 1  # last run
EMPTY_STATUS_SIZE = len(json.dumps({}).encode('utf-8'))


type StoreItemInfo = uid_store.UidStoreItemInfo | new_store.NewStoreItemInfo
type TestsStatuses = dict[str, str]


class SizeFilter:
    def __init__(self, size_limit: int) -> None:
        self.size_limit = size_limit
        self.total_size = 0
        self._items = {}

    def __call__(self, item: StoreItemInfo) -> bool:
        if item.uid in self._items:
            return False
        size = item.size
        self.total_size += size
        self._items[item.uid] = item
        return self.total_size < self.size_limit


class AgeFilter:
    def __init__(
        self, age_limit: int, *, invalid_uids: set[str] | None = None, retained_uids: set[str] | None = None
    ) -> None:
        self.now = time.time()
        self.age_limit = age_limit
        self.invalid_uids = invalid_uids
        self.retained_uids = retained_uids
        self.total_size = 0

    def __call__(self, item: StoreItemInfo) -> bool:
        if self.invalid_uids is not None and item.uid in self.invalid_uids:
            return False
        # Only the canonical empty JSON object is a saved success. A retained
        # UID can have acquired a failure since selection (or context export).
        leave_in_store = (
            item.uid in (self.retained_uids or ())
            and item.size == EMPTY_STATUS_SIZE
            or item.timestamp > self.now - self.age_limit
        )
        if leave_in_store:
            self.total_size += item.size
        return leave_in_store


class StatusStore:
    def __init__(self, store_path: str) -> None:
        if windows.on_win():
            self.store = uid_store.UidStore(store_path)
        else:
            self.store = new_store.NewStore(store_path)

    def put(self, uid: str, content: TestsStatuses) -> None:
        with tmp.temp_file() as temp_file:
            with open(temp_file, 'w', encoding='utf8') as afile:
                json.dump(content, afile)
            self.store.put(uid, os.path.split(temp_file)[0], [temp_file])

    def get(self, uid: str) -> TestsStatuses | None:
        with tmp.temp_dir() as tmp_dir:
            if self.store.try_restore(uid, tmp_dir):
                with open(os.path.join(tmp_dir, os.listdir(tmp_dir)[0]), encoding='utf-8') as afile:
                    return json.load(afile)
            else:
                return None

    def compact(
        self, max_size: int, ttl: int, *, invalid_uids: set[str] | None = None, retained_uids: set[str] | None = None
    ) -> None:
        mem_age_filter = AgeFilter(age_limit=ttl, invalid_uids=invalid_uids, retained_uids=retained_uids)
        self.store.strip(mem_age_filter)
        if mem_age_filter.total_size > 2 * max_size:
            self.store.strip(SizeFilter(max_size))
        self.flush()

    def close(self) -> None:
        self.store.close()

    def flush(self) -> None:
        self.store.flush()


def get_tests_restart_cache_dir(garbage_dir: str) -> str:
    return os.path.join(garbage_dir, 'cache', 'trc')


# TODO (v-korovin): Use Status from test_const

RERUN_FULL_CHUNK_STATUSES = (
    'crashed',
    'fail',
    'internal',
)


def _get_tests_statuses(trace_path: str, suite_hash: str) -> TestsStatuses:
    res = {}
    with open(trace_path) as read_file:
        for test_info in read_file:
            test_info = json.loads(test_info)

            if test_info_value := test_info.get('value'):
                if test_info['name'] == 'chunk-event':
                    # For full status list look into build/plugins/lib/test_const/__init__.py::Status
                    test_statuses = [error[0] for error in test_info_value.get('errors', tuple())]

                    if not test_statuses:
                        # No errors in chunk-event means all ok
                        pass
                    elif failed_statuses := set(
                        status for status in test_statuses if status in RERUN_FULL_CHUNK_STATUSES
                    ):
                        # If a chunk fails we mark the whole suite as failed. We can't reliably rerun chunks
                        # because the set of tests in a chunk can change between runs moving test files
                        # that trigger the chunk failure to other chunks.
                        logger.debug(
                            "Mark FULL CHUNK %s as failed because of chunk-event error statuses %s",
                            suite_hash,
                            failed_statuses,
                        )
                        # TODO: Use Status from test_const and merge_statuses_info?
                        return {suite_hash: ','.join(failed_statuses)}
                    else:
                        # We want rerun tests in chunks granullary if `timeout`, `not_launched` and other chunk-event statuses happens
                        pass

                if all([key in test_info_value for key in ['status', 'subtest', 'class']]):
                    test_name = test_info_value['class'] + '::' + test_info_value['subtest']
                    res[test_name] = test_info_value['status']

    # TODO: if res is empty, why?
    return res


def _get_trace_path(res_list) -> str | None:
    for res_elem in res_list:
        if 'trace_file' in res_elem:
            return res_elem['trace_file']


TEST_GOOD_STATUSES = {
    'good',
    'xfail',
    'skipped',
    'xfaildiff',
    'xpass',
}


def _merge_statuses_info(old_info: TestsStatuses | None, new_info: TestsStatuses) -> TestsStatuses:
    if old_info is None:
        old_info = {}
    result_info = old_info.copy()
    for test_name, status in new_info.items():
        if test_name in old_info and status in TEST_GOOD_STATUSES:
            result_info.pop(test_name)
        if test_name not in old_info and status not in TEST_GOOD_STATUSES:
            result_info[test_name] = status
    return result_info


def _get_suite_trace_path(res: 'result_tasks.ResultArtifacts', suite: AbstractTestSuite) -> str | None:
    if not suite.result_uids:
        return None
    # The first result is the actual run or merged chunks; later fuzz results
    # can contain only corpus-upload metadata, without a test trace.
    result = res.get(suite.result_uids[0])
    return _get_trace_path(result) if result is not None else None


def _combine_suite_statuses(first: TestsStatuses | None, second: TestsStatuses | None) -> TestsStatuses | None:
    # Variants sharing a state hash must not hide another platform's failure.
    if first is None or second is None:
        return None
    combined = first.copy()
    for name, status in second.items():
        if name not in combined or status not in TEST_GOOD_STATUSES:
            combined[name] = status
    return combined


def cache_test_statuses(
    res: 'result_tasks.ResultArtifacts',
    tests: list[AbstractTestSuite],
    garbage_dir: str,
    last_failed_tests: bool,
    *,
    selection_state: dict[str, int] | None = None,
) -> None:
    suites = suite_storage.Suites.from_models(tests)
    traces: dict[str, list[str | None]] = collections.defaultdict(list)
    for ref in suites.refs():
        with suites.read(ref) as suite:
            traces[suite.get_state_hash()].append(_get_suite_trace_path(res, suite))
    skipped_successes = (
        {uid for uid, count in (selection_state or {}).items() if count == 0 and uid not in traces}
        if last_failed_tests
        else set()
    )
    invalid_uids = {uid for uid, paths in traces.items() if None in paths}
    invalid_uids.update(
        uid for uid, count in (selection_state or {}).items() if count < 0 or count > len(traces.get(uid, ()))
    )
    status_storage = StatusStore(get_tests_restart_cache_dir(garbage_dir))
    try:
        # Expire the preceding snapshot before trace parsing, including if parsing
        # later raises or is interrupted. Never manufacture skipped successes.
        status_storage.compact(
            max_size=STATUS_STORE_SIZE,
            ttl=STATUS_STORE_TTL,
            invalid_uids=invalid_uids,
            retained_uids=skipped_successes,
        )
        observed: dict[str, TestsStatuses | None] = {uid: None for uid in invalid_uids}
        for uid, paths in traces.items():
            if uid in invalid_uids:
                continue
            for path in paths:
                statuses = _get_tests_statuses(path, uid) if path is not None else None
                observed[uid] = _combine_suite_statuses(observed[uid], statuses) if uid in observed else statuses
        all_empty = any(statuses is not None for statuses in observed.values()) and not any(observed.values())
        for uid, statuses in observed.items():
            if statuses is None:
                continue
            if last_failed_tests and all_empty:
                status_storage.put(uid, {})
            else:
                merged = _merge_statuses_info(status_storage.get(uid), statuses)
                status_storage.put(uid, merged)
        status_storage.flush()
    finally:
        status_storage.close()
