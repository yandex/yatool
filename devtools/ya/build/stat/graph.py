# cython: profile=True

import contextlib
import enum
import io
import itertools
import logging
import os
import sys
import tempfile
import typing as tp
from collections import defaultdict
from collections.abc import Iterator, Iterable, Generator
from dataclasses import dataclass, field

from devtools.ya.build.stat import larry_origins
from yalibrary.fetcher import http_client
from devtools.ya.yalibrary.runner.diagnostics import result_source as result_sources
from yalibrary.status_view.helpers import format_paths
from devtools.ya.build.graph_description import GraphNodeUid, GraphNode, DictGraph

logger = logging.getLogger(__name__)

LOCAL_HOST = 'local'


_WorkerId = int
_Hostname = str
_PrepareType = str
_Time = float
_OptionalTime = tp.Optional[_Time]
_TimeElapsed = _OptionalTime


# This is abstract task without linkage to machine, just as in json graph
class AbstractTask:
    __slots__ = ("uid", "meta", "status", "_description", "depends_on", "result_source")

    class Status(enum.StrEnum):
        OK = 'OK'
        FAILED = 'FAILED'

    def __init__(self, uid: GraphNodeUid, description: str | None, meta: GraphNode):
        self.uid = uid
        self.result_source = None
        self.meta = meta
        self.status = AbstractTask.Status.OK
        self._description = description
        self.depends_on: list[GraphNodeUid] = meta.get('deps', [])

    @property
    def description(self) -> str | None:
        # Description is used only for tasks which end up in reports,
        # so it's computed lazily to avoid formatting every graph node.
        # format_paths always returns a non-empty string, so None means "not computed yet"
        if self._description is None and self.meta:
            self._description = format_paths(self.meta['inputs'], self.meta['outputs'], self.meta.get('kv', {}))
        return self._description

    @classmethod
    def from_node(cls, node: GraphNode) -> tp.Self:
        return cls(node['uid'], None, node)

    @classmethod
    def from_uid(cls, uid: GraphNodeUid) -> tp.Self:
        return cls(uid, None, {})


class BaseTask:
    __slots__ = (
        'uid',
        'host',
        'end_time',
        'start_time',
        'depends_on_ref',
        'from_cache',
        'critical',
        'critical_time',
        'calculating_in_progress',
        'longest_path_dep',
    )

    def __init__(self, uid: GraphNodeUid, host: _Hostname) -> None:
        self.uid = uid
        self.host = host

        # the time resource became available
        self.end_time: _OptionalTime = None
        self.start_time: _OptionalTime = None

        # graph connection
        self.depends_on_ref: list[tp.Self] = []
        self.from_cache: bool = False

        # the graph traverse needed stuff
        self.critical: bool = False
        self.critical_time: _TimeElapsed = None
        self.calculating_in_progress: bool = False
        self.longest_path_dep: tp.Self | None = None

    def get_type(self) -> str:
        return 'UNKNOWN'

    def get_dependencies(self) -> 'list[tp.Self]':
        return self.depends_on_ref

    def get_time_elapsed(self) -> _TimeElapsed:
        if (self.start_time is None) or (self.end_time is None):
            return None
        return self.end_time - self.start_time

    def name(self) -> str:
        return self.uid

    def get_type_color(self) -> str:
        raise NotImplementedError(self.__class__.__name__)

    def __repr__(self):
        return self.name()


