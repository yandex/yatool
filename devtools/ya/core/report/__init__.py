import collections
import os
import sys
import logging
import platform

import six

from library.python import func
from library.python import strings
from devtools.ya.core import config
from devtools.ya.core import report_common
from devtools.ya.core.report_common import (  # noqa
    default_namespace,
    get_distribution,
    ReportEncoder,
    system_info,
)

logger = logging.getLogger(__name__)
SUPPRESSIONS = []  # type: list[str]


class ReportTypes(object):
    ALL = 'all'  # <<< reserved for use in reports filter
    EXECUTION = 'execution'
    TOOL_EXECUTION = 'tool_execution'
    TOOL_REGISTRY_INSTALL = 'tool_registry_install'
    RUN_YMAKE = 'run_ymake'
    FAILURE = 'failure'
    TIMEIT = 'timeit'
    LOCAL_YMAKE = 'local_ymake'
    HANDLER = 'handler'
    DIAGNOSTICS = 'diagnostics'
    WTF_ERRORS = 'wtf_errors'
    PROFILE_BY_TYPE = 'profile_by_type'
    PLATFORMS = 'platforms'
    VCS_INFO = 'vcs_info'
    FAST_VCS_INFO_JSON = 'fast_vcs_info_json'
    FULL_VCS_INFO_JSON = 'full_vcs_info_json'
    PARAMETERS = 'parameters'
    YT_CACHE_ERROR = 'yt_cache_error'
    BUILD_RUNNER = 'build_runner'
    LARRY_SERVICE_RECOVERY = 'larry_service_recovery'
    GRAPH_STATISTICS = 'graph_statistics'
    LARRY_PROACTIVE_UPDATE = 'larry_proactive_update'
    DISTBUILD = 'distbuild'
    YA_METRICS = 'ya_metrics'
    YT_CACHE_METRICS = 'yt_cache_metrics'
    UNIVERSAL_FETCHER = 'universal_fetcher'
    BUILD_ERRORS = 'build_errors'
    BUILD_ERRORS_COUNT = 'build_errors_count'
    RECIPES_USAGE = 'recipes_usage'
    FINISH = 'finish'
    CONTROL_TRANSFER = 'control_transfer'
    HOST_HEALTH = 'host_health'
    PACKAGE_STATS = 'package_stats'
    CALLER_INFO = 'caller_info'


@func.lazy
def compact_system_info():
    return platform.system() + ' ' + platform.machine()


def set_suppression_filter(suppressions):
    global SUPPRESSIONS
    SUPPRESSIONS = suppressions


class CompositeTelemetry:
    def __init__(self, backends=None):
        self._backends = backends or {}
        self._report_events = set()
        self._events_store = collections.defaultdict(list)

    @property
    def no_backends(self):
        return len(self._backends) == 0

    def iter_backends(self):
        for name in self._backends:
            yield (name, self.get_backend_module(name))

    def get_backend_module(self, name):
        entry = self._backends.get(name)
        if hasattr(entry, '__call__'):
            entry = self._backends[name] = entry()
        return entry

    def is_reporting(self, key):
        # type: (str) -> bool
        return not self.no_backends and (ReportTypes.ALL in self._report_events or key in self._report_events)

    def report(self, key, value, namespace=default_namespace(), urgent=False):
        if self.no_backends:
            return
        svalue = report_common.sanitize_value(value, SUPPRESSIONS)

        if ReportTypes.ALL not in self._report_events and key not in self._report_events:
            logger.debug('Report_disabled %s: %s', key, svalue)  # log record for using in tests
            return

        self._events_store[key].append(svalue)

        logger.debug('Report%s %s: %s', ' urgent' if urgent else '', key, svalue)
        for telemetry_name, telemetry in self.iter_backends():
            telemetry.push(report_common.create_event(key, svalue, namespace), urgent=urgent)
        logger.debug('Reporting done')

    def init_reporter(self, shard='report', suppressions=None, report_events=None, snowden_mode='embedded'):
        global SUPPRESSIONS
        if suppressions:
            SUPPRESSIONS = suppressions

        if self.no_backends:
            return

        if not report_events:
            self._report_events = set()
            logger.debug(
                "Skip init reporter shard=%s events=%s (no enabled reports)",
                shard,
                repr(self._report_events),
            )
            return

        self._report_events = report_events
        logger.debug(
            "Init reporter shard=%s events=%s snowden_mode=%s",
            shard,
            repr(self._report_events),
            snowden_mode,
        )

        for telemetry_name, telemetry in self.iter_backends():
            logger.debug("Initialize telemetry backend `%s`", telemetry_name)
            if telemetry_name == 'snowden':
                # Always use the versioned snowden_dir() so that both embedded
                # and standalone modes, as well as the ya-tool C++ fast-path,
                # share the same storage location
                store_dir = telemetry.snowden_dir()
            else:
                store_dir = os.path.join(config.misc_root(), telemetry_name)
            telemetry.init(store_dir, shard, mode=snowden_mode)
            logger.debug("Telemetry backend `%s` initialized (mode=%s)", telemetry_name, snowden_mode)

    def stop_reporter(self):
        if self.no_backends or not self._report_events:
            return

        for telemetry_name, telemetry in self.iter_backends():
            telemetry.stop()

    def request(self, tail, data, backend='snowden'):
        telemetry = self.get_backend_module(backend)
        if telemetry:
            return telemetry.request(tail, data)
        return "{}"

    def compose(self, *event_keys):
        res = {}
        for key in event_keys:
            if key in self._events_store:
                res[key] = self._events_store[key]

        return res


def mine_env_vars():
    def match(var):
        if var.startswith('YA_'):
            return True
        if var in ['TOOLCHAIN', 'CC', 'CXX', 'USER']:
            return True
        return False

    return dict((k, v) for k, v in six.iteritems(os.environ) if match(k))


def mine_cmd_args():
    return [strings.to_unicode(arg, strings.guess_default_encoding()) for arg in sys.argv]


def gen_reporter():
    import app_config

    backends = {}

    if app_config.in_house:

        def load_snowden():
            from yalibrary import snowden

            # TODO: Make this class, not module, for typing
            return snowden

        backends['snowden'] = load_snowden

    return CompositeTelemetry(backends)


telemetry = gen_reporter()
