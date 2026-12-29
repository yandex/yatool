import collections
import contextlib
import copy
import functools
import glob
import logging
import os
import stat
import subprocess
import sys
import tempfile
import time
import typing as tp  # noqa
from collections.abc import Mapping
from devtools.ya.test import const

import six

import app_config
import devtools.ya.build.build_plan as bp
import devtools.ya.build.build_result as br
import devtools.ya.build.gen_plan as gp
import devtools.ya.build.graph as lg
from devtools.ya.build import ccgraph, configuration, yt_local_warming
import devtools.ya.build.owners as ow
import devtools.ya.build.reports.autocheck_report as ar
import devtools.ya.build.reports.results_listener as pr
import devtools.ya.build.stat.graph_metrics as st
import devtools.ya.build.stat.statistics as bs
import devtools.ya.core.config as core_config
import devtools.ya.core.gsid
import devtools.ya.core.error
import devtools.ya.core.event_handling as event_handling
import devtools.ya.core.profiler as cp
import devtools.ya.core.yarg
import exts.asyncthread as core_async
import exts.fs
import exts.hashing as hashing
import exts.path2
import exts.timer
import exts.yjson as json
import devtools.ya.test.common.ytest_common_tools as yct
import devtools.ya.test.const
import devtools.ya.test.util.tools as test_tools
from devtools.ya.build import build_facade
from devtools.ya.build import frepkage, test_results_console_printer
from devtools.ya.build.evlog.progress import (
    finish_configure_progress,
    get_print_status_func,
    YmakeTimeStatistic,
)
from devtools.ya.build.reports import build_reports as build_report
from devtools.ya.build.reports import configure_error as ce
from devtools.ya.build.reports import results_report
from devtools.ya.core import stage_tracer
from devtools.ya.core.report import ReportTypes, telemetry
from devtools.ya.yalibrary.active_state import Cancelled
from devtools.ya.yalibrary import sjson
import devtools.ya.test.suite_storage.suites as suite_storage
import devtools.ya.test.suite_storage.disk as disk_storage
from devtools.ya.yalibrary.graph_node_index import GraphNodeIndex
from devtools.ya.build.reports.reverse_index import ReverseIndex
import library.python.filelock as filelock
import library.python.tmp as tmp
import library.python.windows as windows
import library.python.func as func
from exts.decompress import udopen
from exts.compress import zcopen
from yalibrary import tools
from yalibrary.last_failed import last_failed
from yalibrary.runner import patterns as ptrn
from yalibrary.runner import result_store
from yalibrary.runner import ring_store
from yalibrary.runner import uid_store
from yalibrary.toolscache import (
    toolscache_version,
    get_task_stats,
    release_all_data,
    post_local_cache_report,
    tc_force_gc,
)
import yalibrary.display
import yalibrary.platform_matcher as pm
import yalibrary.status_view as status_view
from devtools.ya.build.cache_kind import CacheKind
from devtools.ya.yalibrary.yandex.distbuild import distbs_consts

try:
    from yalibrary import build_graph_cache
except ImportError:
    build_graph_cache = None


CACHE_GENERATION = '2'

ARC_PREFIX = 'arcadia/'

logger = logging.getLogger(__name__)
stager = stage_tracer.get_tracer("ya_make")


def _optional_graph_dump_mode(path: str) -> int | None:
    """Validate an optional atomic destination and return its existing permissions."""
    if not os.path.basename(path):
        raise OSError('Optional graph dump requires a file path without a trailing separator')
    try:
        target = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(target.st_mode) or target.st_nlink != 1:
        raise OSError(
            'Optional graph dump requires a regular file with one hard link; links and special files are skipped'
        )
    return stat.S_IMODE(target.st_mode)


class ConfigurationError(Exception):
    mute = True

    def __init__(self, msg=None):
        super().__init__(msg or 'Configure error (use -k to proceed)')


class EmptyProfilesListException(Exception):
    mute = True


def match_urls_and_outputs(urls, outputs):
    def norm(p):
        return os.path.normpath(p).replace('$(BUILD_ROOT)/', '')

    result = {}
    urls = {(norm(u), u) for u in urls}
    assert len(urls) == len(outputs), (urls, outputs)
    norm_outs = [(norm(o), o) for o in outputs]
    for norm_out, out in sorted(norm_outs, key=lambda oo: len(oo[1]), reverse=True):
        for norm_url, url in urls:
            if norm_url.endswith(norm_out):
                result[url] = out
                urls.remove((norm_url, url))
                break

    assert len(urls) == 0, urls
    return result


def remove_safe(p):
    try:
        exts.fs.remove_tree(p)
    except OSError as e:
        logger.debug('in remove_safe(): %s', e)


def normalize_by_dir(dirs, dir_):
    res = []

    for d in dirs:
        if exts.path2.path_startswith(d, dir_):
            res.append(dir_)

        else:
            res.append(d)

    return res


def test_list_event(record):
    # type: (dict) -> dict
    """Project one suite record of the list node output into a `tests` event."""
    event = {'type': 'tests', 'path': record['project-path'], 'suite': record['test-type']}
    if record.get('test-size'):
        event['size'] = record['test-size']
    if record.get('test-tags'):
        event['tags'] = sorted(record['test-tags'])
    if record.get('target-platform-descriptor'):
        event['platform'] = record['target-platform-descriptor']
    tests = []
    for item in record.get('tests', []):
        info = yct.SubtestInfo.from_json(item)
        test = {'name': devtools.ya.test.const.TEST_SUBTEST_SEPARATOR.join([info.test, info.subtest])}
        if info.skipped:
            test['skipped'] = True
        if info.tags:
            test['tags'] = sorted(info.tags)
        tests.append(test)
    event['tests'] = tests
    if record.get('error'):
        event['error'] = record['error']
    return event


def fix_dir(s):
    # type: (str) -> str
    """Turn a ymake Where reference into a project directory: $S/dir/ya.make and $B/dir/out both give dir."""
    if s.startswith('$S/'):
        s = s.replace('$S/', '').replace('/ya.make', '')
    elif s.startswith('$B/'):
        s = os.path.dirname(s).replace('$B/', '')
    return s


class DisplayMessageSubscriber(event_handling.SubscriberSpecifiedTopics):
    topics = {"NEvent.TDisplayMessage"}

    def _should_print(self, msg):
        # type: (dict) -> bool
        if self._opts.be_verbose:
            return True

        if 'noauto' in msg:
            if msg.strip().endswith('.py'):
                return False

        return True

    def __init__(self, opts, display, printed=None):
        # type: (tp.Any, tp.Any, tp.Any | None) -> None
        self._opts = opts
        self._display = display
        self._structured = getattr(display, 'structured', False)
        self._printed = printed or set()
        self._plain = getattr(opts, 'output_style', None) == status_view.plain.STYLE

    @staticmethod
    def _plain_message(severity, sub, platform, where, data):
        # type: (str, str, str, str, str) -> str
        """One line, grep-able by its prefix: `ERROR: {platform} [sub] path:row:col: text`."""
        prefix = status_view.plain.SEVERITY_BY_NAME.get(severity, severity.upper())
        parts = [platform.strip(), sub, where + ':' if where else '', data]
        return status_view.plain.line(prefix, ' '.join(part for part in parts if part))

    def _action(self, event):
        # type: (dict) -> None
        severity = event['Type']
        sub = '[' + event['Sub'] + ']' if event['Sub'] else ''
        data = event['Message']

        data = six.ensure_str(data)

        row_col = ':{}:{}'.format(event['Row'], event['Column']) if 'Row' in event and 'Column' in event else ''
        platform = (
            '{{{}}} '.format(pm.get_platform_id_from_string(event['Platform']) or event['Platform'])
            if 'Platform' in event
            else ''
        )

        if self._plain:
            where = event['Where'] + row_col if 'Where' in event else ''
            msg = self._plain_message(severity, sub, platform, where, data)
        else:
            where = 'in [[imp]]{}[[rst]]{}: '.format(event['Where'], row_col) if 'Where' in event else ''
            msg = '{}[[{}]]{}{}[[rst]]: {}{}'.format(platform, event['Mod'], severity, sub, where, data)
        if msg not in self._printed and (self._opts.be_verbose or severity != 'Debug'):
            self._printed.add(msg)

            if self._should_print(msg):
                if self._structured:
                    self._display.emit_event(self._to_event(event))
                else:
                    self._display.emit_message(msg)

    @staticmethod
    def _to_event(event):
        # type: (dict) -> dict
        """Project a TDisplayMessage into a configure fail (errors) or message (the rest)."""
        if event['Type'] == 'Error':
            result = {'type': 'fail', 'stage': 'configure'}
        else:
            severity = {'Warn': 'warning'}.get(event['Type'], 'info')
            result = {'type': 'message', 'severity': severity}
        if 'Where' in event:
            result['path'] = fix_dir(event['Where'])
        result['text'] = yalibrary.display.strip_markup(six.ensure_str(event['Message'])).strip()
        details = {}
        if 'Row' in event and 'Column' in event:
            details['row'] = event['Row']
            details['column'] = event['Column']
        if event.get('Sub'):
            details['sub'] = event['Sub']
        if 'Platform' in event:
            details['platform'] = pm.get_platform_id_from_string(event['Platform']) or event['Platform']
        result['details'] = details
        return result


class YmakeEvlogSubscriber(event_handling.SubscriberLoggable):
    def __init__(
        self, evlog_writer  # type: tp.Any
    ):
        self._evlog_writer = evlog_writer

    def _action(self, event):
        # type: (dict) -> None
        self._evlog_writer(event['_typename'], **event)


class PrintMessageSubscriber(event_handling.SubscriberLoggable):
    def __init__(self):
        self.errors = collections.defaultdict(set)

    def _action(self, event):
        # type: (dict) -> None
        if event['_typename'] == 'NEvent.TDisplayMessage' and event['Type'] == 'Error' and 'Where' in event:
            platform = (
                '{{{}}}: '.format(pm.get_platform_id_from_string(event['Platform']) or event['Platform'])
                if 'Platform' in event
                else ''
            )
            self.errors[fix_dir(event['Where'])].add(
                ce.ConfigureError(
                    message=platform + event['Message'].strip(),
                    row=event.get('Row', 0),
                    column=event.get('Column', 0),
                )
            )
        elif event['_typename'] == 'NEvent.TLoopDetected' and event.get('LoopNodes'):
            nodes = []
            for item in event['LoopNodes']:
                nodes.append(item['Name'])

            message = 'Loop detected: ' + ' --> '.join(reversed(nodes))
            for item in event['LoopNodes']:
                if item['Type'] == 'Directory':
                    self.errors[fix_dir(item['Name'])].add(ce.ConfigureError(message=message, row=0, column=0))

        event_sorted = json.dumps(event, sort_keys=True)
        logger.debug('Configure message %s', event_sorted)


class AppendSubscriber(event_handling.SubscriberExcludedTopics):
    topics = set()

    def __init__(self, store):
        self._store = store

    def _action(self, event):
        self._store.append(event)


def _checkout(opts, display=None):
    if not getattr(opts, "checkout", False):
        return

    from yalibrary import vcs

    if vcs.detect_vcs_type(opts.arc_root) != "svn":
        logging.warning("--checkout supported only for SVN, option skipped")
        return

    from devtools.ya.yalibrary import checkout

    fetcher = checkout.VcsFetcher(opts.arc_root)

    from devtools.ya.build import evlog

    fetcher.fetch_base_dirs(
        thin_checkout=opts.thin_checkout, extra_paths=opts.checkout_extra_paths, quiet=opts.checkout_quiet
    )
    fetcher.fetch_dirs(opts.rel_targets, quiet=opts.checkout_quiet)

    missing_dirs = set()
    root_dirs = set()

    opts2 = copy.deepcopy(opts)

    opts2.continue_on_fail = True
    opts2.debug_options += ['x']

    while True:
        events = []
        try:
            with event_handling.EventQueue().subscription_scope(AppendSubscriber(events)) as event_queue:
                lg.build_graph_and_tests(opts2, check=False, event_queue=event_queue, display=display)
        except lg.GraphMalformedException:
            pass
        dirs, root_dirs = evlog.missing_dirs(events, root_dirs)

        if not opts.thin_checkout:
            # in the name of windows
            dirs = normalize_by_dir(dirs, 'contrib/java')

        dirs = [x if not x.startswith(ARC_PREFIX) else x[len(ARC_PREFIX) :] for x in dirs]
        add_arcadia_dirs = []
        for x in dirs:
            if x not in missing_dirs:
                add_arcadia_dirs.append(x)
        missing_dirs.update(add_arcadia_dirs)
        if add_arcadia_dirs:
            fetcher.fetch_dirs(add_arcadia_dirs, quiet=opts.checkout_quiet)
            continue
        break


@contextlib.contextmanager
def configuration_reporting(opts, app_ctx, ymake_stats, event_queue=None):
    printed = set()
    errors_collector = PrintMessageSubscriber()

    configure_time_subscribers = [
        DisplayMessageSubscriber(opts, getattr(app_ctx, 'display', None), printed),
        ymake_stats,
        errors_collector,
    ]

    if getattr(app_ctx, 'evlog', None):
        configure_time_subscribers.append(
            YmakeEvlogSubscriber(app_ctx.evlog.get_writer('ymake')),
        )

    queue = event_queue if event_queue is not None else app_ctx.event_queue
    with queue.subscription_scope(*configure_time_subscribers):
        yield errors_collector