# Todo: use @property
class RunTask(BaseTask):
    __slots__ = (
        'abstract',
        'dynamically_resolved_cache',
        'cache_origin',
        'detailed_timings',
        'failures',
        'total_time',
        'count',
    )

    def __init__(self, uid: GraphNodeUid, abstract_task: AbstractTask, host: _Hostname = LOCAL_HOST) -> None:
        super().__init__(uid, host)
        self.abstract = abstract_task
        self.dynamically_resolved_cache = False
        self.cache_origin = None
        self.detailed_timings = None
        self.failures = None
        self.total_time = False
        self.count: int | None = None

    def as_json(self):
        tags = self.abstract.meta.get('tags')
        if tags is not None and not isinstance(tags, list):
            tags = list(tags)
        return {
            'type': self.get_type(cached_mark=True),
            'elapsed': self.get_time_elapsed(),
            'start_ts': self.start_time,
            'end_ts': self.end_time,
            'text': self.abstract.description,
            'platform': self.abstract.meta.get('platform'),
            'tags': tags,
            'host': self.host,
            'uid': self.uid,
        }

    def tags(self) -> 'list[str]':
        tags = [self.uid]
        tags += self.abstract.meta.get('tags', [])
        if self.host != LOCAL_HOST:
            tags.append(self.host)
        return tags

    def name(self) -> str:
        elapsed = '[{} ms] '.format(self.get_time_elapsed()) if self.get_time_elapsed() else ''
        result = '[{}] [{}]: {} '.format(
            self.get_type(cached_mark=True), ' '.join(self.tags()), self.abstract.description
        )
        return elapsed + result

    def get_type(self, cached_mark=False) -> str:
        result = 'UNKNOWN'
        if 'kv' in self.abstract.meta and 'p' in self.abstract.meta['kv']:
            result = self.abstract.meta['kv']['p']
        if cached_mark and self.from_cache:
            result += '-CACHED'
        if self.dynamically_resolved_cache:
            result += '-DYN_UID_CACHE'

        return result

    def get_type_color(self) -> str:
        if 'kv' not in self.abstract.meta or 'pc' not in self.abstract.meta['kv']:
            return 'red'
        else:
            return self.abstract.meta['kv']['pc']

    def get_colored_name(self) -> str:
        return '[[[c:{}]]{}[[rst]]] [{}]: {}'.format(
            self.get_type_color(),
            self.get_type(cached_mark=True),
            ' '.join(self.tags()),
            self.abstract.description,
        )

    def is_test(self) -> bool:
        return self.abstract.meta.get('kv', {}).get('run_test_node', False)


class PrepareTask(BaseTask):
    __slots__ = (
        'prepare_type',
        'description',
        'user_type',
        'detailed_timings',
        'failures',
        'total_time',
        'count',
        'download_time_ms',
        'size',
        'transport',
    )

    def __init__(self, prepare_type: _PrepareType, host: _Hostname) -> None:
        super().__init__(prepare_type, host)
        self.prepare_type = prepare_type
        self.description: str | None = None
        self.user_type: str | None = None
        self.detailed_timings = None
        self.failures = None
        self.total_time = False
        self.count: int | None = None
        self.download_time_ms: float | None = None
        self.size: int | None = None
        self.transport: str | None = None

    def as_json(self):
        return {
            'elapsed': self.get_time_elapsed(),
            'start_ts': self.start_time,
            'end_ts': self.end_time,
            'type': self.get_type(),
            'host': self.host,
        }

    def name(self) -> str:
        elapsed = '[{} ms] '.format(self.get_time_elapsed()) if self.get_time_elapsed() else ''
        return elapsed + self.get_colored_name()

    def get_type(self) -> str:
        if self.user_type is not None:
            return 'prepare:' + self.user_type
        return self._get_long_name()

    def set_type(self, str_type: str) -> None:
        self.user_type = str_type

    def get_colored_name(self) -> str:
        if self.description is not None:
            return '[{}] {} {}'.format(self.get_type(), self.description, self.host)
        return '[{}] {}'.format(self._get_long_name(), self.host)

    def get_type_color(self) -> str:
        return 'gray'

    def _get_long_name(self) -> str:
        return 'prepare:' + self.prepare_type


class CopyTask(BaseTask):
    __slots__ = (
        'consuming_uid',
        'origin_host',
        'size',
    )

    def __init__(self, dep_uid: GraphNodeUid, uid: GraphNodeUid, destination_host: _Hostname) -> None:
        super().__init__(dep_uid, destination_host)
        self.consuming_uid = uid
        self.origin_host: _Hostname | None = None
        self.size: int = 0

    def as_json(self):
        return {
            'text': self._from_depends_get_attr("name"),
            'elapsed': self.get_time_elapsed(),
            'start_ts': self.start_time,
            'end_ts': self.end_time,
            'to_host': self.host,
            'from_host': self.origin_host,
            'type': self.get_type(),
            'uid': self.uid,
        }

    def name(self) -> str:
        original = self._from_depends_get_attr("name")

        elapsed = '[{} ms] '.format(self.get_time_elapsed()) if self.get_time_elapsed() else ''
        result = "[{}] (sz:{}): copy({} -> {}) result of {}".format(
            self.get_type(), self.size, self.origin_host, self.host, original
        )
        return elapsed + result

    def _from_depends_get_attr(self, attr_name: str) -> str:
        # We are interested in a RunTask only
        run_tasks = [dep for dep in self.depends_on_ref if isinstance(dep, RunTask)]
        if run_tasks:
            assert len(run_tasks) == 1
            return getattr(run_tasks[0], attr_name)()
        return 'UNKNOWN'

    def get_type(self) -> str:
        return 'Copy'

    def get_type_color(self) -> str:
        return 'brown'

    def get_colored_name(self) -> str:
        original = (self._from_depends_get_attr("get_colored_name"),)
        return "[{}] (size: {} bytes): copy({} -> {}) result of {}".format(
            self.get_type(),
            self.size,
            self.origin_host,
            self.host,
            original,
        )


