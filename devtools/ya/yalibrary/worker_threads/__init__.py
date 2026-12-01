import collections
import heapq
import logging
import threading
import time
from collections.abc import Callable

import queue as Queue
from exts import asyncthread

logger = logging.getLogger(__name__)
logger.setLevel('INFO')


class Action(object):
    """Basic action executed by workers"""

    worker_pool_type = 'BASIC'
    __slots__ = ['_action', '_res', '_prio']

    def __init__(self, action, res=None, prio=0):
        self._action = action
        self._res = res
        self._prio = prio

    def __call__(self, *args, **kwargs):
        return self._action(*args, **kwargs)

    def __lt__(self, other):
        return self.prio() > other.prio()

    def __str__(self):
        return "Action({})".format(self._action)

    def __repr__(self):
        return str(self)

    def res(self):
        return self._res

    def prio(self):
        return self._prio


class ResInfo(object):
    """Represents resource required to execute a task"""

    def __init__(self, *args, **kwargs):
        self.__d = dict(*args, **kwargs)
        self._hash = hash(tuple(sorted(self.__d.items())))

    def copy(self, *args, **kwargs):
        return ResInfo(self.__d | dict(*args, **kwargs))

    @staticmethod
    def _iter(d1, d2):
        for k in set(d1.keys()) | set(d2.keys()):
            yield k, d1.get(k, 0), d2.get(k, 0)

    def __add__(self, other):
        return ResInfo((k, v1 + v2) for k, v1, v2 in self._iter(self.__d, other.__d))

    def __sub__(self, other):
        return ResInfo((k, v1 - v2) for k, v1, v2 in self._iter(self.__d, other.__d))

    def __le__(self, other):
        return all(v1 <= v2 for _, v1, v2 in self._iter(self.__d, other.__d))

    def __eq__(self, other):
        return all(v1 == v2 for _, v1, v2 in self._iter(self.__d, other.__d))

    def __hash__(self):
        return self._hash

    def __repr__(self):
        return str(self.__d)


class PrioritizedTask(object):
    def __init__(self, prio, schedule_strategy, action, *, preferred: bool):
        self.prio = prio
        self.preferred = preferred
        self.total_priority = (-prio,) + tuple(fn(action) for fn in schedule_strategy)
        self.action = action

    def __lt__(self, other):
        return self.total_priority < other.total_priority


class _ResourceQueue:
    def __init__(self) -> None:
        self._tasks: list[PrioritizedTask] = []
        self._preferred: list[PrioritizedTask] = []
        self._size = 0
        self._preferred_size = 0

    def __len__(self) -> int:
        return self._size

    def push(self, task: PrioritizedTask) -> None:
        heapq.heappush(self._tasks, task)
        if task.preferred:
            heapq.heappush(self._preferred, task)
            self._preferred_size += 1
        self._size += 1

    @staticmethod
    def _head(heap: list[PrioritizedTask]) -> PrioritizedTask | None:
        while heap and heap[0].action is None:
            heapq.heappop(heap)
        return heap[0] if heap else None

    def head(self) -> PrioritizedTask | None:
        return self._head(self._tasks)

    def preferred_head(self) -> PrioritizedTask | None:
        return self._head(self._preferred)

    def pop(self, *, preferred: bool = False) -> Callable[[], object]:
        heap = self._preferred if preferred else self._tasks
        task = heapq.heappop(heap)
        self._size -= 1
        action, task.action = task.action, None
        self._compact(self._tasks, self._size)
        if task.preferred:
            self._preferred_size -= 1
            self._compact(self._preferred, self._preferred_size)
        return action

    @staticmethod
    def _compact(heap: list[PrioritizedTask], live_count: int) -> None:
        if not live_count:
            heap.clear()
        elif len(heap) > 2 * live_count + 32:
            # Bound the number of removed tasks that a later lookup may need to skip.
            heap[:] = [task for task in heap if task.action is not None]
            heapq.heapify(heap)