def _build_graph_and_tests(opts, app_ctx, ymake_stats, *, graph_output=None):
    display = getattr(app_ctx, 'display', None)
    _checkout(opts, display)

    output_options = {'graph_output': graph_output} if graph_output is not None else {}
    with configuration_reporting(opts, app_ctx, ymake_stats) as errors_collector:
        # A partial test graph is safe only when this collector receives the rejected declarations.
        graph, tests, stripped_tests, _, make_files = lg.build_graph_and_tests(
            opts=opts,
            check=True,
            event_queue=app_ctx.event_queue,
            display=display,
            recover_test_dart_errors=True,
            **output_options,
        )

    errors = {path: sorted(errors) for path, errors in errors_collector.errors.items()}
    return graph, tests, stripped_tests, errors, make_files


def _advanced_lock_available(opts):
    return not windows.on_win() and getattr(opts, 'new_store', False)


def make_lock(opts, garbage_dir, write_lock=False, non_blocking=False):
    exts.fs.ensure_dir(garbage_dir)
    lock_file = os.path.join(garbage_dir, '.lock')

    if _advanced_lock_available(opts):
        from portalocker import Lock, LOCK_EX, LOCK_NB, LOCK_SH

        timeout = 2 if non_blocking else 1000000000
        return Lock(lock_file, mode='w', timeout=timeout, flags=LOCK_EX | LOCK_NB if write_lock else LOCK_SH | LOCK_NB)

    return filelock.FileLock(lock_file)


def get_yt_token(opts):
    token = opts.yt_token or opts.oauth_token
    if not token:
        try:
            from yalibrary import oauth

            token = oauth.get_token(core_config.get_user())
        except Exception as e:
            logger.warning("Failed to get YT token: %s", e)
    return token


class CacheFactory:
    def __init__(self, opts):
        self._opts = opts
        self.warming_yt_profile = None
        self.warming_manifest = None
        if getattr(opts, 'bazel_remote_warming_manifest', None):
            from yalibrary.bazel_warming.manifest import ManifestWriter

            self.warming_manifest = ManifestWriter(
                opts.bazel_remote_warming_manifest,
                opts.bazel_remote_warming_run_id,
                opts.dist_cache_max_file_size,
                require_larry_observations=getattr(opts, 'larry_addr', None) is not None,
            )

    def start_dist_cache(self) -> tp.Callable | None:
        # Larry owns execution caches. Start legacy setup only for consumers
        # that still inspect frontend cache metadata; ignoring an eager future
        # later would leave backend initialization running in the background.
        frontend_consumers = (
            'use_distbuild',
            'yt_replace_result',
            'dist_cache_evict_cached',
            'yt_local_max_nodes_per_core',
            'stat_only_report_file',
        )
        selects_larry = getattr(self._opts, 'larry_addr', None) is not None or (
            getattr(self._opts, 'yt_local_warming_runner', 'classic') == 'larry-sync' and not self._opts.use_distbuild
        )
        if selects_larry and not any(getattr(self._opts, name, False) for name in frontend_consumers):
            return None
        return core_async.future(self.get_dist_cache_instance)

    def get_dist_cache_instance(self):
        cache_instance = self._try_init_bazel_remote_cache()
        if cache_instance is None:
            cache_instance = self._try_init_yt_dist_cache()
        return cache_instance

    def get_local_cache_instance(self, garbage_dir):
        if windows.on_win():
            # Execution can rebuild a cache miss. Other UidStore consumers, including
            # test-status history, retain their existing error semantics.
            return uid_store.UidStore(os.path.join(garbage_dir, 'cache', CACHE_GENERATION), repair_unreadable=True)

        if getattr(self._opts, 'build_cache', False):
            from yalibrary.toolscache import ACCache, buildcache_enabled

            # garbage_dir is configured in yalibrary.toolscache
            if buildcache_enabled(self._opts):
                return ACCache(os.path.join(garbage_dir, 'cache', '7'))

        if getattr(self._opts, 'new_store', False) and getattr(self._opts, 'new_runner', False):
            from yalibrary.store import new_store

            store = new_store.NewStore(os.path.join(garbage_dir, 'cache', '6'))
            return store

        return ring_store.RingStore(os.path.join(garbage_dir, 'cache', CACHE_GENERATION))

    def _try_init_bazel_remote_cache(self):
        if not self._can_use_bazel_remote_cache():
            return None
        return self._init_bazel_remote_cache()

    def _try_init_yt_dist_cache(self):
        if not self._can_use_yt_dist_cache():
            return None

        try:
            return self._init_yt_dist_cache()
        except ImportError as e:
            logger.warning("YT store is not available: %s", e)
            return None

    def _init_bazel_remote_cache(self):
        from yalibrary.store.bazel_store import bazel_store
        from devtools.ya.build.build_opts import parse_bazel_remote_caches

        caches = parse_bazel_remote_caches(getattr(self._opts, 'bazel_remote_caches', None))
        if caches:
            fits_filter = self._get_fits_filter()
            connection_pool_size = self._get_connection_pool_size()
            readonly = getattr(self._opts, 'bazel_remote_readonly', True)
            max_file_size = getattr(self._opts, 'dist_cache_max_file_size', 0)
            put_observer = self.warming_manifest.record_put if self.warming_manifest else None

            logger.debug("Bazel remote caches: %s", [cache['baseuri'] for cache in caches])
            stores = []
            for index, cache in enumerate(caches):
                stores.append(
                    bazel_store.BazelStore(
                        base_uri=cache['baseuri'],
                        username=cache.get('username'),
                        password=self._read_bazel_password(cache.get('password'), cache.get('password_file')),
                        readonly=readonly,
                        max_file_size=max_file_size,
                        max_connections=connection_pool_size,
                        timeout=getattr(self._opts, 'bazel_remote_timeout', bazel_store.DEFAULT_TIMEOUT),
                        fits_filter=fits_filter,
                        # Uploads go to the first cache only, so only it feeds the warming manifest.
                        put_observer=put_observer if index == 0 else None,
                    )
                )
            if len(stores) == 1:
                return stores[0]
            return bazel_store.MultiBazelStore(stores)

        password = self._get_bazel_password()
        fits_filter = self._get_fits_filter()
        connection_pool_size = self._get_connection_pool_size()
        persistence_config = getattr(self._opts, 'bazel_remote_warming_persistence_config', None)
        persistence = None
        if persistence_config:
            from yalibrary.bazel_warming.persistence import PersistenceObserver

            persistence = PersistenceObserver(
                persistence_config, self.warming_manifest, self._opts.bazel_remote_baseuri
            )

        return bazel_store.BazelStore(
            base_uri=getattr(self._opts, 'bazel_remote_baseuri'),
            username=getattr(self._opts, 'bazel_remote_username', None),
            password=password,
            readonly=getattr(self._opts, 'bazel_remote_readonly', True),
            max_file_size=getattr(self._opts, 'dist_cache_max_file_size', 0),
            max_connections=connection_pool_size,
            timeout=getattr(self._opts, 'bazel_remote_timeout', bazel_store.DEFAULT_TIMEOUT),
            fits_filter=fits_filter,
            put_observer=self.warming_manifest.record_put if self.warming_manifest else None,
            restore_observer=persistence,
            put_required=self._warming_requires_put if persistence is not None else None,
        )

    def _warming_requires_put(self, uid: str) -> bool:
        node = self.warming_manifest.selected_node(uid)
        return node is not None and node.cacheable

    def _init_yt_dist_cache(self):
        from yalibrary.store.yt_store import yt_store

        token = get_yt_token(self._opts)
        if self._opts.yt_replace_result_yt_upload_only:
            yt_store_class = yt_store.YndexerYtStore
        else:
            yt_store_class = yt_store.YtStore

        store = yt_store_class(
            self._opts.yt_proxy,
            self._opts.yt_dir,
            token=token,
            proxy_role=self._opts.yt_proxy_role,
            readonly=self._opts.yt_readonly,
            check_size=not self._opts.yt_readonly and bool(self._opts.yt_max_cache_size),
            max_cache_size=self._opts.yt_max_cache_size,
            max_file_size=getattr(self._opts, 'dist_cache_max_file_size', 0),
            probe_before_put=self._opts.yt_store_probe_before_put,
            probe_before_put_min_size=self._opts.yt_store_probe_before_put_min_size,
            retry_time_limit=self._opts.yt_store_retry_time_limit,
            init_timeout=self._opts.yt_store_init_timeout,
            prepare_timeout=self._opts.yt_store_prepare_timeout,
            crit_level=self._opts.yt_store_crit,
            gsid=devtools.ya.core.gsid.flat_session_id(),
            stager=stager,
            allow_tar=('.tar' in self._opts.add_result),
            allow_go=self._opts.yt_store_allow_go,
            cleanup_put_archive=getattr(self._opts, 'yt_store_async_put', False),
        )
        larry_heater_requested = getattr(self._opts, 'yt_local_warming_runner', 'classic') == 'larry-sync'
        if larry_heater_requested or yt_local_warming.requires_direct_yt_selection(self._opts):
            self.warming_yt_profile = yt_local_warming.YtSelectionProfile(
                store,
                self._opts.yt_proxy,
                self._opts.yt_dir,
                self._opts.yt_proxy_role,
                token,
            )
        return store

    def _can_use_bazel_remote_cache(self):
        import devtools.ya.build.build_opts as build_opts

        return all(
            (
                getattr(self._opts, 'bazel_remote_store', False),
                build_opts.parse_bazel_remote_caches(getattr(self._opts, 'bazel_remote_caches', None))
                or getattr(self._opts, 'bazel_remote_baseuri', None),
                not (getattr(self._opts, 'use_distbuild', False) and getattr(self._opts, 'bazel_readonly', False)),
            )
        )

    def _can_use_yt_dist_cache(self):
        return all(
            (
                getattr(self._opts, 'build_threads') > 0
                or getattr(self._opts, 'yt_replace_result')
                or getattr(self._opts, 'yt_store_refresh_on_read'),
                getattr(self._opts, 'yt_store', False),
                not (getattr(self._opts, 'use_distbuild', False) and getattr(self._opts, 'yt_readonly', False)),
            )
        )

    def _get_bazel_password(self):
        return self._read_bazel_password(
            getattr(self._opts, 'bazel_remote_password', None),
            getattr(self._opts, 'bazel_remote_password_file', None),
        )

    @staticmethod
    def _read_bazel_password(password, password_file):
        if not password and password_file:
            logger.debug("Using '%s' file to obtain bazel remote password", password_file)
            try:
                with open(password_file) as afile:
                    password = afile.read()
            except Exception as e:
                logger.warning("Failed to read bazel remote password file: %s", e)
        return password

    def _get_fits_filter(self):
        def fits_filter(node):
            if not isinstance(node, (Mapping, sjson.CompactMap)):
                node = node.args
            return is_dist_cache_suitable(node, None, self._opts)

        return fits_filter

    def _get_connection_pool_size(self):
        # NOTE: pool size must be equal to a number of runner's worker threads
        # to avoid "Connection pool is full" message
        # devtools/ya/yalibrary/runner/runner3.py
        return getattr(self._opts, 'dist_store_threads', 24) + getattr(self._opts, 'build_threads', 0) + 1


def make_dist_cache(dist_cache_future, opts, graph_nodes, heater_mode):
    if dist_cache_future is None or not graph_nodes:
        return None

    self_uids = [node.get('self_uid') or node['uid'] for node in graph_nodes]
    uids = [node['uid'] for node in graph_nodes]

    logger.debug("Waiting for dist cache setup")
    cache = dist_cache_future()
    if cache:
        logger.debug("Loading meta from dist cache")
        cache.prepare(
            self_uids,
            uids,
            refresh_on_read=opts.yt_store_refresh_on_read
            and not (
                getattr(opts, 'yt_local_warming_runner', 'classic') == 'larry-sync'
                and getattr(opts, 'yt_readonly', False)
                and not getattr(opts, 'use_distbuild', False)
            ),
            content_uids=opts.content_uids,
        )
    logger.debug("Dist cache prepared")
    return cache


def make_runner():
    from yalibrary.runner import runner3

    return runner3.run


def load_configure_errors(errors):
    loaded_errors = collections.defaultdict(list)

    if not errors:
        return loaded_errors

    for path, error_list in errors.items():
        if error_list == 'OK':
            loaded_errors[path].append(ce.ConfigureError('OK', 0, 0))
            continue

        for error in error_list:
            if isinstance(error, list) and len(error) == 3:
                loaded = ce.ConfigureError(*error)
            else:
                logger.debug('Suspicious configure error type: %s (error: %s)', type(error), error)
                loaded = ce.ConfigureError(str(error), 0, 0)
            loaded_errors[path].append(loaded)

    return loaded_errors