class GraphStats:
    def __init__(self, graph_json: DictGraph, log_json: dict | None = None) -> None:
        # TODO(YMAKE-2453): remove mutable tracking once classic publishes terminal summaries.
        self.result_source_counts = dict.fromkeys(result_sources.SOURCE_NAMES.values(), 0)
        self.unknown_result_sources = 0
        self.source_observations_complete = False
        self.source_execution_mode = 'local'
        self.read_allowed: dict[str, bool | None] | None = None
        self.data_sizes = result_sources.data_sizes_from_log({})
        self.graph_json = graph_json
        self.log_json = log_json
        self.abstract_tasks: dict[GraphNodeUid, AbstractTask] = {}
        self.run_tasks: dict[GraphNodeUid, RunTask] = {}
        self.copy_tasks: list[CopyTask] = []
        self.prepare_tasks: dict[tuple[str, _Hostname], PrepareTask] = {}
        self.failed_uids: set[GraphNodeUid] = set()
        self.time_elapsed: _TimeElapsed = None
        self._incomplete_copy_tasks: dict[tuple[GraphNodeUid, GraphNodeUid], CopyTask] = {}
        self._critical_path_candidates: list[BaseTask] = []
        self._node_preparation_tasks: set[BaseTask] = set()

        # loading abstract dependency graph
        for node in self.graph_json['graph']:
            self.abstract_tasks[node['uid']] = AbstractTask.from_node(node)

    def set_result_source(self, uid: GraphNodeUid, source: result_sources.ResultSource | None) -> None:
        abstract = self.abstract_tasks.get(uid)
        # Service and foreign UIDs are not results of this runtime graph.
        if abstract is None or not abstract.meta or uid in self.failed_uids:
            return
        previous = abstract.result_source
        if previous == source:
            return
        if previous is not None:
            if previous == result_sources.ResultSource.UNKNOWN:
                self.unknown_result_sources -= 1
            else:
                self.result_source_counts[result_sources.SOURCE_NAMES[previous]] -= 1
        abstract.result_source = source
        if source is not None:
            if source == result_sources.ResultSource.UNKNOWN:
                self.unknown_result_sources += 1
            else:
                self.result_source_counts[result_sources.SOURCE_NAMES[source]] += 1

    def get_cache_usage(self) -> result_sources.CacheUsage:
        return {
            **result_sources.make_cache_usage(
                self.result_source_counts,
                execution_mode=self.source_execution_mode,
                observations_complete=self.source_observations_complete and self.unknown_result_sources == 0,
                read_allowed=self.read_allowed,
            ),
            'data_sizes': self.data_sizes,
        }

    def get_prepare_task(self, prepare_type: _PrepareType, host: _Hostname = LOCAL_HOST) -> PrepareTask:
        key = (prepare_type, host)
        if key not in self.prepare_tasks:
            self.prepare_tasks[key] = PrepareTask(prepare_type, host)
        return self.prepare_tasks[key]

    def get_run_task(self, uid: GraphNodeUid, host: _Hostname = LOCAL_HOST, create: bool = True) -> RunTask | None:
        if uid not in self.run_tasks:
            if not create:
                return None
            if uid not in self.abstract_tasks:
                self.abstract_tasks[uid] = AbstractTask.from_uid(uid)
            self.run_tasks[uid] = RunTask(uid, self.abstract_tasks[uid], host)
        return self.run_tasks[uid]

    def get_copy_task(self, dep_uid: GraphNodeUid, uid: GraphNodeUid, destination_host: _Hostname) -> CopyTask:
        key = (dep_uid, uid)
        if key not in self._incomplete_copy_tasks:
            task = CopyTask(dep_uid, uid, destination_host)
            self._incomplete_copy_tasks[key] = task
            return task
        else:
            task = self._incomplete_copy_tasks.pop(key)
            self.copy_tasks.append(task)
            return task

    def add_dependency_reference_safe(self, dependant: BaseTask, dependency: BaseTask) -> None:
        if dependant is None or dependant.get_time_elapsed() is None:
            return 0
        if dependency is None or dependency.get_time_elapsed() is None:
            return 0
        dependant.depends_on_ref.append(dependency)
        return 1

    def get_total_time_elapsed(self) -> _TimeElapsed:
        return self.time_elapsed

    def set_time_elapsed(self, min_time: _OptionalTime, max_time: _OptionalTime) -> None:
        if min_time is not None and max_time is not None:
            self.time_elapsed = max_time - min_time

    def get_all_nodes(self) -> "Iterator[BaseTask]":
        return itertools.chain(self.prepare_tasks.values(), self.copy_tasks, self.run_tasks.values())

    def get_report_tasks(self) -> "Iterator[BaseTask]":
        for task in self.get_all_nodes():
            if task in self._node_preparation_tasks:
                continue
            if isinstance(task, RunTask) and task.cache_origin in larry_origins.CACHE:
                restore = 'FromCache' if task.cache_origin == 'local_cache' else 'FromDistCache'
                outputs = list(task.abstract.meta.get('outputs', ()))
                if len(outputs) >= 6:
                    outputs = outputs[:6] + ['<{} more outputs>'.format(len(outputs) - 6)]
                restored = PrepareTask('{}({}{})'.format(restore, task.uid, ' '.join(outputs)), task.host)
                restored.set_type(
                    'get from local cache' if task.cache_origin == 'local_cache' else 'get from dist cache'
                )
                restored.start_time, restored.end_time = task.start_time, task.end_time
                restored.detailed_timings = task.detailed_timings
                yield restored
            else:
                yield task

    def get_report_prepare_tasks(self) -> 'Iterator[PrepareTask]':
        return (task for task in self.get_report_tasks() if isinstance(task, PrepareTask))

    def get_report_critical_path(self) -> 'tuple[_Time, list[BaseTask]]':
        def visible(task):
            return task not in self._node_preparation_tasks and not (
                isinstance(task, RunTask) and task.cache_origin in larry_origins.CACHE
            )

        if not self._node_preparation_tasks and all(visible(task) for task in self.run_tasks.values()):
            return self.get_critical_path()
        # The public path has zero weight for hidden phases. Selecting the
        # internal maximum first could hide an independent execution branch.
        costs = {}
        parents = {}
        visiting = set()
        candidates = [
            task
            for task in itertools.chain(self.run_tasks.values(), self._critical_path_candidates)
            if visible(task) and task.get_time_elapsed() is not None
        ]
        for candidate in candidates:
            stack = [candidate]
            while stack:
                task = stack[-1]
                if task in costs:
                    stack.pop()
                    continue
                if task not in visiting:
                    visiting.add(task)
                    for dependency in task.depends_on_ref:
                        if dependency not in costs:
                            if dependency in visiting:
                                raise Exception('cyclic dependency detected')
                            stack.append(dependency)
                    if stack[-1] is not task:
                        continue
                parent = max(task.depends_on_ref, key=lambda dep: costs[dep], default=None)
                own_time = (task.get_time_elapsed() or 0) if visible(task) else 0
                costs[task] = own_time + (costs[parent] if parent is not None else 0)
                parents[task] = parent
                visiting.remove(task)
                stack.pop()
        if not candidates:
            return 0, []
        best = max(candidates, key=lambda task: costs[task])
        path = []
        task = best
        for node in self.get_all_nodes():
            node.critical = False
        while task is not None:
            if visible(task):
                task.critical = True
                path.append(task)
            task = parents[task]
        path.reverse()
        return costs[best], path

    def add_critical_path_candidates(self, nodes: 'Iterable[BaseTask]') -> None:
        self._critical_path_candidates.extend(nodes)

    def get_critical_path(self) -> 'tuple[_Time, list[BaseTask]]':
        longest_path_node: BaseTask | None = None
        for node in itertools.chain(self.run_tasks.values(), self._critical_path_candidates):
            if node.get_time_elapsed() is not None:
                tm = self._calculate_critical_time(node)
                if longest_path_node is None or longest_path_node.critical_time < tm:
                    longest_path_node = node

        if longest_path_node is None:
            return 0, []

        path: list[BaseTask] = []
        p = longest_path_node
        while p is not None:
            path.append(p)
            p.critical = True
            p = p.longest_path_dep
        path.reverse()

        return longest_path_node.critical_time, path

    def _calculate_critical_time(self, node: BaseTask) -> _Time:
        """Iterative DFS for topological sorting combined with the longest path calculation.

        Iterative to survive arbitrarily deep dependency chains without hitting the recursion limit.
        """
        if node.critical_time is not None:
            return node.critical_time

        stack: list[BaseTask] = [node]
        while stack:
            n = stack[-1]
            if n.critical_time is not None:
                stack.pop()
                continue

            if not n.calculating_in_progress:
                # First visit: postpone the calculation until all dependencies are calculated
                n.calculating_in_progress = True
                has_unresolved_deps = False
                for dep_node in n.depends_on_ref:
                    if dep_node.critical_time is None:
                        if dep_node.calculating_in_progress:
                            raise Exception("cyclic dependency detected")
                        stack.append(dep_node)
                        has_unresolved_deps = True
                if has_unresolved_deps:
                    continue

            # Second visit: all dependencies have the correct critical_time value
            for dep_node in n.depends_on_ref:
                if n.longest_path_dep is None or n.longest_path_dep.critical_time < dep_node.critical_time:
                    n.longest_path_dep = dep_node

            n.critical_time = n.get_time_elapsed()
            if n.longest_path_dep is not None:
                n.critical_time += n.longest_path_dep.critical_time

            n.calculating_in_progress = False
            stack.pop()

        return node.critical_time