class WorkerThreads(object):
    def __init__(
        self,
        state,
        worker_pools,
        zero,
        calc_cap,
        evlog,
        schedule_strategy,
        *,
        prefer_action: Callable[[object], bool] | None = None,
    ):
        self._all_threads = []
        self._state = state
        self._out_q = Queue.Queue()
        self._active = 0
        self._queued_preferred = 0

        self._active_set = collections.defaultdict(_ResourceQueue)
        self._active_res_usage = [zero]
        self._condition = threading.Condition(threading.Lock())
        self._evlog_writer = evlog.get_writer('worker_threads') if evlog else lambda *a, **kw: None
        self._schedule_strategy = schedule_strategy
        self._prefer_action = prefer_action

        def exec_target(worker_pool_type):
            def take_or_wait():
                while self._state.check_cancel_state():
                    with self._condition:
                        cap = calc_cap()
                        best_actions = {}
                        has_preferred = self._queued_preferred > 0
                        fitting_queues = [] if has_preferred else None
                        resource_priorities = {} if has_preferred else None
                        for k, queue in self._active_set.items():
                            if queue and k + self._active_res_usage[0] <= cap:
                                candidate = queue.head()
                                action_type = candidate.action.worker_pool_type
                                best = best_actions.get(action_type)
                                if best is None or best[0].prio < candidate.prio:
                                    best_actions[action_type] = (candidate, k, queue)
                                if has_preferred:
                                    fitting_queues.append((k, queue, candidate.prio))
                                    if k != zero:
                                        resource_priorities[action_type] = max(
                                            resource_priorities.get(action_type, candidate.prio), candidate.prio
                                        )

                        if best_actions:
                            # Prefer the worker's own pool and let an idle worker help another pool.
                            candidate, best_key, queue = best_actions.get(worker_pool_type) or next(
                                reversed(best_actions.values())
                            )
                            prefer = False
                            if has_preferred and not candidate.preferred:
                                chosen = self._select_preferred(
                                    worker_pool=worker_pool_type,
                                    priority=candidate.prio,
                                    fitting_queues=fitting_queues,
                                    resource_priorities=resource_priorities,
                                )
                                if chosen is not None:
                                    best_key, queue = chosen
                                    prefer = True

                            self._active_res_usage[0] += best_key
                            logger.debug('Active res usage %s', self._active_res_usage)
                            action = queue.pop(preferred=prefer)
                            if prefer or candidate.preferred:
                                self._queued_preferred -= 1
                            self._condition.notify()
                            logger.debug('Found job %s %s with prio %s', best_key, action, candidate.prio)
                            return best_key, action

                        logger.debug(
                            'Cannot find any job from %s', dict((k, len(v)) for k, v in self._active_set.items())
                        )

                        self._state.check_cancel_state()
                        self._condition.wait()

            def execute():
                while self._state.check_cancel_state():
                    res, action = take_or_wait()
                    self.__execute_action(action, res)
                    with self._condition:
                        self._active_res_usage[0] -= res
                        logger.debug('Active res usage %s', self._active_res_usage)
                        self._condition.notify()

            self._out_q.put(asyncthread.wrap(execute))

        thread_num = 0
        for worker_pool_type, threads_num in worker_pools.items():
            for _ in range(threads_num):
                thread_name = "Worker-{}-{}".format(worker_pool_type.title(), thread_num + 1)
                exec_thr = threading.Thread(target=exec_target, args=(worker_pool_type,), name=thread_name)
                exec_thr.start()
                self._all_threads.append(exec_thr)
                thread_num += 1

    @staticmethod
    def _select_preferred(
        worker_pool: str,
        priority: int,
        fitting_queues: list[tuple[int | ResInfo, _ResourceQueue, int]],
        resource_priorities: dict[str, int],
    ) -> tuple[int | ResInfo, _ResourceQueue] | None:
        fallback = None
        for resources, queue, head_priority in fitting_queues:
            if head_priority > priority:
                continue
            candidate = queue.preferred_head()
            if candidate is None or candidate.prio != priority:
                continue
            pool = candidate.action.worker_pool_type
            # Keep higher-priority work with a resource request ahead in its own pool.
            if resource_priorities.get(pool, priority) > priority:
                continue
            if pool == worker_pool:
                return resources, queue
            if fallback is None:
                fallback = resources, queue
        return fallback

    def __execute_action(self, action, res, inline=False):
        logger.debug('Run %s with res %s', action, res)
        name = str(action) + ("-inline" if inline else "")
        self._evlog_writer('node-started', name=name)
        start_time = time.time()
        self._out_q.put(asyncthread.wrap(action))
        end_time = time.time()
        tag = action.short_name() if hasattr(action, 'short_name') else 'notag'
        name = str(action) + ("-inline" if inline else "")
        kwargs = dict(name=name, time=(start_time, end_time), tag=tag)
        if hasattr(action, 'stat'):
            stat = action.stat()
            if stat:
                kwargs['stat'] = action.stat()
        self._evlog_writer('node-finished', **kwargs)
        if hasattr(action, "advanced_timings"):
            timings = action.advanced_timings()
            for key in timings:
                for ev in timings[key]:
                    self._evlog_writer(
                        'node-detailed',
                        name="{} - {}".format(key, ev.data.get('cmd')) if ev.data.get('cmd') else key,
                        time=(ev.start, ev.stop),
                        tag=key,
                    )

    def add(self, action, inplace_execution=False):
        res = action.res()
        prio = action.prio()

        logger.debug('Add %s with res %s and prio %s', action, res, prio)
        self._state.check_cancel_state()
        if inplace_execution:
            with self._condition:
                self._active += 1
            self.__execute_action(action, res, inline=True)
        else:
            preferred = self._prefer_action is not None and self._prefer_action(action)
            pt = PrioritizedTask(
                prio=prio, schedule_strategy=self._schedule_strategy, action=action, preferred=preferred
            )
            with self._condition:
                self._active += 1
                queue = self._active_set[res]
                queue.push(pt)
                if preferred:
                    self._queued_preferred += 1
                if len(queue) == 1:
                    self._condition.notify()

    def __iter__(self):
        return self

    def next(self, timeout=0.1, ready_to_stop=None):
        with self._condition:
            if self._active == 0:
                if ready_to_stop is None or ready_to_stop():
                    raise StopIteration
        try:
            value = self._out_q.get(timeout=timeout)
            with self._condition:
                self._active -= 1
            return asyncthread.unwrap(value)
        except Queue.Empty:
            return None

    def __next__(self):
        return self.next()

    def join(self):
        assert self._state.is_stopped()
        with self._condition:
            self._condition.notify_all()
        for t in self._all_threads:
            logger.debug('will join %s', t)
            t.join()
            logger.debug('join ok %s', t)

        while True:
            try:
                value = self._out_q.get_nowait()
                try:
                    asyncthread.unwrap(value)
                except Exception as e:
                    try:
                        if getattr(e, 'tame', False):
                            continue

                        import sys
                        import traceback

                        t, v, _ = sys.exc_info()
                        self._evlog_writer(
                            'pending-exceptions', type=str(t), value=str(v), traceback=traceback.format_exc()
                        )
                    except Exception:
                        pass
            except Queue.Empty:
                break