def configure_build_graph_cache_dir(app_ctx, opts):
    if opts.build_graph_cache_heater:
        return

    if not build_graph_cache:
        logger.debug('Build graph cache is not available in opensource')
        return

    if opts.build_graph_cache_cl_for_resource:
        logger.debug('Ymake cache resource and path to changlists file are taken from command options')
        return

    _, _, sandbox_token = app_ctx.fetcher_params
    build_graph_cache_resource_dir = build_graph_cache.BuildGraphCacheResourceDir(
        opts, app_ctx.legacy_sandbox_fetcher, sandbox_token
    )

    try:
        logger.debug("Build graph cache processing started")
        if not build_graph_cache_resource_dir.enabled():
            logger.debug("Build graph cache processing disabled")

            if build_graph_cache.is_cache_provided(opts) and not opts.build_graph_cache_cl:
                logger.warning(
                    '--build-graph-cache-dir/--build-graph-cache-archive needs change list provided with --build-graph-cache-cl for improved ymake performance'
                )
                return

            opts.build_graph_cache_cl = (
                build_graph_cache.prepare_change_list(opts) if build_graph_cache.is_cache_provided(opts) else None
            )
            return

        # Validate opts.build_graph_cache_resource.
        logger.debug("Getting build graph cache resource id")
        opts.build_graph_cache_resource = build_graph_cache_resource_dir.resource_id

        if build_graph_cache_resource_dir.safe_ymake_cache:
            logger.debug(
                'Safe caches set for resource {}: {}'.format(
                    build_graph_cache_resource_dir.resource_id, build_graph_cache_resource_dir.safe_ymake_cache
                )
            )
            if opts.build_graph_use_ymake_cache_params and 'normal' in opts.build_graph_use_ymake_cache_params:
                logger.debug(
                    'build_graph_use_ymake_cache_params before downgrade to safe caches: {}'.format(
                        opts.build_graph_use_ymake_cache_params
                    )
                )
                opts.build_graph_use_ymake_cache_params['normal'] = CacheKind.get_ymake_option(
                    build_graph_cache_resource_dir.safe_ymake_cache
                )
                opts.build_graph_use_ymake_cache_params_str = json.dumps(opts.build_graph_use_ymake_cache_params)
                logger.debug(
                    'build_graph_use_ymake_cache_params after downgrade to safe caches: {}'.format(
                        opts.build_graph_use_ymake_cache_params
                    )
                )

        download = not (opts.make_context_on_distbuild or opts.make_context_on_distbuild_only or opts.make_context_only)
        if download:
            logger.debug("Downloading build graph cache resource")
            opts.build_graph_cache_archive = build_graph_cache_resource_dir.download_build_graph_cache()

        logger.debug("Getting change list for build graph cache")
        opts.build_graph_cache_cl = build_graph_cache_resource_dir.merge_change_lists(opts)
        logger.debug("Build graph cache enabled")
    except Exception as e:
        build_graph_cache.reset_build_graph_cache(opts)
        logger.exception("(ya_make) Build graph cache disabled %s", e)


def get_suites_exit_code(suites, test_fail_exit_code=const.TestRunExitCode.Failed):
    return pr.summarize_suites(suites).exit_code(test_fail_exit_code)


# TODO: Merge to Context
class BuildContext:
    @classmethod
    def load_file(cls, params, app_ctx):
        """Restore custom-context suites into mutable disk storage unconditionally."""
        from devtools.ya.build import disk_graph
        from devtools.ya.test.suite_storage import loading as suite_loading

        with contextlib.ExitStack() as resources:
            source = resources.enter_context(suite_loading.SuiteCollector())
            data = disk_graph.load_custom_context(params, suite_consumer=source.consume)
            if 'tests' not in data:
                raise KeyError('tests')
            source.finish_loading()
            data['tests'] = source.tests
            data['stripped_tests'] = source.stripped_tests
            context = cls.load(params, app_ctx, data)
            context._resources.enter_context(resources.pop_all())
            return context

    @classmethod
    def load(cls, params, app_ctx, data):
        """Restore a disposable context, consuming its serialized suite dictionaries."""

        def restore_tests(pickled_tests):
            if isinstance(pickled_tests, suite_storage.Suites):
                return pickled_tests
            # Context already supplies pickle. Keep it off heap while retaining
            # edits for ordinary listeners, final reports and context export.
            return suite_storage.Suites.from_serialized(pickled_tests, disk_storage.DiskStorage())

        with contextlib.ExitStack() as loading:
            tests = restore_tests(data['tests'])
            loading.callback(tests.close)
            stripped = restore_tests(data.get('stripped_tests', {}))
            loading.callback(stripped.close)
            builder = YaMake(
                params,
                app_ctx,
                graph=data.get('graph'),
                tests=tests,
                stripped_tests=stripped,
                configure_errors=data['configure_errors'],
                make_files=data['make_files'],
                last_failed_selection=data.get('last_failed_selection'),
            )
            context = cls(builder, owners=data['owners'])
            context._resources.enter_context(loading.pop_all())
            return context

    def __init__(self, builder, owners=None, ctx=None):
        self.builder = builder
        self.ctx = ctx
        self.owners = owners or builder.get_owners()
        self._resources = contextlib.ExitStack()

    def close(self) -> None:
        self._resources.close()

    def __enter__(self) -> 'BuildContext':
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def save(self):
        ctx = self.ctx or self.builder.ctx
        data = {
            'configure_errors': ctx.configure_errors,
            'tests': suite_storage.Suites.from_models(ctx.tests).serialized(),
            'stripped_tests': suite_storage.Suites.from_models(ctx.stripped_tests).serialized(),
            'make_files': ctx.make_files,
            'owners': self.owners,
            'graph': ctx.full_graph,
        }
        selection = getattr(ctx, 'last_failed_selection', None)
        if selection:
            data['last_failed_selection'] = selection
        return data


def is_local_build_with_tests(opts):
    return (
        not (os.environ.get('AUTOCHECK', False) or hasattr(opts, 'flags') and opts.flags.get('AUTOCHECK', False))
        and opts.run_tests
    )


def need_cache_test_statuses(opts):
    if opts.list_tests:
        return False
    if opts.cache_test_statuses is not None:
        return opts.cache_test_statuses
    return is_local_build_with_tests(opts)


def select_bazel_warming_results(graph, opts, dist_cache, writer=None):
    """Выбрать подходящие результаты без HEAD, при необходимости сохранив manifest."""
    from yalibrary.bazel_warming.manifest import Node, relative_output

    original_results = set(graph['result'])
    if getattr(opts, 'larry_addr', None) is not None:
        from yalibrary.store.bazel_store import bazel_store

        def fits(node: tp.Mapping[str, tp.Any]) -> bool:
            return bazel_store.fits_output_layout(node['outputs'], (node.get('kv') or {}).get('p'))

    else:
        fits = None if dist_cache is None else dist_cache.fits

    nodes = []
    if fits is not None:
        for node in graph['graph']:
            if fits(node) and is_dist_cache_suitable(node, original_results, opts):
                nodes.append(
                    Node(
                        uid=node['uid'],
                        outputs=tuple(relative_output(output) for output in node['outputs']),
                        cacheable=node.get('cache', True),
                    )
                )
    if writer is not None:
        writer.select(nodes)
    return [node.uid for node in nodes]


# XXX see YA-1354
def replace_dist_cache_results(graph, opts, dist_cache, app_ctx):
    if not dist_cache:
        return []

    orig_result = set(graph['result'])

    def suitable(node):
        return is_dist_cache_suitable(node=node, result=orig_result, opts=opts)

    def check(node):
        app_ctx.state.check_cancel_state()
        uid = node['uid']
        if dist_cache.fits(node) and suitable(node) and not dist_cache.has(uid):
            return uid
        return None

    result = set(core_async.par_map(check, graph['graph'], opts.dist_store_threads))
    result.discard(None)
    return list(sorted(result))


def get_module_type(node):
    return node.get('target_properties', {}).get('module_type')


def is_target_binary(node):
    is_binary = get_module_type(node) in ['bin', 'so']
    return is_binary and not node.get('host_platform')


def is_bundle(node):
    return get_module_type(node) == 'bundle'


def is_dist_cache_suitable(node, result, opts):
    if opts.dist_cache_evict_binaries and is_target_binary(node):
        return False

    if opts.dist_cache_evict_bundles and is_bundle(node):
        return False

    module_tag = node.get('target_properties', {}).get('module_tag', None)
    if module_tag in ('jar_runable', 'jar_runnable', 'jar_testable'):
        return False

    if opts.dist_cache_evict_test_runs and node.get('node-type') == const.NodeType.TEST:
        return False

    if get_module_type(node):
        return True

    # If all checks are passed - all result nodes are suitable
    if result is not None:
        return node['uid'] in result
    # If result node are not specified -
    return True


def is_shared_cache_candidate(node, opts):
    # Pilot observations must not inherit a remote store's upload policy.
    return getattr(opts, 'shared_cache', False) and node.get('cache', True) and not is_target_binary(node)


# Configure-time cache statistics without running the build
def compute_predictive_build_statistics(graph, dist_cache, opts, local_cache=None):
    """
    Compute configure-time executed/cached/avoided counts via BFS without running the build.

    Algorithm:
      - Start BFS from graph['result'] and traverse dependencies upward (deps).
      - If a node is suitable for remote cache (fits + is_dist_cache_suitable) and
        the artifact exists in remote cache (dist_cache.has(uid)), stop expanding
        at this node and count it as 'cached' frontier.
      - Otherwise count it as 'executed' and continue traversal to its dependencies.
      - Nodes never visited by BFS are 'avoided'.

    Definitions:
      - executed: nodes that would be built (not available in remote cache or not suitable for remote cache).
      - cached: nodes at the BFS frontier where traversal stops because remote cache has the artifact and it is suitable to use.
      - avoided: remaining nodes in the graph that are not needed to build requested results.

    Notes and limitations:
      - Remote (YT/Bazel) and local caches are considered for the frontier; dynamic (runtime) cache is ignored.
      - Suitability check applies to remote cache via is_dist_cache_suitable to reflect execution behavior;
        local cache check is direct (has(uid)).
      - The result is a plan-time estimate over graph nodes; it is conceptually aligned with print_cache_statistics().
    """
    nodes = graph.get('graph', []) or []
    if not nodes:
        return {
            'executed_tasks': 0,
            'cached_tasks': 0,
            'avoided_tasks': 0,
        }

    uid_to_node = {n.get('uid'): n for n in nodes if n.get('uid')}
    orig_results = set(graph.get('result', []) or [])
    queue = collections.deque(u for u in orig_results if u in uid_to_node)
    visited = set()
    executed = set()
    frontier_cached = set()

    def is_node_cached(node_uid, node):
        # Local cache: check presence directly
        if local_cache and local_cache.has(node_uid):
            return True

        # Remote cache: require suitability and presence
        if not dist_cache:
            return False
        if not dist_cache.fits(node):
            return False
        if not is_dist_cache_suitable(node=node, result=orig_results, opts=opts):
            return False
        return bool(dist_cache.has(node_uid))

    while queue:
        uid = queue.popleft()
        if uid in visited:
            continue
        node = uid_to_node.get(uid)
        if not node:
            continue

        visited.add(uid)

        if is_node_cached(uid, node):
            frontier_cached.add(uid)
            # Do not traverse into dependencies past a cached frontier node
            continue

        executed.add(uid)
        for dep in node.get('deps', []) or []:
            if dep in uid_to_node and dep not in visited:
                queue.append(dep)

    total_nodes = len(uid_to_node)
    avoided_count = total_nodes - len(visited)

    return {
        'executed_tasks': len(executed),
        'cached_tasks': len(frontier_cached),
        'avoided_tasks': avoided_count,
    }


# XXX see YA-1354
def replace_yt_results(graph, opts, dist_cache, *, evlog_writer: tp.Callable[..., None] | None = None):
    assert 'result' in graph

    if not dist_cache:
        return [], []

    new_results = []
    cached_results = []

    original_results = set(graph.get('result', []))
    fetch_like_nodes = set()

    def fetch_like(node):
        kv = node.get("kv", {})
        # JAVA_CONTRIB may overwrite the SB label when it generates a sources JAR.
        return (
            node.get("requirements", {}).get("network") == "full"
            or kv.get("p") == "SB"
            or kv.get("sandbox_fetch") == "yes"
        )

    def suitable(node):
        if opts.yt_replace_result_yt_upload_only:
            return any(out.endswith('.ydx.pb2.yt') for out in node.get('outputs', []))
        if opts.yt_replace_result_add_objects and any(
            out.endswith('.o') or out.endswith('.obj') for out in node.get('outputs', [])
        ):
            return True

        return is_dist_cache_suitable(node=node, result=original_results, opts=opts)

    first_pass = []
    for node in graph['graph']:
        uid = node.get('uid')

        if fetch_like(node):
            fetch_like_nodes.add(uid)

        if dist_cache.fits(node) and suitable(node):
            # (node, new_result)
            first_pass.append((node, not dist_cache.has(node.get('uid'))))

    # Another pass to filter out network intensive nodes.
    for node, new_result in first_pass:
        uid = node.get('uid')
        if not opts.yt_replace_result_yt_upload_only:
            if uid in fetch_like_nodes:
                continue
            deps = node.get('deps', [])
            # It is dependence on single fetch_from-like node.
            if len(deps) == 1 and deps[0] in fetch_like_nodes:
                continue

        if new_result:
            new_results.append(uid)
        else:
            cached_results.append(uid)

    if evlog_writer and dist_cache.tag() == 'YT':
        # Heater hit rate needs the final selection; prepare() probes the entire graph.
        evlog_writer(
            'result-selection',
            cached=len(cached_results),
            missing=len(new_results),
            graph_nodes=len(graph['graph']),
            candidates=len(first_pass),
        )

    return new_results, cached_results


def _distbuild_trace_context_from_json(trace_context_json):
    """Return a ``trace_context`` payload for DistBuild, or ``None`` if unset/unparsed/unsampled."""
    if not trace_context_json:
        return None
    try:
        carrier = json.loads(trace_context_json)
        traceparent = carrier['traceparent']
        __, trace_id, span_id, trace_flags = traceparent.split('-')
        if not int(trace_flags):
            return None
        return {
            'project': 'distbuild',
            'trace_id': trace_id,
            'span_id': span_id,
        }
    except Exception as exc:
        logger.warning(
            'Failed to load the provided trace context and propagate it to DistBuild.',
            exc_info=exc,
        )
        return None


def populate_graph_conf(graph_conf, opts):
    graph_conf['keepon'] = opts.continue_on_fail
    graph_conf.update(gp.gen_description())

    if opts.default_node_requirements:
        graph_conf['default_node_requirements'] = opts.default_node_requirements

    if not opts.use_distbuild:
        return

    if opts.distbuild_pool:
        graph_conf['pool'] = opts.distbuild_pool
    if opts.dist_priority:
        graph_conf['priority'] = opts.dist_priority
    elif opts.coordinators_filter:
        graph_conf['coordinator'] = opts.coordinators_filter
    if opts.cache_namespace:
        graph_conf['namespace'] = opts.cache_namespace
    if opts.build_execution_time:
        graph_conf['max_execution_time'] = opts.build_execution_time

    trace_context = _distbuild_trace_context_from_json(opts.trace_context_json)
    if trace_context is not None:
        graph_conf['trace_context'] = trace_context