@contextlib.contextmanager
def _get_log(log: str) -> 'Generator[io.TextIOWrapper]':
    if log and log.startswith('http://'):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_name = os.path.join(tmpdir, "log.txt")
            http_client.download_file(log, file_name)
            with open(file_name) as flog:
                yield flog
    else:
        with io.StringIO(log) as flog:
            yield flog


@dataclass
class _PrepareTasksTimes:
    start_time: _Time = 0
    end_times: dict[_PrepareType, _Time] = field(default_factory=dict)


class _WorkerIdToHostBinder:
    '''
    'prepare*' events don't have a 'host' attribute, only a 'worker_id'.
    We need a 'deploy' event and one of 'deployed', 'started' or 'finished' events to bind the following attributes together:
        - 'worker_id'
        - 'uid'
        - 'host'

    To reduce memory consumption, we release intermediate mappings as soon as all attributes are bound.
    '''

    def __init__(self) -> None:
        self._worker_id_to_host: dict[_WorkerId, _Hostname] = {}
        self._uid_to_worker_id: dict[GraphNodeUid, _WorkerId] = {}
        self._uid_to_host: dict[GraphNodeUid, _Hostname] = {}
        self._worker_host_is_found: set[_Hostname] = set()

    def add_uid_and_worker_id(self, uid: GraphNodeUid, worker_id: _WorkerId) -> None:
        if worker_id in self._worker_id_to_host:
            return
        if uid in self._uid_to_host:
            self._bind(worker_id, self._uid_to_host[uid])
            return
        self._uid_to_worker_id[uid] = worker_id

    def add_uid_and_host(self, uid: GraphNodeUid, host: _Hostname) -> None:
        if host in self._worker_host_is_found:
            return
        if uid in self._uid_to_worker_id:
            self._bind(self._uid_to_worker_id[uid], host)
            return
        self._uid_to_host[uid] = host

    def get_host(self, worker_id: _WorkerId) -> _Hostname:
        return self._worker_id_to_host.get(worker_id, f'worker-{worker_id}')

    def _bind(self, worker_id: _WorkerId, host: _Hostname) -> None:
        self._worker_id_to_host[worker_id] = host
        self._worker_host_is_found.add(host)
        # Cleaning happens once per host so don't bother to create reverse indices
        for uid in [k for k, v in self._uid_to_host.items() if v == host]:
            del self._uid_to_host[uid]
        for uid in [k for k, v in self._uid_to_worker_id.items() if v == worker_id]:
            del self._uid_to_worker_id[uid]