class Context:
    RELEASED = {}  # sentinel to mark released full graph

    def is_shared_cache_candidate(self, node):
        return is_shared_cache_candidate(node.args, self.opts)

    def __init__(
        self,
        opts,
        app_ctx,
        graph=None,
        tests=None,
        stripped_tests=None,
        configure_errors=None,
        make_files=None,
        *,
        graph_output=None,
        last_failed_selection: dict[str, int] | None = None,
    ):
        with contextlib.ExitStack() as on_failure:
            self._initialize(
                opts=opts,
                app_ctx=app_ctx,
                graph=graph,
                tests=tests,
                stripped_tests=stripped_tests,
                configure_errors=configure_errors,
                make_files=make_files,
                graph_output=graph_output,
                last_failed_selection=last_failed_selection,
                on_failure=on_failure,
            )
            on_failure.pop_all()

    def _initialize(
        self,
        opts,
        app_ctx,
        graph,
        tests,
        stripped_tests,
        configure_errors,
        make_files,
        *,
        graph_output,
        last_failed_selection: dict[str, int] | None,
        on_failure: contextlib.ExitStack,
    ) -> None:
        self._timer = timer = exts.timer.Timer('context_creation')
        context_creation_stage = stager.start('context_creation')

        def finish_context_creation():
            context_creation_stage.finish()
            timer.show_step("context_creation finished")
            self.stage_times['context_creation'] = timer.full_duration()

        self.stage_times = {}
        graph_from_sources = graph is None and not opts.custom_json

        self._cache_factory = CacheFactory(opts)
        self.warming_manifest = self._cache_factory.warming_manifest
        self.larry_delivery_uids: set[str] | None = None
        self._full_graph = None

        self.opts = opts
        # Per-build selection metadata, including suites omitted before graph injection.
        self.last_failed_selection = {} if graph_from_sources else dict(last_failed_selection or {})
        opts._last_failed_suites = self.last_failed_selection
        self.cache_test_statuses = need_cache_test_statuses(opts)
        opts._collect_last_failed = self.cache_test_statuses

        def notify_locked():
            logger.info('Waiting for other build process to finish...')

        self.clear_cache_tray(opts)

        self.local_runner_ready = core_async.ProperEvent()

        self._lock = make_lock(opts, self.garbage_dir)

        self.clear_garbage(opts)

        other_build_notifier = core_async.CancellableTimer(notify_locked, 1.0)
        other_build_notifier.start(cancel_on=lambda: self.lock())
        on_failure.callback(self.unlock)

        self.threads = self.opts.build_threads

        self.create_output = self.opts.output_root is not None
        self.create_symlinks = getattr(self.opts, 'create_symlinks', True) and not windows.on_win()

        def get_suppression_conf():
            suppress_outputs = getattr(self.opts, 'suppress_outputs', [])
            default_suppress_outputs = getattr(self.opts, 'default_suppress_outputs', [])
            add_result = getattr(self.opts, 'add_result', [])
            # '.a' in suppress_outputs overrides '.specific.a' in add_result
            add_result = [i for i in add_result if not any([i.endswith(x) for x in suppress_outputs])]
            # '.a' in add_result overrides '.specific.a' in default_suppress_outputs
            default_suppress_outputs = [
                i for i in default_suppress_outputs if not any([i.endswith(x) for x in add_result])
            ]

            return {
                'add_result': add_result,
                'suppress_outputs': suppress_outputs,
                'default_suppress_outputs': default_suppress_outputs,
            }

        self.suppress_outputs_conf = get_suppression_conf()

        self.output_replacements = [(opts.oauth_token, "<YA-TOKEN>")] if opts.oauth_token else []

        dist_cache_future = self._cache_factory.start_dist_cache() if graph_output is None else None

        display = getattr(app_ctx, 'display', None)
        print_status = get_print_status_func(opts, display, logger)

        self.ymake_stats = YmakeTimeStatistic()
        self.configure_errors = {}
        # DiskGraph is a serialization source; consumers below eagerly use only
        # its already-filtered local graph, never the full node descriptions.
        disk_graph = None
        if graph is not None and not isinstance(graph, dict):
            from devtools.ya.build.disk_graph import DiskGraph

            if isinstance(graph, DiskGraph):
                disk_graph = graph
                graph = disk_graph.local_graph
        if (graph is not None or opts.custom_json) and tests is not None:
            if graph is None and opts.custom_json:
                with udopen(opts.custom_json, "rb") as custom_json_file:
                    graph = sjson.load(custom_json_file, intern_keys=True, intern_vals=True)
                    lg.finalize_graph(graph, opts)
            self.graph = graph
            self.tests = suite_storage.Suites.from_models(tests)
            self.stripped_tests = suite_storage.Suites()
            if stripped_tests is not None:
                self.stripped_tests = suite_storage.Suites.from_models(stripped_tests)
            self.configure_errors = load_configure_errors(configure_errors)
            self.make_files = make_files or []
        elif opts.custom_json is not None and opts.custom_json:
            with udopen(opts.custom_json, "rb") as custom_json_file:
                self.graph = sjson.load(custom_json_file, intern_keys=True, intern_vals=True)
                lg.finalize_graph(self.graph, opts)
            self.tests = suite_storage.Suites()
            self.stripped_tests = suite_storage.Suites()
            self.make_files = []
        else:
            output_options = {'graph_output': graph_output} if graph_output is not None else {}
            try:
                (
                    self.graph,
                    self.tests,
                    self.stripped_tests,
                    self.configure_errors,
                    self.make_files,
                ) = _build_graph_and_tests(self.opts, app_ctx, self.ymake_stats, **output_options)
            finally:
                # The configure stage is over whatever its outcome: close it before the build progress starts.
                finish_configure_progress(display)
            timer.show_step("graph_and_tests finished")

            if self.configure_errors and not opts.continue_on_fail:
                raise ConfigurationError()

        graph_exported = graph_output is not None and self.graph is None
        if not graph_exported:
            if graph_output is not None:
                dist_cache_future = self._cache_factory.start_dist_cache()
            self._populate_graph_fields()

        self.tests = suite_storage.Suites.from_models(self.tests)
        self.stripped_tests = suite_storage.Suites.from_models(self.stripped_tests)
        if self.cache_test_statuses and not graph_from_sources and last_failed_selection is None:
            # Old frozen contexts cannot prove that all selected platform variants
            # survived graph injection. Keep their history unknown rather than save
            # a partial success as a complete result.
            for ref in self.tests.refs():
                with self.tests.read(ref) as suite:
                    if not suite.is_skipped():
                        self.last_failed_selection[suite.get_state_hash()] = -1
        if graph_exported:
            finish_context_creation()
            return

        print_status("Configuring local and dist store caches")

        with stager.scope('configure-dist-store-cache'):
            self.dist_cache = make_dist_cache(
                dist_cache_future, self.opts, self.graph['graph'], heater_mode=not self.opts.yt_store_wt
            )
        with stager.scope('configure-local-cache'):
            self.cache = self._cache_factory.get_local_cache_instance(self.garbage_dir)
            if windows.on_win():
                self.cache.clear_tray()

        print_status("Configuration done. Preparing for execution")

        sandbox_run_test_uids = set(self.get_context().get('sandbox_run_test_result_uids', []))
        logger.debug("sandbox_run_test_uids: %s", sandbox_run_test_uids)

        # Save graph size before any strip operations for statistics
        self.total_nodes_before_strip = len(self.graph.get('graph', []))

        warming_probe_uid = self.graph['graph'][0]['uid'] if self.graph['graph'] else None
        if self.total_nodes_before_strip and yt_local_warming.requires_direct_yt_selection(opts):
            self.larry_yt_selection_profile = yt_local_warming.require_prepared_yt_selection(
                opts, self.dist_cache, self._cache_factory.warming_yt_profile, warming_probe_uid
            )
        warming_results = None
        if self.warming_manifest is not None or opts.bazel_remote_warming:
            warming_results = select_bazel_warming_results(self.graph, opts, self.dist_cache, self.warming_manifest)

        # XXX see YA-1354
        if opts.bazel_remote_warming:
            # Каждый выбранный модуль должен пройти восстановление, даже если
            # его потребитель уже есть в кеше. HEAD AC не подтверждает его CAS.
            if getattr(opts, 'larry_addr', None) is not None:
                self.larry_delivery_uids = set(self.graph['result'])
            self.graph['result'] = warming_results
            self.graph = lg.strip_graph(self.graph)
            results = set(self.graph['result'])
            self.tests = self.tests.select(lambda test: test.uid in results)
        elif opts.bazel_remote_store and opts.dist_cache_evict_cached:
            self.graph['result'] = replace_dist_cache_results(self.graph, opts, self.dist_cache, app_ctx)
            logger.debug("Strip graph due bazel_remote_store mode")
            self.graph = lg.strip_graph(self.graph)
            results = set(self.graph['result'])
            self.tests = self.tests.select(lambda test: test.uid in results)
        # XXX see YA-1354
        elif opts.yt_replace_result or opts.dist_cache_evict_cached:
            new_results, cached_results = replace_yt_results(
                self.graph,
                opts,
                self.dist_cache,
                evlog_writer=app_ctx.evlog.get_writer('yt_store') if getattr(app_ctx, 'evlog', None) else None,
            )
            self.graph['result'] = new_results
            logger.debug("Strip graph due yt_replace_result mode")
            self.graph = lg.strip_graph(self.graph)
            self.yt_cached_results = cached_results
            self.yt_not_cached_results = new_results
            results = set(self.graph['result'])
            self.tests = self.tests.select(lambda test: test.uid in results)

        elif opts.frepkage_target_uid:
            assert opts.frepkage_target_uid in graph['result'], (opts.frepkage_target_uid, graph['result'])
            logger.debug("Strip graph using %s uid as single result", opts.frepkage_target_uid)
            self.graph = lg.strip_graph(self.graph, result=[opts.frepkage_target_uid])
            self.tests = self.tests.select(lambda test: test.uid == opts.frepkage_target_uid)
            assert self.tests

        elif sandbox_run_test_uids:
            # XXX This is a place for further enhancement.
            # Prerequisites:
            #  - support all vcs
            #  - support branches
            #  - we can't get the graph without patch (to minimize uploading changes)
            #  - should take into account vcs untracked changes which might affect on test
            #  - local repository state might be heterogeneous (intentionally or not) - some parts of the repo might have different revisions, etc
            #  - can't apply patch over arcadia in the Sandbox task without information what inputs were removed or renamed
            #  - arbitrary build configurations specified by user
            # Current implementation pros:
            #  - all prerequisites are taken in to account
            #  - frepkage is fully hermetic and sandbox task doesn't need to setup arcadia repo - frepakge contains all required inputs
            #  - yt cache and local cache are reused
            #  - works in development mode with external inputs in graph (trunk ya-bin, --ymake-bin PATH, --test-tool-bin PATH)
            # Cons:
            #  - repkage contains all inputs from the graph, what can be excessive if there a lot of tests without ya:force_sandbox tag in the graph
            #    Their input data will also be uploaded, but will not be used.
            #    # TODO
            #      ymake/ya-bin should set proper inputs to the nodes which could be stripped.
            #      right now some nodes have not fully qualified inputs - this problem is masked and overlapped by the graph's 'inputs' section
            #  - doesn't support semidist mode (build arts on distbuild, run tests locally)
            #  - extremely huge input is a bottleneck
            # Notes:
            #  - currently doesn't support ATD (it's quite easy to fix, but we want people to use Sandbox instead of ATD)

            if self.opts.use_distbuild:
                raise devtools.ya.core.yarg.FlagNotSupportedException(
                    "--run-tagged-tests-on-sandbox option doesn't support --dist mode"
                )

            if self.threads or self.opts.force_create_frepkage:
                print_status('Preparing frozen repository package')

                def get_sandbox_graph(graph):
                    graph = lg.strip_graph(graph, result=sandbox_run_test_uids)
                    # strip_graph() returns graph's shallow copy - deepcopy 'conf' section to save original one
                    graph['conf'] = copy.deepcopy(graph['conf'])
                    del graph['conf']['context']['sandbox_run_test_result_uids']
                    return graph

                frepkage_file = frepkage.create_frepkage(
                    build_context=BuildContext(builder=None, owners={'dummy': None}, ctx=self).save(),
                    graph=get_sandbox_graph(self.graph),
                    arc_root=self.opts.arc_root,
                )

                if self.opts.force_create_frepkage:
                    if os.path.exists(self.opts.force_create_frepkage):
                        os.unlink(self.opts.force_create_frepkage)
                    # Copy only valid and fully generated frepkage
                    exts.fs.hardlink_or_copy(frepkage_file, self.opts.force_create_frepkage)
            else:
                # Don't waste time preparing frepkage if -j0 is requested
                frepkage_file = 'frepkage_was_not_generated_due_-j0'

            from devtools.ya.test import test_node

            # All tests have same global resources
            with self.tests.read(next(self.tests.refs())) as suite:
                test_global_resources = dict(suite.global_resources)

            # Move frepkage uploading to the separate node in the graph to avoid a bottleneck
            upload_node, upload_res_info_filename = test_node.create_upload_frepkage_node(
                frepkage_file, test_global_resources, self.opts
            )
            self.graph['graph'].append(upload_node)
            # Create node to populate token to the vault which will be used in the task to access YT build cache
            # to speed up Sandbox task created by sandbox_run_test node
            populate_node = test_node.create_populate_token_to_sandbox_vault_node(test_global_resources, self.opts)
            self.graph['graph'].append(populate_node)

            # Replace ya:force_sandbox tagged result test nodes with sandbox_run_test node
            test_map = self.tests.by_uid()
            nodes_map = {node['uid']: node for node in self.graph['graph']}
            for uid in sandbox_run_test_uids:
                node = nodes_map[uid]
                with self.tests.edit(test_map[uid]) as suite:
                    new_node = test_node.create_sandbox_run_test_node(
                        node,
                        suite,
                        nodes_map,
                        frepkage_res_info=upload_res_info_filename,
                        deps=[upload_node['uid'], populate_node['uid']],
                        opts=self.opts,
                    )
                node.clear()
                node.update(new_node)

            # Update graph size for statistics after adding nodes
            self.total_nodes_before_strip = len(self.graph.get('graph', []))

            # Strip dangling test nodes (such can be appeared if FORK_*TEST or --tests-retries were specified)
            self.graph = lg.strip_graph(self.graph)

            timer.show_step("sandbox_run_test_processing finished")

        if getattr(opts, 'yt_local_max_nodes_per_core', 0):
            selection = yt_local_warming.select_execution(
                self.graph,
                opts,
                self.cache,
                self.dist_cache,
                full_graph=graph_from_sources and disk_graph is None,
                tests=bool(self.tests or opts.run_tests),
                host=configuration.execution_host_platform(opts),
            )
            # Keep the already configured commands and UIDs; only change their executor.
            if opts.use_distbuild and selection['mode'] == 'local':
                self.threads = selection['cores']
            opts.use_distbuild = selection['mode'] == 'distbuild'
            logger.info('YT warmup execution selection: %s', selection)
            if getattr(app_ctx, 'evlog', None):
                app_ctx.evlog.get_writer('yt_store')('execution-selection', **selection)

        self.larry_warming_plan = yt_local_warming.select_local_larry(
            opts=opts,
            cache=self.dist_cache,
            profile=getattr(self._cache_factory, 'warming_yt_profile', None),
            probe_uid=warming_probe_uid,
            build_threads=self.threads,
            read_password=self._cache_factory._read_bazel_password,
            read_token=lambda: get_yt_token(opts),
            initially_present=len(getattr(self, 'yt_cached_results', ())),
        )
        if self.larry_warming_plan is not None:
            opts.larry_addr = self.larry_warming_plan.address

        # We assume that graph won't be modified after this point. Lite graph should be same as full one -- but lite!

        if self.opts.stat_only_report_file:
            self._dump_predictive_build_statistics()

        if self.opts.use_distbuild:
            if disk_graph is not None:
                self._full_graph = disk_graph
            else:
                self._full_graph = self.graph
                # Saving a context uses the full graph. The projection feeds
                # execution and command inspection.
                if getattr(opts, 'save_context_to', None) is None or opts.show_command:
                    self.graph = lg.build_lite_graph(self.graph)

        self._dump_graph_diagnostics()
        self.node_index = GraphNodeIndex(self.graph['graph'])
        self.reversed_index = ReverseIndex(self.graph['graph'])

        if opts.show_command:
            self.threads = 0

            for flt in self.opts.show_command:
                for node, full_match in lg.filter_nodes_by_output(self.graph, flt, warn=True):
                    print(
                        json.dumps(
                            node, sort_keys=True, indent=4, separators=(',', ': '), default=ccgraph.graph_json_default
                        )
                    )
            timer.show_step("show_command finished")

        self._dump_graph_if_needed()

        self.runner = make_runner()

        if opts.cache_stat:
            self.cache.analyze(app_ctx.display)
            timer.show_step("cache_stat finished")

        self.output_result = result_store.ResultStore(self.output_dir) if self.create_output else None
        self.symlink_result = (
            result_store.SymlinkResultStore(self.symres_dir, getattr(self.opts, 'symlink_root', None) or self.src_dir)
            if self.create_symlinks
            else None
        )

        # XXX: Legacy (DEVTOOLS-1128)
        self.install_result = result_store.LegacyInstallResultStore(opts.install_dir) if opts.install_dir else None
        self.bin_result = (
            result_store.LegacyInstallResultStore(opts.generate_bin_dir) if opts.generate_bin_dir else None
        )
        self.lib_result = (
            result_store.LegacyInstallResultStore(opts.generate_lib_dir) if opts.generate_lib_dir else None
        )

        # XXX: Legacy (DEVTOOLS-1128) + build_root_set cleanup
        if (
            opts.run_tests <= 0
            and self.threads > 0
            and not opts.keep_temps
            and not self.output_result
            and not self.symlink_result
            and not self.install_result
            and not self.bin_result
            and not self.lib_result
        ):
            logger.warning(
                'Persistent storage for results is not specified. '
                + 'Remove --no-src-links option (*nix systems) and/or use -o/--output option, see details in help.'
            )

        finish_context_creation()

    def get_context(self):
        return self.graph.get('conf', {}).get('context', {})

    def lock(self):
        self._lock.acquire()

    def unlock(self):
        self._lock.release()

    def clear_cache_tray(self, opts):
        if _advanced_lock_available(opts):
            from portalocker import LockException

            try:
                with make_lock(opts, self.garbage_dir, write_lock=True, non_blocking=True):
                    self.cache = self._cache_factory.get_local_cache_instance(self.garbage_dir)
                    if hasattr(self.cache, 'clear_tray'):
                        self.cache.clear_tray()
            except LockException:
                pass

    def clear_garbage(self, opts):
        if not self.opts.do_clear:
            return
        # Do not remove lock file while locked
        assert self._lock
        with make_lock(opts, self.garbage_dir, write_lock=True):
            for filename in os.listdir(self.garbage_dir):
                if filename == self.lock_name:
                    continue
                exts.fs.remove_tree_safe(os.path.join(self.garbage_dir, filename))

    @property
    def full_graph(self):
        assert self._full_graph is not Context.RELEASED, "full_graph is requested after release"
        if self._full_graph is None:
            return self.graph
        else:
            return self._full_graph

    def release_full_graph(self):
        assert (
            self._full_graph is not Context.RELEASED and self._full_graph is not None
        ), "releasing an uninitialized or already released graph"
        result = self._full_graph
        self._full_graph = Context.RELEASED
        return result

    @property
    def abs_targets(self):
        return self.opts.abs_targets or [os.getcwd()]

    @property
    def garbage_dir(self):
        return self.opts.bld_dir

    @property
    def conf_dir(self):
        return os.path.join(self.garbage_dir, 'conf')

    @property
    def src_dir(self):
        return self.opts.arc_root

    @property
    def shallow_dir(self):
        return core_config.shallow_root()

    @property
    def output_dir(self):
        return self.opts.output_root

    @property
    def symres_dir(self):
        return os.path.join(self.garbage_dir, 'symres')

    @property
    def res_dir(self):
        return core_config.tool_root(toolscache_version(self.opts))

    @property
    def lock_name(self):
        return '.lock'

    @property
    def lock_file(self):
        return os.path.join(self.garbage_dir, self.lock_name)

    def _populate_graph_fields(self):
        if self.graph is not None:
            populate_graph_conf(self.graph['conf'], self.opts)

    def _dump_graph_diagnostics(self):
        if app_config.in_house:
            import yalibrary.diagnostics as diag

            if diag.is_active():
                import json as std_json

                def json_default(value):
                    # Adapt one container at a time, without copying the whole
                    # graph. ujson instead treats compact mappings as key arrays.
                    if isinstance(value, sjson.CompactMap):
                        return dict(value.items())
                    if isinstance(value, sjson.CompactList):
                        return list(value)
                    return ccgraph.graph_json_default(value)

                graph = self.graph
                if graph is not None and getattr(self, '_full_graph', None) is graph:
                    graph = lg.build_lite_graph(graph)
                diag.save(
                    'ya-make-full-graph',
                    graph=std_json.dumps(graph, sort_keys=True, indent=4, default=json_default),
                )
                self._timer.show_step("full graph is dumped")

    def _dump_graph_if_needed(self):
        if not self.opts.dump_graph:
            return

        options = dict(sort_keys=True, indent=4, default=str)
        if getattr(self.opts, 'native_graph_view', False):
            # exts.yjson forwards default only through its standard encoder.
            options.update(cls=json.JSONEncoder, default=ccgraph.graph_json_default)

        if self.opts.dump_graph_file:
            graph_path = self.opts.dump_graph_file
            if not self.opts.dump_graph_ignore_savefail:
                # Keep the existing open() contract, including links, devices and file metadata.
                with open(graph_path, 'w') as gf:
                    json.dump(self.full_graph, gf, **options)
            else:
                try:
                    # Optional dumps use atomic publication only for ordinary, unaliased files.
                    _optional_graph_dump_mode(graph_path)
                    with tempfile.TemporaryDirectory(
                        prefix='.graph.', dir=os.path.dirname(os.path.abspath(graph_path))
                    ) as graph_dir:
                        temp_path = os.path.join(graph_dir, 'graph.json')
                        with open(temp_path, 'w') as gf:
                            json.dump(self.full_graph, gf, **options)
                        # Another writer may have published a new destination while we serialized.
                        graph_mode = _optional_graph_dump_mode(graph_path)
                        if graph_mode is not None:
                            os.chmod(temp_path, graph_mode)
                        exts.fs.replace_file(temp_path, graph_path)
                except OSError as error:
                    logger.warning('Optional build graph dump failed: %s: %s', graph_path, error)
        else:
            stdout = self.opts.stdout or sys.stdout
            json.dump(self.full_graph, stdout, **options)
            stdout.flush()

        self._timer.show_step("dump_graph finished")

    def _dump_predictive_build_statistics(self):
        logger.warning(
            "--stat-only is an experimental configure-time statistics mode. Results are predictive; "
            "dynamic uid-based cache is not considered; local+remote caches are. Use at your own risk."
        )

        # Compute configure-time executed/cached/avoided via remote cache frontier
        plan_stats = compute_predictive_build_statistics(self.graph, self.dist_cache, self.opts, local_cache=self.cache)

        stat_record = {
            'targets': getattr(self.opts, 'rel_targets', None) or getattr(self.opts, 'abs_targets', None) or [],
            'all_run_tasks': self.total_nodes_before_strip,
            'executed_tasks': plan_stats.get('executed_tasks', 0),
            'cached_tasks': plan_stats.get('cached_tasks', 0),
            'avoided_tasks': plan_stats.get('avoided_tasks', 0),
        }

        stat_file_path = os.path.abspath(self.opts.stat_only_report_file)
        with open(stat_file_path, 'a') as f:
            f.write(json.dumps(stat_record, sort_keys=True) + '\n')

        logger.info("Build plan statistics written to: {}".format(stat_file_path))

        self.threads = 0
        self._timer.show_step("dump_predictive_build_statistics finished")