def create_graph_with_distbuild_log(graph_json: DictGraph, distbuild_log_json: dict) -> GraphStats:
    with _get_log(distbuild_log_json['log']) as flog:
        return _create_graph_with_distbuild_log(graph_json, distbuild_log_json, flog)


def _create_graph_with_distbuild_log(
    graph_json: DictGraph, distbuild_log_json: dict, flog: io.TextIOWrapper
) -> GraphStats:
    graph = GraphStats(graph_json, log_json=distbuild_log_json)
    graph.source_observations_complete = True
    graph.source_execution_mode = 'distbuild'
    graph.read_allowed = {'distbuild_cache': graph_json.get('conf', {}).get('cache', True)}

    failed_results: dict = distbuild_log_json.get('failed_results', {})
    failed_tasks_uids: list[GraphNodeUid] = failed_results.get('results', [])
    graph.failed_uids = set(failed_tasks_uids) | set(failed_results.get('fails', {}).keys())

    prepare_tasks_times: defaultdict[_WorkerId, _PrepareTasksTimes] = defaultdict(_PrepareTasksTimes)
    worker_id_to_host_binder = _WorkerIdToHostBinder()

    for uid in failed_tasks_uids:
        abstract_ref = graph.abstract_tasks[uid]
        abstract_ref.status = AbstractTask.Status.FAILED

    min_time: _OptionalTime = None
    max_time: _OptionalTime = None
    wrong_ev_types: set[str] = set()
    for line in flog:
        # No known event has more than 7 fields, extra fields are collected into the unused 8th one
        fields = line.rstrip().split(' ', 7)
        if len(fields) < 3:
            continue

        time = int(fields[0])
        ev_type = fields[1]
        uid = fields[2] = sys.intern(fields[2])
        if ev_type in ('finished', 'finished_from_cache'):
            source = None
            if len(fields) > 4 and fields[4] == 'RS_SUCCESS':
                source = (
                    result_sources.ResultSource.DISTBUILD_CACHE
                    if ev_type == 'finished_from_cache'
                    else result_sources.ResultSource.EXECUTED
                )
            elif len(fields) <= 4:
                graph.source_observations_complete = False
            graph.set_result_source(uid, source)

        if min_time is None or min_time > time:
            min_time = time
        if max_time is None or max_time < time:
            max_time = time

        if ev_type == 'started':
            # <TIME> started <UID> <HOST>
            host = sys.intern(fields[3])
            worker_id_to_host_binder.add_uid_and_host(uid, host)
            task = graph.get_run_task(uid, host)
            task.start_time = time
        elif ev_type == 'finished':
            # <TIME> finished <UID> <HOST> <STATUS> <SIZE>
            host = sys.intern(fields[3])
            worker_id_to_host_binder.add_uid_and_host(uid, host)
            task = graph.get_run_task(uid, host)
            task.end_time = time
        elif ev_type == 'finished_from_cache':
            # <TIME> finished_from_cache <UID> <HOST_OR_WORKER_ID> <STATUS> <SIZE>
            host_or_worker_id = sys.intern(fields[3])
            task = graph.get_run_task(uid, host_or_worker_id)
            task.from_cache = True
            task.start_time = time
            task.end_time = time
        elif ev_type == 'dep_start' or ev_type == 'dep_wait':
            # <TIME> dep_wait <UID> <DESTINATION-HOST> <DEP-UID> <DEP_COUNT>
            dest_host = sys.intern(fields[3])
            dep_uid = sys.intern(fields[4])
            task = graph.get_copy_task(dep_uid, uid, dest_host)
            task.start_time = time
        elif ev_type == 'dep_finished':
            # <TIME> dep_finished <UID> <DESTINATION-HOST> <DEP-UID> <ORIGIN-HOST> <SIZE>
            dest_host = sys.intern(fields[3])
            dep_uid = sys.intern(fields[4])
            origin_host = sys.intern(fields[5])
            size = int(fields[6]) if fields[6].isnumeric() else 0
            task = graph.get_copy_task(dep_uid, uid, dest_host)
            task.origin_host = origin_host
            task.end_time = time
            task.size = size
        elif ev_type == 'deployed':
            # <TIME> deployed <UID> <HOST>
            host = sys.intern(fields[3])
            worker_id_to_host_binder.add_uid_and_host(uid, host)
            graph.get_run_task(uid, host).start_time = time
        elif ev_type == 'deploy':
            # <TIME> deploy <UID> <WORKER-ID> <READY-TASK-COUNT>
            try:
                worker_id: _WorkerId = int(fields[3])
            except ValueError:
                logger.debug("Wrong worker id value '%s' in line '%s'", fields[3], line)
                continue
            worker_id_to_host_binder.add_uid_and_worker_id(uid, worker_id)
        elif ev_type == 'prepare_start':
            # <TIME> prepare_start <SPACE> <WORKER-ID>
            try:
                worker_id: _WorkerId = int(fields[3])
            except ValueError:
                logger.debug("Wrong worker id value '%s' in line '%s'", fields[3], line)
                continue
            prepare_tasks_times[worker_id].start_time = time
        elif ev_type == 'repository_prepared':
            # <TIME> repository_prepared <PATTERN> <WORKER-ID>
            pattern = fields[2]
            try:
                worker_id: _WorkerId = int(fields[3])
            except ValueError:
                logger.debug("Wrong worker id value '%s' in line '%s'", fields[3], line)
                continue
            resource = f'repository:{pattern}'
            prepare_tasks_times[worker_id].end_times[resource] = time
        elif ev_type == 'resources_prepared':
            # <TIME> resources_prepared <EMPTY> <WORKER-ID>
            try:
                worker_id: _WorkerId = int(fields[3])
            except ValueError:
                logger.debug("Wrong worker id value '%s' in line '%s'", fields[3], line)
                continue
            prepare_tasks_times[worker_id].end_times['resources'] = time
        elif ev_type == 'dep_extract_queue' or ev_type == 'dep_extract_start' or ev_type == 'dep_extract_finish':
            # <TIME> dep_extract_queue <DEP-UID> <DESTINATION-HOST> <ORIGIN-HOST>
            # Binding an 'extract' event to a copy task requires a heavy index so it's optimal just to skip such events
            pass
        elif ev_type not in wrong_ev_types:
            wrong_ev_types.add(ev_type)
            logger.warning("Unknown event type '%s' in the line '%s'", ev_type, line)

    graph.set_time_elapsed(min_time, max_time)

    # Create prepare tasks and get the longest one for each host
    host_longest_prepare_task: dict[_Hostname, PrepareTask] = {}
    for worker_id, times in prepare_tasks_times.items():
        host = worker_id_to_host_binder.get_host(worker_id)
        last_task = None
        for prepare_type, end_time in times.end_times.items():
            task = graph.get_prepare_task(prepare_type, host)
            task.start_time = times.start_time
            task.end_time = end_time
            if last_task is None or last_task.end_time < end_time:
                last_task = task
        host_longest_prepare_task[host] = last_task

    # Replace worker_id by host in run tasks
    for run_task in graph.run_tasks.values():
        if run_task.from_cache and run_task.host.isnumeric():
            run_task.host = worker_id_to_host_binder.get_host(int(run_task.host))

    del worker_id_to_host_binder

    #############################################
    #            Creating dependencies          #
    #############################################

    dependency_count: int = 0
    for copy_task in graph.copy_tasks:
        # copy task depends on a run task which generates the resource
        orig_run_task = graph.get_run_task(copy_task.uid, create=False)
        dependency_count += graph.add_dependency_reference_safe(copy_task, orig_run_task)
        # run task depends on copy tasks which brings the resource
        dest_run_task = graph.get_run_task(copy_task.consuming_uid, create=False)
        dependency_count += graph.add_dependency_reference_safe(dest_run_task, copy_task)
        # copy task depends on a host prepare task
        prepare_task = host_longest_prepare_task.get(copy_task.host)
        dependency_count += graph.add_dependency_reference_safe(copy_task, prepare_task)

    # add other dependencies to run tasks
    for run_task in graph.run_tasks.values():
        for dep_uid in run_task.abstract.depends_on:
            dep_run_task = graph.get_run_task(dep_uid, create=False)
            dependency_count += graph.add_dependency_reference_safe(run_task, dep_run_task)
        prepare_task = host_longest_prepare_task.get(run_task.host)
        dependency_count += graph.add_dependency_reference_safe(run_task, prepare_task)

    # In distbuild we consider the prepare tasks when calculating the critical path
    graph.add_critical_path_candidates(graph.prepare_tasks.values())

    logger.debug('Dependency count in the graph is %d.', dependency_count)

    return graph