def extension(f):
    p = f.rfind('.')

    if p > 0:
        return f[p + 1 :]


def get_deps(targets, graph, build_result, dest_dir):
    if len(targets) > 1:
        logger.warning('Don\'t know which deps to dump. Candidates are %s', ', '.join(targets))
        return

    import devtools.ya.jbuild.gen.base as base
    import devtools.ya.jbuild.gen.actions.funcs as funcs

    result = frozenset(graph['result'])
    target = targets[0]

    for node in graph['graph']:
        if 'get-deps' in node.get('java_tags', []) and node['uid'] in result:
            assert node['uid'] in build_result.ok_nodes

            for out, res in zip(node['outputs'], build_result.ok_nodes[node['uid']]):
                this_target = base.relativize(os.path.dirname(os.path.dirname(out)))

                if target is None:
                    target = this_target

                elif this_target != target:
                    continue

                if 'artifact' in res:
                    jar_with_deps = res['artifact']

                elif 'symlink' in res:
                    jar_with_deps = res['symlink']

                else:
                    raise Exception('Build result for {} is invalid: {}'.format(out, str(res)))

                unpack_to = os.path.join(dest_dir, os.path.basename(os.path.dirname(jar_with_deps)))

                exts.fs.ensure_removed(unpack_to)
                exts.fs.create_dirs(unpack_to)
                funcs.jarx(jar_with_deps, unpack_to)()

    if target is not None:
        logger.info('Successfully dumped deps of %s: %s', target, dest_dir)


class YaMake:
    def __init__(
        self,
        opts,
        app_ctx,
        graph=None,
        tests=None,
        stripped_tests=None,
        configure_errors=None,
        make_files=None,
        *,
        graph_output=None,
        last_failed_selection: dict[str, int] | None = None,
    ):
        self.opts = opts
        if getattr(opts, 'pgo_user_path', None):
            setattr(opts, 'pgo_path', merge_pgo_profiles(opts.pgo_user_path))
        self.app_ctx = app_ctx
        self._owners = None
        self._make_files = None
        self.raw_build_result = None
        self._structured = getattr(app_ctx.display, 'structured', False)
        self._structured_test_list = self._structured and getattr(opts, 'list_tests', False)
        if self._structured_test_list and not opts.list_tests_output_file:
            # The list node writes the structured list there; go turns it into `tests` events.
            opts.list_tests_output_file = os.path.join(tempfile.mkdtemp(prefix='yatestlist'), 'test_list.jsonl')
        self.build_root = None
        self.misc_build_info_dir = None
        self.arc_root = None
        self._setup(opts)
        self._validate_opts()
        self.ctx = Context(
            self.opts,
            app_ctx=app_ctx,
            graph=graph,
            tests=tests,
            stripped_tests=stripped_tests,
            configure_errors=configure_errors,
            make_files=make_files,
            graph_output=graph_output,
            last_failed_selection=last_failed_selection,
        )
        if self._structured_test_list and self.ctx.graph:
            self._hide_test_list_output()
        self._post_clean_setup(opts)
        self.build_result = br.BuildResult({}, {}, {})
        self.exit_code = 0
        self._build_results_listener = pr.CompositeResultsListener()
        self._test_results: pr.TestResultsListener
        self._output_root = None
        self._reports_generator = None
        self._report_sinks = []
        self._reports_closed = False

    def _setup(self, opts):
        self.opts = opts
        self.arc_root = opts.arc_root
        self._setup_environment()

    def _post_clean_setup(self, opts):
        self.misc_build_info_dir = getattr(opts, 'misc_build_info_dir', None) or tempfile.mkdtemp(
            prefix='ya-misc-build-info-dir'
        )
        exts.fs.create_dirs(self.misc_build_info_dir)

    def _setup_build_root(self, build_root):
        assert build_root, "Expected not empty build_root value"
        self.build_root = os.path.abspath(build_root)
        exts.fs.create_dirs(self.build_root)

    def _generate_report(self):
        logger.debug("Generating results report")
        build_report.generate_results_report(self, suites_prepared=self._test_results.results_prepared)
        build_report.generate_empty_tests_result_report(self)

    def _dump_json(self, filename, content):
        with open(os.path.join(self.misc_build_info_dir, filename), 'w') as fp:
            json.dump(content, fp=fp, indent=4, sort_keys=True)

    def get_owners(self):
        if self._owners is None:
            owners = {}
            for entry in self.ctx.make_files:
                if 'OWNERS' in entry and 'PATH' in entry:
                    logins, groups = ow.make_logins_and_groups(entry['OWNERS'].split())
                    path = entry['PATH']
                    if path == '$S' or path.startswith('$S/'):
                        path = path[3:]
                    ow.add_owner(owners, path, logins, groups)
            self._owners = owners
        return self._owners

    @func.lazy_property
    def expected_build_targets(self):
        gen_build_targets_result = build_facade.gen_build_targets(
            build_root=self.opts.custom_build_directory,
            build_type=self.opts.build_type,
            build_targets=self.opts.abs_targets,
            debug_options=self.opts.debug_options,
            flags=self.opts.flags,
            ymake_bin=self.opts.ymake_bin,
        )
        if gen_build_targets_result.exit_code != 0:
            cp.profile_value('gen_build_targets_exit_code', gen_build_targets_result.exit_code)
            raise ConfigurationError(
                'Unable to get build targets names. Ymake says {}'.format(gen_build_targets_result.stderr.strip())
            )

        return gen_build_targets_result.stdout.split()

    def get_make_files(self):
        if self._make_files is None:
            make_files = set()
            for entry in self.ctx.make_files:
                if 'PATH' in entry:
                    make_files.add(entry['PATH'].replace('$S/', ''))
            self._make_files = make_files
        return self._make_files

    def add_owner(self, path, logins, groups):
        ow.add_owner(self.get_owners(), path, logins, groups)

    def _setup_compact_for_gc(self):
        if not self.opts.strip_cache:
            return
        if not hasattr(self.ctx.cache, 'compact'):
            return

        if hasattr(self.ctx.cache, 'set_max_age'):
            self.ctx.cache.set_max_age(time.time())
        else:
            setattr(self.ctx.opts, 'new_store_ttl', 0)
            setattr(self.ctx.opts, 'cache_size', 0)

    def _strip_cache(self, threads):
        if not self.opts.strip_cache:
            return

        if hasattr(self.ctx.cache, 'compact'):
            if threads == 0:
                for node in self.ctx.graph.get('graph', []):
                    self.ctx.cache.has(node['uid'])  # touch uid

                self.ctx.cache.compact(
                    getattr(self.ctx.opts, 'new_store_ttl'), getattr(self.ctx.opts, 'cache_size'), self.app_ctx.state
                )
        else:
            node_uids = {node['uid'] for node in self.ctx.graph.get('graph', [])}
            self.ctx.cache.strip(lambda info: info.uid in node_uids)

        tc_force_gc(getattr(self.ctx.opts, 'cache_size'))

    def _setup_environment(self):
        os.environ['PORT_SYNC_PATH'] = os.path.join(self.opts.bld_dir, 'port_sync_dir')
        if (
            getattr(self.opts, "multiplex_ssh", False)
            and getattr(self.opts, "checkout", False)
            and not windows.on_win()
        ):
            # https://stackoverflow.com/questions/34829600/why-is-the-maximal-path-length-allowed-for-unix-sockets-on-linux-108
            dirname = None
            candidates = [lambda: self.opts.bld_dir, lambda: tempfile.mkdtemp(prefix='yatmp')]
            for get_name in candidates:
                name = get_name()
                if len(name) < 70:
                    dirname = name
                    break
            if dirname:
                control_path = os.path.join(dirname, 'ymux_%p_%r')
                logger.debug(
                    "SSH multiplexing is enabled: control path: %s (%s)",
                    control_path,
                    os.path.exists(os.path.dirname(control_path)),
                )
                multiplex_opts = '-o ControlMaster=auto -o ControlPersist=3s -o ControlPath={}'.format(control_path)

                svn_ssh = os.environ.get('SVN_SSH')
                if not svn_ssh:
                    if not self.arc_root:
                        logger.debug("SSH multiplexing is disabled: no arcadia root specified")
                        return

                    from urllib.parse import urlparse
                    import yalibrary.svn

                    svn_env = os.environ.copy()
                    svn_env['LC_ALL'] = 'C'
                    with tmp.environment(svn_env):
                        try:
                            root_info = yalibrary.svn.svn_info(self.arc_root)
                        except yalibrary.svn.SvnRuntimeError as e:
                            if "is not a working copy" in e.stderr:
                                logger.debug(
                                    "SSH multiplexing is disabled: %s is not an svn working copy", self.arc_root
                                )
                                return
                            raise
                    svn_ssh = urlparse(root_info['url']).scheme.split('+')[-1]

                os.environ['SVN_SSH'] = "{} {}".format(svn_ssh, multiplex_opts)
                logger.debug("SVN_SSH=%s", os.environ['SVN_SSH'])
            else:
                logger.debug(
                    "SSH multiplexing is disabled: because none of the candidates meets the requirements (%s)",
                    candidates,
                )

    def _setup_repo_state(self):
        source_root = self.ctx.src_dir
        for s in self.ctx.tests:
            if s.is_skipped():
                continue
            test_project_path = getattr(s, "project_path", None)
            if test_project_path is None:
                continue
            test_results = os.path.join(source_root, test_project_path, "test-results")
            if os.path.islink(test_results):
                logger.debug("test-results link found: %s", test_results)
                os.unlink(test_results)

    def _setup_reports(self):
        test_results_path = self._get_results_root()
        if getattr(self.app_ctx, 'evlog', None) is not None:
            self._build_results_listener.add(pr.FailedNodeListener(self.app_ctx.evlog))
        if self._structured:
            self._build_results_listener.add(
                pr.NodeFailureListener(self.app_ctx.display, self.opts, self.ctx.node_index, self.ctx.reversed_index)
            )

        if self.opts.json_line_report_file is None and self.opts.build_results_report_file is None:
            self._test_results = self._create_test_results_listener(test_results_path)
            self._build_results_listener.add(self._test_results)
            return

        results_dir = self.opts.misc_build_info_dir or self.opts.testenv_report_dir or tempfile.mkdtemp()
        self._output_root = self.opts.output_root or tempfile.mkdtemp()

        tests = (
            self.ctx.tests.select(lambda test: test.is_skipped())
            if self.opts.report_skipped_suites_only
            else self.ctx.tests
        )
        report_list = self._create_report_sinks()
        self._report_sinks = report_list

        self._reports_generator = ar.ReportGenerator(
            self.opts,
            self.distbuild_graph,
            self.targets,
            suite_storage.metadata(tests),
            self.get_make_files(),
            results_dir,
            self._output_root,
            report_list,
        )
        self._test_results = self._create_test_results_listener(test_results_path, self._reports_generator)
        self._build_results_listener.add(self._test_results)
        self._build_results_listener.add(
            pr.BuildResultsListener(
                self.ctx.graph,
                self._reports_generator,
                test_results_path,
                self.opts,
                self.ctx.node_index,
                self.ctx.reversed_index,
            )
        )
        if self.opts.use_distbuild and 'slot_time' in bs.get_statistics(self.opts):
            self._build_results_listener.add(pr.SlotListener(self.opts.statistics_out_dir))

        if not self.opts.report_skipped_suites_only:
            self._reports_generator.add_configure_results(self.ctx.configure_errors)

        if self.opts.report_skipped_suites or self.opts.report_skipped_suites_only:
            self._reports_generator.add_tests_results(
                self.ctx.stripped_tests, build_errors=None, node_build_errors_links=[]
            )

        if len(tests) == 0 and (not self.opts.report_skipped_suites and not self.opts.report_skipped_suites_only):
            self._reports_generator.finish_style_report()
            self._reports_generator.finish_tests_report()

        self._reports_generator.finish_configure_report()

    def _create_report_sinks(self) -> list:
        # Full JSON reports create their own accumulator in prepare_results().
        # Live reporting only owns the explicitly requested streaming sinks.
        reports = []
        if self.opts.json_line_report_file:
            reports.append(results_report.JsonLineReport(self.opts.json_line_report_file))
        return reports

    def _create_test_results_listener(
        self, results_root: str | None, generator: ar.ReportGenerator | None = None
    ) -> pr.TestResultsListener:
        # Keep implementation selection here so a streaming CI listener can
        # replace the resident listener without adding mode checks at EOF/exit.
        streaming = bool(
            self.opts.print_test_console_report
            or self.opts.json_line_report_file is not None
            or self.opts.build_results_report_file is not None
        )
        context = pr.TestReportContext(
            self._output_root,
            self.ctx.stripped_tests if self.opts.report_skipped_suites or self.opts.report_skipped_suites_only else (),
            self.opts.report_skipped_suites_only,
            self.opts.list_tests,
        )
        return pr.TestNodeListener(
            self.ctx.tests, results_root, generator, stream_results=streaming, report_context=context
        )

    def _calc_exit_code(self):
        # Configuration errors result in an exit with error code 8
        # Test execution errors result in an exit with error code 10
        # If both errors are present (mode -k / --keep-going), the system exits with exit code 8
        # in order to separate standard test execution errors from test errors associated with configuration errors.
        # TODO remove ignore_configure_errors check when YA-1456 is done
        if not self.opts.ignore_configure_errors and self.ctx.configure_errors:
            return self.exit_code or devtools.ya.core.error.ExitCodes.CONFIGURE_ERROR

        if self.exit_code:
            return self.exit_code

        if self.ctx.threads:
            # XXX Don't try to inspect test statuses in listing mode.
            # Listing mode uses different test's info data channel and doesn't set proper test status
            if self.opts.run_tests and not self.opts.list_tests:
                summary = self._test_results.summary()
                if summary.suite_count:
                    return self.exit_code or summary.exit_code(self.opts.test_fail_exit_code)
                else:
                    # TODO Remove --no-tests-is-error option and fail with NO_TESTS_COLLECTED exit code by default. For more info see YA-1087
                    # Return a special exit code if tests were requested, but no tests were run.
                    if self.opts.no_tests_is_error:
                        return self.exit_code or devtools.ya.core.error.ExitCodes.NO_TESTS_COLLECTED

        return self.exit_code

    def _hide_test_list_output(self):
        # type: () -> None
        """Mark the list node so that no view echoes its human list: the stream gets `tests` events instead."""
        from devtools.ya.test import test_node

        for node in self.ctx.graph['graph']:
            kv = node.get('kv', {})
            if kv.get('p') == test_node.LIST_NODE_KIND:
                kv['hide_out'] = True

    def _emit_test_list(self):
        # type: () -> None
        """Publish the structured test list written by the list node as one `tests` event per suite."""
        path = self.opts.list_tests_output_file
        if not path or not os.path.exists(path):
            logger.debug("Test list file %s is missing, nothing to publish", path)
            return
        with open(path) as afile:
            for line in afile:
                if line.strip():
                    self.app_ctx.display.emit_event(test_list_event(json.loads(line)))

    def _test_console_report(self):
        suites = self.ctx.tests + self.ctx.stripped_tests

        broken_deps = False
        if self.exit_code:
            # Build is failed - search for broken deps for tests
            broken_deps = self.set_skipped_status_for_broken_suites(suites)

        test_results_console_printer.print_tests_results_to_console(self.opts, self.app_ctx.display, suites)
        # Information about the error in the suite may be too high and not visible - dump explicit message after the report
        if broken_deps and not self._structured:
            self.app_ctx.display.emit_message("[[alt3]]SOME TESTS DIDN'T RUN DUE TO BUILD ERRORS[[rst]]")

    def _get_results_root(self):
        results_root = test_tools.get_results_root(self.opts)
        return results_root and results_root.replace("$(SOURCE_ROOT)", self.ctx.src_dir)

    def _finish_reports(self):
        logger.debug('Build is finished, process results')
        if self._reports_generator is not None:
            if not self.opts.report_skipped_suites_only:
                self._reports_generator.add_build_results(self.build_result)
            self._reports_generator.finish_build_report()
        self._build_results_listener.on_build_finished(self.build_result)
        if self._reports_generator is not None:
            self._reports_generator.finish_tests_report()
            self._reports_generator.finish_style_report()
        self._close_reports()
        logger.debug("Build results listener statistics: %s", self._build_results_listener.stat)

    def _close_reports(self) -> None:
        try:
            self._build_results_listener.close()
        finally:
            # Workers must stop before their writer closes, including after a
            # failed setup or EOF. Closing never synthesizes missing results.
            if not self._reports_closed:
                self._reports_closed = True
                if self._reports_generator is not None:
                    self._reports_generator.finish()
                else:
                    with contextlib.ExitStack() as cleanup:
                        for report in self._report_sinks:
                            cleanup.callback(report.finish)

    def go(self):
        self._setup_build_root(self.opts.bld_root)
        with contextlib.ExitStack() as cleanup:
            cleanup.callback(self._close_reports)
            self._setup_reports()
            return self._run_build()

    def _run_build(self):
        self._setup_compact_for_gc()

        if not self.ctx.threads:
            with stager.scope('finalize-reports'):
                self._finish_reports()
                self._generate_report()

            self._strip_cache(self.ctx.threads)
            self.ctx.cache.flush()
            release_all_data()

            return self._calc_exit_code()

        if windows.on_win() and self.opts.create_symlinks and not self.opts.output_root:
            logger.warning(
                "Symlinks for the outputs are disabled on Windows. Use -o/--output option to explicitly specify the directory for the outputs"
            )

        try:
            result_analyzer = None  # using for --stat
            if self.opts.report_skipped_suites_only:
                self.exit_code = 0
            else:
                if self.ctx.graph and len(self.ctx.graph['graph']) == 0:
                    warming_manifest = getattr(self.ctx, 'warming_manifest', None)
                    if warming_manifest is not None and getattr(self.opts, 'larry_addr', None) is not None:
                        warming_manifest.record_empty_larry_graph()
                    # HEATER needs the bypass receipt; selecting again could change the route.
                    if getattr(self.app_ctx, 'evlog', None):
                        threads = self.opts.build_threads
                        cores = min(threads, self.opts.yt_local_cores or threads)
                        per_core = self.opts.yt_local_max_nodes_per_core
                        self.app_ctx.evlog.get_writer('yt_store')(
                            'execution-selection',
                            schema_version=1,
                            mode='distbuild' if self.opts.use_distbuild else 'local',
                            reason='nothing-to-build',
                            graph_nodes=0,
                            result_nodes=len(self.ctx.graph['result']),
                            build_threads=threads,
                            cores=cores,
                            nodes_per_core=per_core,
                            max_nodes=per_core * cores,
                            executable_nodes=0,
                            local_cached_nodes=0,
                            yt_cached_nodes=0,
                            depth=0,
                            max_layer_width=0,
                        )
                    (
                        res,
                        err,
                        err_links,
                        tasks_metrics,
                        self.exit_code,
                        node_status_map,
                        exit_code_map,
                        result_analyzer,
                        execution_log,
                    ) = ({}, {}, {}, {}, 0, {}, {}, None, {})
                else:
                    (
                        res,
                        err,
                        err_links,
                        tasks_metrics,
                        self.exit_code,
                        node_status_map,
                        exit_code_map,
                        result_analyzer,
                        execution_log,
                    ) = self._dispatch_build(self._build_results_listener)
                (
                    errors,
                    errors_links,
                    failed_deps,
                    node_build_errors,
                    node_build_errors_links,
                ) = br.make_build_errors_by_project(self.ctx.graph['graph'], err, err_links or {})
                build_metrics = st.make_targets_metrics(self.ctx.graph['graph'], tasks_metrics, execution_log)
                self.build_result = br.BuildResult(
                    errors,
                    failed_deps,
                    node_build_errors,
                    res,
                    build_metrics,
                    errors_links,
                    node_build_errors_links,
                    node_status_map,
                    exit_code_map,
                )

                if self.ctx.cache_test_statuses:
                    with stager.scope('cache_test_statuses'):
                        last_failed.cache_test_statuses(
                            res=res,
                            tests=self.ctx.tests,
                            garbage_dir=self.ctx.garbage_dir,
                            last_failed_tests=self.opts.last_failed_tests and not self.opts.tests_filters,
                            selection_state=self.ctx.last_failed_selection,
                        )

            if self.opts.print_test_console_report:
                self._test_console_report()
            if self._structured_test_list:
                self._emit_test_list()
            if result_analyzer is not None:
                result_analyzer()

            with stager.scope('finalize-reports'):
                self._finish_reports()
                self._generate_report()

            self.exit_code = self._calc_exit_code()

            if not self._structured:
                # The structured stream reports the outcome in its `finished` event.
                self.app_ctx.display.emit_message(self._calc_msg(self.exit_code))

            if self.ctx.create_symlinks:
                self._setup_repo_state()
                self.ctx.symlink_result.commit()

            if self.ctx.opts.get_deps and self.exit_code == 0:
                get_deps(self.ctx.opts.rel_targets, self.ctx.graph, self.build_result, self.ctx.opts.get_deps)

            if self.opts.dump_raw_results and self.opts.output_root:
                self._dump_raw_build_results(self.opts.output_root)

            if (
                hasattr(self.ctx, 'yt_cached_results')
                and hasattr(self.ctx, 'yt_not_cached_results')
                and self.opts.output_root
            ):
                self._dump_yt_cache_nodes_by_status(self.opts.output_root)

            self._strip_cache(self.ctx.threads)

            return self.exit_code
        finally:
            try:
                if client := getattr(self, '_larry_client', None):
                    client.close()
            except Exception:
                logger.warning('Failed to release Larry result resources', exc_info=True)
            finally:
                self.ctx.cache.flush()
            release_all_data()
            post_local_cache_report()
            self.ctx.unlock()

    def _calc_msg(self, exit_code):
        if self.opts.output_style == status_view.plain.STYLE:
            if exit_code or self.opts.show_final_ok:
                return status_view.plain.final_message(exit_code)
            return ''
        if exit_code == devtools.ya.core.error.ExitCodes.NO_TESTS_COLLECTED:
            return "[[bad]]Failed - No tests collected[[rst]]"
        elif exit_code:
            return '[[bad]]Failed[[rst]]'
        elif self.opts.show_final_ok:
            return '[[good]]Ok[[rst]]'
        return ''  # clear stderr

    def _validate_opts(self):
        if sys.platform == 'darwin' and self.opts.larry_addr is not None and self.opts.sandboxing:
            self.app_ctx.display.emit_message(
                '[[warn]]Warning: Larry source sandboxing on macOS may not work correctly (YMAKE-2422).[[rst]]'
            )
        if self.opts.build_results_report_file and not self.opts.output_root:
            raise devtools.ya.core.yarg.FlagNotSupportedException(
                "--build-results-report must be used with not empty --output"
            )
        if self.opts.junit_path and not self.opts.output_root:
            raise devtools.ya.core.yarg.FlagNotSupportedException("--junit must be used with not empty --output")
        # Use os.path.commonpath when YA-71 is done (`import six` - keywords for simplifying the search for technical debt)
        if self.opts.output_root:
            abs_output = os.path.normpath(os.path.abspath(self.opts.output_root))
            abs_root = os.path.normpath(os.path.abspath(self.arc_root))
            if exts.fs.commonpath([abs_root, abs_output]).startswith(abs_root):
                self.app_ctx.display.emit_message(
                    '[[warn]]Output root is subdirectory of Arcadia root, this may cause non-idempotent build[[rst]]'
                )

    def _dispatch_build(self, callback):
        event = {}
        try:
            result = self._execute_build(callback, event)
            event['outcome'] = 'succeeded' if result[4] == 0 else 'failed'
            return result
        except (KeyboardInterrupt, Cancelled):
            event['outcome'] = 'cancelled'
            raise
        finally:
            if 'executor' in event:
                event.setdefault('outcome', 'error')
                try:
                    # Heaters consume evlog without depending on Snowden delivery or reporting filters.
                    self.app_ctx.dump_debug[ReportTypes.BUILD_RUNNER] = event.copy()
                    telemetry.report(ReportTypes.BUILD_RUNNER, event)
                except Exception:
                    logger.debug('Cannot report build runner', exc_info=True)

    def _execute_build(self, callback, event):
        with stager.scope('dispatch_build'):
            # The graph may have switched a small YT warmup from DistBuild to the local runner.
            prioritize_linking = getattr(self.opts, 'prioritize_linking', False)
            if self.opts.use_distbuild:
                if prioritize_linking:
                    raise devtools.ya.core.yarg.FlagNotSupportedException(
                        '--prioritize-linking is not supported with distributed builds'
                    )
                event.update(executor='classic', mode='distbuild')
                return self._build_distbs(callback)
            if prioritize_linking and self.opts.larry_addr is not None:
                raise devtools.ya.core.yarg.FlagNotSupportedException(
                    '--prioritize-linking is not supported with Larry'
                )

            from devtools.ya.core import gsid
            from yalibrary.recipe_context import recipe_build_context

            manager = (
                self.app_ctx.recipe_manager_client if getattr(self.opts, 'use_persistent_recipes', False) else None
            )
            with recipe_build_context(manager, gsid.uid()) as recipe_context:
                if self.opts.larry_addr is not None:
                    requested_address = self.opts.larry_addr
                    if requested_address == 'local:':
                        mode = 'managed_service'
                    elif requested_address.startswith(('sync:', 'grpc-sync:')):
                        mode = 'sync'
                    else:
                        mode = 'external_service'
                    event.update(executor='larry', mode=mode, accepted=False, failure_stage='setup')
                    try:
                        import devtools.ya.build.build_opts.larry as larry_options
                        from devtools.ya.build.larry_client import DiagnosticOptions, FailureOutput, LarryClient
                        from devtools.ya.build.larry_client.cache_options import from_build_options
                        from yalibrary.runner import called_by_agent
                        from devtools.ya.build.larry_client.build_variables import collect_build_variables
                        from devtools.ya.build import larry_client
                        from devtools.ya.build.larry_client import release_info
                        from devtools.ya.build.larry_service import diagnostics as debug_report
                        from devtools.ya.build.larry_service import release as service_release
                        from devtools.ya_make.libs.larry_client.py import TRANSPORT_VERSION
                    except ImportError:
                        raise devtools.ya.core.yarg.FlagNotSupportedException("--larry-runner is not supported")

                    managed_channel = larry_options.ManagedChannel(self.opts.larry_managed_channel)
                    client_date = release_info.get_release_date()
                    # Capture the entire Larry setup: path resolution, credentials
                    # and option preparation can fail before an adapter exists.
                    with debug_report.capture(
                        self.app_ctx.dump_debug,
                        self.opts.larry_requested_addr or self.opts.larry_addr,
                        selected_address=self.opts.larry_addr,
                        managed_channel=managed_channel,
                        transport_version=TRANSPORT_VERSION,
                        client_release_date=client_date.isoformat() if client_date is not None else None,
                        suppressions=self.app_ctx.hide_token,
                    ) as report:
                        if self.opts.larry_requested_addr == 'local:':
                            report.update(execution_mode='sync', selection_reason='windows')
                            logger.info('Larry execution selection: local: -> sync: (Windows)')
                            if getattr(self.app_ctx, 'evlog', None):
                                self.app_ctx.evlog.get_writer('larry')(
                                    'execution-selection', requested='local', actual='sync', reason='windows'
                                )
                        address = requested_address
                        if requested_address == larry_options.SYNC_ADDRESS:
                            try:
                                executable = service_release.resolve_sync_executable(tool_resolver=tools.tool)
                                address = f'sync:{executable}'
                            except Exception:
                                report['error_stage'] = 'resolve_sync_executable'
                                raise
                        client_address = managed_channel.client_address(address)
                        service_recovery = None
                        if self.opts.larry_addr == 'local:':
                            from devtools.ya.build.larry_service import configuration, recovery, credentials, paths

                            service_paths = paths.default_service_paths()
                            debug_report.attach_service(
                                self.app_ctx.dump_debug,
                                report,
                                service_paths.root,
                                suppressions=self.app_ctx.hide_token,
                            )
                            if sys.platform.startswith('linux') or sys.platform == 'darwin':
                                # gRPC carries the caller's YT profile even when reusing a beta service.
                                if self.opts.yt_store and not larry_options.is_grpc_address(client_address):
                                    credentials.prepare_credentials(
                                        service_paths, self.opts, token_resolver=get_yt_token
                                    )
                            try:
                                cache = configuration.cache_options_from_build_options(self.opts)
                            except ValueError as error:
                                raise devtools.ya.core.yarg.ArgsValidatingException(str(error)) from None
                            service_recovery = recovery.ServiceRecovery(
                                service_paths,
                                channel=managed_channel,
                                proactive_update_interval=self.opts.larry_proactive_update_interval,
                                client_date=release_info.get_release_date,
                                cache=cache,
                            )
                        sandbox_token = self.app_ctx.fetcher_params[2] or ''
                        diagnostics = DiagnosticOptions.from_build_options(self.opts)
                        yt_selection_profile = getattr(self.ctx, 'larry_yt_selection_profile', None)
                        from devtools.libs.limits.python import limits

                        client_address = managed_channel.client_address(address)
                        nice_increment, check_pinned_nice = larry_client.command_nice_options(self.opts, client_address)
                        client = LarryClient(
                            callback,
                            self.ctx.graph,
                            self.ctx.src_dir,
                            callback_requires_files=(
                                callback.requires_result_files() if isinstance(callback, pr.ResultsListener) else True
                            ),
                            service_recovery=service_recovery,
                            managed_channel=managed_channel,
                            debug_store=self.app_ctx.dump_debug,
                            debug_report=report,
                            debug_suppressions=self.app_ctx.hide_token,
                            display=self.app_ctx.display,
                            output_replacements=self.ctx.output_replacements,
                            sandbox_token=sandbox_token,
                            cache_layers=(
                                self.ctx.larry_warming_plan.cache_layers
                                if getattr(self.ctx, 'larry_warming_plan', None) is not None
                                else from_build_options(
                                    self.opts,
                                    CacheFactory._read_bazel_password,
                                    address=client_address,
                                    read_yt_token=lambda: (
                                        yt_selection_profile.token
                                        if yt_selection_profile is not None
                                        else get_yt_token(self.opts)
                                    ),
                                )
                            ),
                            warming_report_path=getattr(self.opts, 'yt_local_warming_report', None),
                            warming_initially_present=(
                                self.ctx.larry_warming_plan.initially_present
                                if getattr(self.ctx, 'larry_warming_plan', None) is not None
                                else 0
                            ),
                            result_context=self.ctx,
                            build_variables=collect_build_variables(
                                self.ctx, self.app_ctx, recipe_context=recipe_context
                            ),
                            environment_whitelist=self.opts.larry_environment_whitelist,
                            test_environment_whitelist=self.opts.larry_test_environment_whitelist,
                            build_directory=self.opts.requested_build_directory,
                            nice_increment=nice_increment,
                            check_pinned_nice=check_pinned_nice,
                            keep_build_roots=self.opts.keep_temps,
                            private_net_ns=self.opts.private_net_ns,
                            enforce_output_size=self.opts.limit_build_root_size,
                            max_output_size=limits.get_max_result_size() if self.opts.limit_build_root_size else 0,
                            build_threads=self.ctx.threads,
                            build_cache_policy='ignore' if self.opts.clear_build else 'use',
                            test_threads=getattr(self.opts, 'test_threads', 0),
                            link_threads=(
                                self.opts.link_threads if getattr(self.opts, 'link_threads_explicit', False) else None
                            ),
                            diagnostics=diagnostics,
                            view_options={
                                'style': getattr(self.opts, 'output_style', None),
                                'extra_progress': getattr(self.opts, 'ext_progress', False),
                                'use_roman_numerals': getattr(self.opts, 'use_roman_numerals', False),
                            },
                            failure_output=(
                                FailureOutput.DIAGNOSTIC if called_by_agent(self.app_ctx) else FailureOutput.COMMAND
                            ),
                        )
                        # Reports and test status processing consume build_root
                        # after dispatch returns. Finalization owns its lifetime.
                        self._larry_client = client
                        del event['failure_stage']
                        try:
                            result = client.build(address)
                        finally:
                            event.update(client.runner_report)
                    result_analyzer = (
                        self._make_local_result_analyzer(result[8], result[1], cache_usage=client.cache_usage)
                        if diagnostics.timings != 'off'
                        else functools.partial(bs.report_cache_usage, client.cache_usage)
                    )
                    return result[:7] + (result_analyzer, result[8])
                else:
                    event.update(executor='classic', mode='local')
                    return self._build_local(callback, recipe_context=recipe_context)

    def _build_distbs(self, callback):
        from devtools.ya.yalibrary.yandex.distbuild import distbs

        display = self.app_ctx.display

        patterns = ptrn.Patterns()
        patterns['SOURCE_ROOT'] = exts.path2.normpath(self.ctx.src_dir)

        if self.opts.ymake_bin and any(
            [self.opts.make_context_on_distbuild, self.opts.make_context_on_distbuild_only, self.opts.make_context_only]
        ):
            raise devtools.ya.core.yarg.FlagNotSupportedException(
                "Context generation on distbuild with specified ymake binary is not supported yet"
            )

        if not self.opts.download_artifacts:
            logger.warning(
                'Distributed build does not download build and testing artifacts by default. '
                + 'Use -E/--download-artifacts option, see details in help.'
            )

        def upload_resources_to_sandbox():
            for resource in self.ctx.graph.get('conf', {}).get('resources', []):
                if resource.get('resource', '').startswith("file:"):
                    import yalibrary.upload.uploader as uploader

                    logger.debug('Uploading resource ' + resource['resource'])
                    resource['resource'] = 'sbr:' + str(
                        uploader.do(paths=[os.path.abspath(resource['resource'][len("file:") :])], ttl=1)
                    )
                    logger.debug('Uploaded to ' + resource['resource'])

        def upload_repository_package():
            import devtools.ya.build.source_package as sp

            self.app_ctx.display.emit_status('Start to pack and upload inputs package')
            inputs_map = self.ctx.graph['inputs']
            for node in self.ctx.graph['graph']:
                node_inputs = {i: None for i in node['inputs']}
                inputs_map = lg.union_inputs(inputs_map, node_inputs)
            repository_package = sp.pack_and_upload(self.opts, inputs_map, self.opts.arc_root)
            self.ctx.graph['conf']['repos'] = gp.make_tared_repositories_config(repository_package)

        def run_db():
            ready = None
            try:
                upload_resources_to_sandbox()

                if self.opts.repository_type == distbs_consts.DistbuildRepoType.TARED:
                    upload_repository_package()

                if self.opts.dump_distbuild_graph:
                    with zcopen(self.opts.dump_distbuild_graph) as graph_file:
                        sjson.dump(self.ctx.full_graph, graph_file)

                def activate_callback(res=None, build_stage=None):
                    try:
                        for x in res or []:
                            self.ctx.task_context.dispatch_uid(x['uid'], x)
                            if callback:
                                callback(x)
                        if build_stage and callback:
                            callback(build_stage=build_stage)
                    except Exception as e:
                        logger.debug(
                            "Failed to activate: %s, exception %s",
                            ([x['uid'] for x in res] if res else build_stage),
                            str(e),
                        )
                        raise

                logger.debug("Waiting local executor to prepare")
                ready = self.ctx.local_runner_ready.wait()
                logger.debug("Local executor status: %s", str(ready))
                if ready:
                    logger.debug("Starting distbuild")
                    res = distbs.run_dist_build(
                        self.ctx.release_full_graph(),
                        self.ctx.opts,
                        display,
                        activate_callback,
                        output_replacements=self.ctx.output_replacements,
                        evlog=getattr(self.app_ctx, 'evlog', None),
                        patterns=patterns,
                        node_index=self.ctx.node_index,
                    )
                else:
                    logger.debug("Exit from local runner by exception. No local executor, hence no distbuild started")
                    res = collections.defaultdict(list)

                if self.opts.dump_distbuild_result:
                    with open(self.opts.dump_distbuild_result, 'wb') as result_file:
                        sjson.dump(res, result_file)

                return res

            finally:
                if ready is None:
                    ready = self.ctx.local_runner_ready.wait()
                # Even if 'not ready', local executor may be partially initialized.
                if hasattr(self.ctx, 'task_context'):
                    logger.debug("Cleanup local executor: dispatch_all tasks, ready=%s", ready)
                    self.ctx.task_context.dispatch_all()
                else:
                    # ready should be False here
                    logger.debug("Local executor malfunction: task_context is not prepared, ready=%s", ready)

        def extract_exit_code_or_status(db_result):
            errors = list(db_result.get('failed_results', {}).get('reasons', {}).values())
            for x in errors:
                logger.debug("Failed result: %s", json.dumps(x, sort_keys=True))
            return max(max(item['exit_code'], item['status'] != 0) for item in errors) if errors else 0

        def extract_tasks_metrics(db_result):
            return db_result.get('tasks_metrics', {})

        def extract_build_errors(db_result):
            extract_build_errors_stage = stager.start('extract_build_errors')

            import exts.asyncthread

            def fetch_one(kv, mds_read_account=self.opts.mds_read_account):
                u, desc = kv
                stderr, links = distbs.extract_stderr(
                    desc, mds_read_account, download_stderr=self.opts.download_failed_nodes_stderr
                )
                return (
                    (u, patterns.fix(six.ensure_str(stderr))),
                    (u, links),
                    (u, desc['status']),
                    (u, desc.get('exit_code', 0)),
                )

            net_threads = self.ctx.opts.yt_store_threads + self.ctx.opts.dist_store_threads
            default_download_thread_count = self.ctx.threads + net_threads
            download_thread_count = self.opts.stderr_download_thread_count or default_download_thread_count
            logger.debug(
                "Default download thread count is %i (%i + %i), actual is %i",
                default_download_thread_count,
                self.ctx.threads,
                net_threads,
                download_thread_count,
            )

            failed_items = list(db_result.get('failed_results', {}).get('reasons', {}).items())

            fetch_results = tuple(zip(*exts.asyncthread.par_map(fetch_one, failed_items, download_thread_count)))

            stderr_pairs, links_pairs, status_pairs, exit_code_map = fetch_results or ([], [], [], [])

            extract_build_errors_stage.finish()
            return dict(stderr_pairs), dict(links_pairs), dict(status_pairs), dict(exit_code_map)

        run_db_async = core_async.future(run_db, daemon=False)

        try:
            res, err, exit_code, local_execution_log, _ = self.ctx.runner(
                self.ctx, self.app_ctx, callback, output_replacements=self.ctx.output_replacements
            )
        except BaseException:
            # Keep the runner error: a download failure may require an infrastructure retry.
            run_db_async(wrapped=True)
            raise
        else:
            distbs_result = run_db_async()

        result_analyzer = self._make_distbuild_result_analyzer(distbs_result, local_execution_log)
        build_errors, build_errors_links, status_map, exit_code_map = extract_build_errors(distbs_result)
        return (
            res,
            build_errors,
            build_errors_links,
            extract_tasks_metrics(distbs_result),
            extract_exit_code_or_status(distbs_result),
            status_map,
            exit_code_map,
            result_analyzer,
            local_execution_log,
        )

    def _make_distbuild_result_analyzer(self, distbs_result, local_execution_log):
        def result_analyzer():
            statistics = bs.get_statistics(self.opts)
            graph = self.distbuild_graph.get_graph() if bs.requires_graph_statistics(statistics) else self.ctx.graph
            return bs.analyze_distbuild_result(
                distbs_result,
                graph,
                self.opts.statistics_out_dir,
                self.opts,
                get_task_stats() if 'disk_usage' in statistics else None,
                local_result=local_execution_log,
                ctx_stages=self.ctx.stage_times,
                ymake_stats=self.ctx.ymake_stats,
            )

        return result_analyzer

    def _make_local_result_analyzer(self, execution_log, errors, *, cache_usage=None):
        def result_analyzer():
            statistics = bs.get_statistics(self.opts)
            return bs.analyze_local_result(
                execution_log,
                self.ctx.graph,
                self.opts.statistics_out_dir,
                self.opts,
                set(errors.keys()),
                get_task_stats() if 'disk_usage' in statistics else None,
                ctx_stages=self.ctx.stage_times,
                ymake_stats=self.ctx.ymake_stats,
                cache_usage=cache_usage,
            )

        return result_analyzer

    def _build_local(self, callback, recipe_context=None):
        res, errors, exit_code, execution_log, exit_code_map = self.ctx.runner(
            self.ctx,
            self.app_ctx,
            callback,
            output_replacements=self.ctx.output_replacements,
            recipe_context=recipe_context,
        )

        result_analyzer = self._make_local_result_analyzer(execution_log, errors)

        if not self.opts.random_build_root:
            latest_path = os.path.join(self.opts.bld_dir, 'latest')
            if os.path.islink(latest_path):
                exts.fs.remove_file(latest_path)
            if not os.path.exists(latest_path):
                exts.fs.symlink(self.opts.bld_root, latest_path)

        return (
            res,
            errors,
            None,
            st.make_task_metrics(execution_log),
            exit_code,
            {},
            exit_code_map,
            result_analyzer,
            execution_log,
        )

    @property
    def targets(self):
        return self.distbuild_graph.get_targets()

    @func.lazy_property
    def distbuild_graph(self):
        return bp.DistbuildGraph(self.ctx.graph)

    def _dump_raw_build_results(self, dest):
        try:
            fd = {str(k): v for k, v in self.build_result.failed_deps.items()}
            self._dump_json(os.path.join(dest, 'failed_dependants.json'), fd)
            self._dump_json(os.path.join(dest, 'configure_errors.json'), self.ctx.configure_errors)
            self._dump_json(os.path.join(dest, 'ok_nodes.json'), self.build_result.ok_nodes)
            self._dump_json(os.path.join(dest, 'targets.json'), self.targets)
            be = {str(k): v for k, v in self.build_result.build_errors.items()}
            self._dump_json(os.path.join(dest, 'build_errors.json'), be)
        except Exception:
            logging.exception("Error while dumping raw results")

    def _dump_yt_cache_nodes_by_status(self, dest):
        for name in ('yt_cached_results', 'yt_not_cached_results'):
            with open(os.path.join(dest, name + '.txt'), 'w') as f:
                f.write('\n'.join(getattr(self.ctx, name, [])))

    def set_skipped_status_for_broken_suites(self, suites):
        broken_deps = False
        for suite in suites:
            if not suite._errors and not suite.tests:
                suite.add_suite_error("[[bad]]skipped due to a failed build[[warn]]", const.Status.SKIPPED)
                broken_deps = True
        return broken_deps