def create_graph_with_local_log(
    graph: DictGraph | GraphStats, execution_log: dict, failed_uids: 'set[GraphNodeUid] | None' = None
) -> GraphStats:
    if not isinstance(graph, GraphStats):
        graph = GraphStats(graph)
        graph.log_json = execution_log
        graph.failed_uids = failed_uids if failed_uids else set()
        graph.source_observations_complete = True

    if execution_log or graph.source_execution_mode == 'local':
        graph.source_observations_complete = graph.source_observations_complete and (
            (execution_log.get(result_sources.LOG_MARKER) or {}).get('schema_version') == result_sources.SCHEMA_VERSION
        )
    graph.read_allowed = result_sources.read_allowed_from_log(
        execution_log,
        distbuild_cache=(graph.read_allowed['distbuild_cache'] if graph.source_execution_mode == 'distbuild' else None),
    )
    graph.data_sizes = result_sources.data_sizes_from_log(
        execution_log,
        distbuild_download_bytes=(
            0 if graph.source_execution_mode == 'distbuild' and result_sources.LOG_MARKER in execution_log else None
        ),
    )
    for uid, info in execution_log.items():
        task = None
        if info and info.get('type') == 'download from DistBuild':
            graph.data_sizes['distbuild_download_bytes'] = (graph.data_sizes['distbuild_download_bytes'] or 0) + info[
                'size'
            ]
        if info and 'result_source' in info:
            graph.set_result_source(info.get('result_uid', uid), info['result_source'])
        if info and info.get('prepare') is not None:
            prepare_type = "{}:{}".format(info['prepare'], uid) if info['prepare'] else uid
            prepare_task = graph.get_prepare_task(prepare_type)
            if info.get('type') is not None:
                prepare_task.set_type(info['type'])

            task = prepare_task
        elif info and (info.get('timing') or info.get('cached') or info.get('larry_avoided')):
            run_task = graph.get_run_task(uid)
            run_task.dynamically_resolved_cache = info.get('dynamically_resolved_cache', False)

            task = run_task

        if task and info:

            if info.get('timing'):
                task.start_time = int(info['timing'][0] * 1000)
                task.end_time = int(info['timing'][1] * 1000)

            if info.get('detailed_timings'):
                task.detailed_timings = info['detailed_timings']

            if info.get('total_time'):
                task.total_time = True

            if info.get('count'):
                task.count = info['count']

            if info.get('failures'):
                task.failures = info['failures']

            if info.get('cached'):
                task.from_cache = True
                if isinstance(task, RunTask):
                    task.cache_origin = info.get('larry_origin')
                if not info.get('measured_cache_restore'):
                    task.start_time = None
                    task.end_time = None

            if info.get('download_time_ms'):
                task.download_time_ms = info['download_time_ms']

            if info.get('size'):
                task.size = info['size']

            if info.get('transport'):
                task.transport = info['transport']

    dependency_count = 0
    for uid, info in execution_log.items():
        if not info or info.get('larry_preparation_uid') is None:
            continue
        preparation = graph.prepare_tasks.get((info['larry_preparation_uid'], LOCAL_HOST))
        abstract = graph.abstract_tasks.get(uid)
        if preparation is not None:
            preparation.description = '[{}]: {}'.format(uid, abstract.description if abstract else uid)

    def dependency_endpoints(uid):
        # Missing execution is not a zero-duration task. Traverse only observed
        # dependency evaluations and connect all remaining measured phases.
        pending = [uid]
        visited = set()
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            run = graph.run_tasks.get(current)
            if run is not None:
                yield run
                continue
            info = execution_log.get(current) or {}
            preparation = graph.prepare_tasks.get((info.get('larry_preparation_uid'), LOCAL_HOST))
            if preparation is not None:
                yield preparation
            abstract = graph.abstract_tasks.get(current)
            if info.get('larry_dependencies_evaluated') is True and abstract is not None:
                pending.extend(abstract.depends_on)

    for run_task in graph.run_tasks.values():
        info = execution_log.get(run_task.uid) or {}
        preparation = graph.prepare_tasks.get((info.get('larry_preparation_uid'), LOCAL_HOST))
        dependency_count += graph.add_dependency_reference_safe(run_task, preparation)
        if info.get('larry_dependencies_evaluated') is False:
            continue
        for dependency_uid in run_task.abstract.depends_on:
            for endpoint in dependency_endpoints(dependency_uid):
                dependency_count += graph.add_dependency_reference_safe(run_task, endpoint)

    # Only the evaluator that actually started a dependency reports this edge.
    # A memoized/already-running dependency must not wait for a later parent's prep.
    for uid, info in execution_log.items():
        if not info or info.get('larry_preparation_parent_uid') is None:
            continue
        parent = execution_log.get(info['larry_preparation_parent_uid']) or {}
        parent_key = parent.get('larry_preparation_uid')
        own_key = info.get('larry_preparation_uid')
        child = graph.prepare_tasks.get((own_key, LOCAL_HOST)) if own_key else graph.run_tasks.get(uid)
        dependency_count += graph.add_dependency_reference_safe(
            child, graph.prepare_tasks.get((parent_key, LOCAL_HOST))
        )

    min_time: _OptionalTime = None
    max_time: _OptionalTime = None
    preparation_nodes = [
        graph.prepare_tasks[(info['larry_preparation_uid'], LOCAL_HOST)]
        for info in execution_log.values()
        if info
        and info.get('larry_preparation_uid') is not None
        and (info['larry_preparation_uid'], LOCAL_HOST) in graph.prepare_tasks
    ]
    graph._node_preparation_tasks.update(preparation_nodes)
    graph.add_critical_path_candidates(preparation_nodes)
    for run_task in itertools.chain(graph.run_tasks.values(), preparation_nodes):
        if run_task.start_time is not None and run_task.end_time is not None:
            if min_time is None or min_time > run_task.start_time:
                min_time = run_task.start_time
            if max_time is None or max_time < run_task.end_time:
                max_time = run_task.end_time

    graph.set_time_elapsed(min_time, max_time)

    if logger.isEnabledFor(logging.DEBUG):
        logger.debug('Node count in the dependency graph is %d.', sum(1 for _ in graph.get_all_nodes()))
    logger.debug('Dependency count in the graph is %d.', dependency_count)

    return graph