def run_build_with_warming_manifest(builder: YaMake) -> int:
    """Save final PUT outcomes after runner teardown, keeping interrupted runs incomplete."""
    try:
        exit_code = builder.go()
        warming_manifest = getattr(builder.ctx, 'warming_manifest', None)
        if warming_manifest is not None:
            warming_manifest.finish(exit_code)
        return exit_code
    except BaseException:
        try:
            warming_manifest = getattr(builder.ctx, 'warming_manifest', None)
            if warming_manifest is not None:
                warming_manifest.checkpoint()
        except Exception:
            logger.warning('Failed to save interrupted Bazel warming manifest', exc_info=True)
        raise


def merge_pgo_profiles(profiles):
    logger.info('Will try to merge pgo profiles. It can take some time.')

    all_profiles = [g for profile in profiles for g in glob.glob(profile)]
    if not all_profiles:
        raise EmptyProfilesListException('PGO profiles not found')

    if len(all_profiles) == 1:
        with open(all_profiles[0], 'rb') as f:
            if f.read(8) == b'\xfflprofi\x81':
                return all_profiles[0]
    hashes = [hashing.fast_filehash(fname) for fname in all_profiles]
    output = ''
    for h in sorted(hashes):
        output = hashing.fast_hash(output + h)
    output = 'merged.' + output + '.profdata'
    if not os.path.exists(output):
        subprocess.check_call([str(tools.tool('llvm-profdata')), 'merge', '-output', output] + all_profiles)
    logger.info('pgo merged profile name is %s', os.path.abspath(output))
    return output
