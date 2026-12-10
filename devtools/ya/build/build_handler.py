import contextlib
import devtools.ya.test.suite_storage.suites as suite_storage
import logging
import os
import shutil
import stat
import tempfile
import time
import types
import typing

import app_config

import devtools.ya.core.config as core_config
from devtools.ya.core import stage_tracer, stages_profiler
from devtools.ya.yalibrary import sjson
import exts.fs
from exts.compress import ucopen
import library.python.filelock as filelock
from yalibrary.monitoring import YaMonEvent
import yalibrary.status_view as status_view

logger = logging.getLogger(__name__)
stager = stage_tracer.get_tracer("build_handler")
stage_begin_time = {}
distbuild_mock_data_dir_env = "__DISTBUILD_MOCK_DIR"
YA_MAKE_LOCK_FILE = 'ya_make.lock'
YA_MAKE_LOCK_POLL_INTERVAL = 0.1


class _GraphProgressConsumer(stage_tracer.Consumer):
    """Send selected graph stages to the nonblocking pipe owned by the CI runner."""

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def filter(self, event) -> bool:
        if event.group == 'build_handler':
            return event.name in ('context_generating', 'save_context')
        return event.group == 'graph' and (
            event.name in ('get-tools', 'filter-test-suites', 'prepare-test-suites', 'inject-test-nodes', 'strip-graph')
            or event.name.startswith(('gen-graph-json-', 'merge-target-graphs-', 'get-graph-', 'insert-tests-'))
        )

    def _emit(self, event, duration: float | None = None) -> None:
        name = event.name[:160].encode('ascii', errors='replace').decode().replace('\n', '?').replace('\r', '?')
        status = 'start' if duration is None else f'finish duration_s={duration:.3f}'
        line = f'time={event.time:.3f} stage={name} {status}\n'
        with contextlib.suppress(OSError):
            os.write(self._fd, line.encode('ascii'))

    def start(self, event) -> None:
        self._emit(event)

    def finish(self, event) -> None:
        if event.start_time is not None:
            self._emit(event, event.time - event.start_time)


def _configure_graph_progress() -> bool:
    # The CI runner passes a separate diagnostic pipe, so normal stderr stays available on failure.
    raw_fd = os.environ.pop('YA_BUIDS_GRAPH_PROGRESS_FD', '')
    if not raw_fd.isascii() or not raw_fd.isdecimal() or len(raw_fd) > 10 or int(raw_fd) < 3:
        return False
    fd = int(raw_fd)
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode) or os.get_blocking(fd):
            return False
        os.set_inheritable(fd, False)
    except (OSError, OverflowError):
        return False
    stage_tracer.stage_tracer.add_consumer(_GraphProgressConsumer(fd), send_existing_events=False)
    return True


class _YaMakeLockWaitTask:
    def __init__(self, owner_pid: typing.Callable[[], str]) -> None:
        self._owner_pid = owner_pid

    def owner_status(self) -> str:
        return f"Another `ya make` is active (PID {self._owner_pid()})"

    def status(self) -> str:
        return f"{self.owner_status()}, waiting..."


class YaMakeLock:
    """Serialize opted-in ya make invocations sharing a cache root."""

    def __init__(
        self,
        path: str,
        display: typing.Any,
        poll_interval: float = YA_MAKE_LOCK_POLL_INTERVAL,
    ) -> None:
        self._lock = filelock.PidFileLock(path)
        self._display = display
        self._poll_interval = poll_interval
        self._acquired = False

    def __enter__(self) -> 'YaMakeLock':
        wait_status = status_view.Status()
        listener = wait_status.listener()
        wait_task = _YaMakeLockWaitTask(self._owner_pid)
        listener.add(wait_task)
        listener.started(wait_task)
        term_view = status_view.create_view(
            wait_status, self._display, stage='lock', ninja=False, show_active_progress=False
        )
        ticker = status_view.TickThrottle(term_view.tick, YA_MAKE_LOCK_POLL_INTERVAL)
        try:
            waiting = self._acquire(wait_status, ticker)
        finally:
            listener.finished(wait_task)

        self._acquired = True
        if waiting:
            self._display.emit_status('')
        return self

    def _acquire(self, wait_status: status_view.Status, ticker: status_view.TickThrottle) -> bool:
        waiting = False
        while not self._lock.acquire(blocking=False):
            ticker.tick()
            waiting = True
            time.sleep(self._poll_interval)
        return waiting

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: types.TracebackType | None,
    ) -> None:
        if self._acquired:
            self._lock.release()
            self._acquired = False

    def _owner_pid(self) -> str:
        try:
            pid = self._lock.info.pid
        except (OSError, ValueError):
            return 'unknown'
        return str(pid) if pid else 'unknown'


def _to_json(data):
    if isinstance(data, (dict, sjson.CompactMap)):
        return {str(k): _to_json(v) for k, v in data.items()}
    if isinstance(data, (set, tuple, list, sjson.CompactList)):
        return [_to_json(v) for v in data]
    return data


def _dump_json(root, filename, content):
    with open(os.path.join(root, filename), 'wb') as fp:
        sjson.dump(content, fp)


def _dump_results(builder, owners):
    build_result = builder.build_result

    exts.fs.ensure_dir(builder.misc_build_info_dir)
    _dump_json(builder.misc_build_info_dir, 'failed_dependants.json', _to_json(build_result.failed_deps))
    _dump_json(builder.misc_build_info_dir, 'configure_errors.json', builder.ctx.configure_errors)
    _dump_json(builder.misc_build_info_dir, 'make_files.json', _to_json(builder.get_make_files()))
    _dump_json(builder.misc_build_info_dir, 'build_errors.json', _to_json(build_result.build_errors))
    _dump_json(builder.misc_build_info_dir, 'ok_nodes.json', build_result.ok_nodes)
    _dump_json(builder.misc_build_info_dir, 'owners_list.json', owners)
    _dump_json(builder.misc_build_info_dir, 'targets.json', _to_json(builder.targets))


def monitoring_stage_started(stage_name):
    stager.start(stage_name)
    stage_begin_time[stage_name] = time.time()


def monitoring_stage_finished(stage_name):
    stager.finish(stage_name)
    if stage_name not in stage_begin_time:
        logger.error("stage_end without stage_begin for '%s'", stage_name)
    else:
        YaMonEvent.send('EYaStats::ContextTime', time.time() - stage_begin_time[stage_name])
        del stage_begin_time[stage_name]

    _, build_finished = stages_profiler.get_stage_timestamps('distbs-worktime')

    if build_finished is not None:
        # NOW (end of ya make) - time when build has finished on distbuild (all nodes in graph)
        YaMonEvent.send('EYaStats::YmakeHandlerTailTimeAfterDistBuildFinish', time.time() - build_finished)

        _, dist_download_finished = stages_profiler.get_stage_timestamps('distbs-download-result')
        if dist_download_finished is not None:
            # DistDownloadTailTime = max(DistDownloadTask.end_time) - time when build has finished on distbuild (all nodes in graph)
            YaMonEvent.send('EYaStats::DistDownloadTailTime', dist_download_finished - build_finished)


def do_ya_make(params):
    import app_ctx  # XXX

    if _configure_graph_progress():
        params._buids_graph_progress = True

    if getattr(params, 'locked', False):
        lock_path = os.path.join(core_config.misc_root(), YA_MAKE_LOCK_FILE)
        with YaMakeLock(lock_path, app_ctx.display):
            return _do_ya_make(params, app_ctx)
    return _do_ya_make(params, app_ctx)


def _run_build_with_warming_manifest(builder):
    """Save final PUT outcomes after runner teardown, keeping interrupted runs incomplete."""
    try:
        exit_code = builder.go()
        # go() has joined upload workers and released build roots.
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


def _do_ya_make(params, app_ctx):
    with contextlib.ExitStack() as resources:
        return _do_ya_make_impl(params, app_ctx, resources)


def _can_export_graph(opts):
    if not (
        getattr(opts, 'full_ymake_configure', False)
        and opts.use_distbuild
        and opts.build_threads == 0
        and opts.save_context_to
        and opts.save_graph_to
    ):
        return False
    if (
        opts.custom_context
        or opts.custom_json
        or opts.dump_graph
        or opts.show_command
        or opts.list_tests
        or opts.bazel_remote_warming
        or opts.bazel_remote_warming_manifest
        or opts.yt_replace_result
        or opts.dist_cache_evict_cached
        or opts.frepkage_target_uid
        or opts.force_create_frepkage
        or opts.stat_only_report_file
        or opts.cache_stat
        or opts.bazel_remote_store
        or opts.yt_store_refresh_on_read
        or opts.yt_local_max_nodes_per_core
        or getattr(opts, 'dump_graph_execution_cost', None)
        or getattr(opts, 'graph_stat_path', None)
        or getattr(opts, 'run_tagged_tests_on_sandbox', False)
    ):
        return False
    if app_config.in_house:
        from yalibrary import diagnostics

        if diagnostics.is_active():
            return False
    return True


def _do_ya_make_impl(params, app_ctx, resources):
    from devtools.ya.build import ya_make

    stand = None
    if app_config.in_house:
        from devtools.ya.build import pr_beta

        stand = pr_beta.select(params, os.environ)

    distbuild_mock = None
    if distbuild_mock_data_dir := os.environ.get(distbuild_mock_data_dir_env):
        from devtools.ya.build.distbuild_mock import DistbuildMock

        distbuild_mock = DistbuildMock(distbuild_mock_data_dir)

    monitoring_stage_started('ya_make_handler')
    context_generating_stage = stager.start('context_generating')

    if not params.custom_context:
        with stager.scope("build_graph_cache_configuration"):
            ya_make.configure_build_graph_cache_dir(app_ctx, params)

    # XXX
    if getattr(params, 'make_context_on_distbuild_only', False) or getattr(params, 'make_context_only', False):
        from devtools.ya.build.remote import remote_graph_generator

        remote_graph_generator.generate(params, app_ctx)
        context_generating_stage.finish()
        monitoring_stage_finished('ya_make_handler')
        return 0

    graph_output = None
    # XXX
    if getattr(params, 'make_context_on_distbuild', False):
        from devtools.ya.build.remote import remote_graph_generator

        context = remote_graph_generator.generate(params, app_ctx)
        builder = context.builder
    elif params.custom_context:
        context = ya_make.BuildContext.load_file(params, app_ctx)
        builder = context.builder
    else:
        if _can_export_graph(params):
            directory = resources.enter_context(tempfile.TemporaryDirectory(prefix='ya-graph-output-'))
            filename = 'graph.json.uc' if os.fspath(params.save_graph_to).endswith('.uc') else 'graph.json'
            graph_output = os.path.join(directory, filename)
        builder = ya_make.YaMake(params, app_ctx, graph_output=graph_output)
        context = None

    if context is not None:
        resources.callback(context.close)
    resources.callback(suite_storage.close_collections, builder.ctx.tests, builder.ctx.stripped_tests)

    context_generating_stage.finish()

    if stand is not None and builder.ctx.threads and pr_beta.wants_execution(params):
        # The local runner consumes server-provided result records and downloads
        # artifacts. Neither operation belongs to the beta execution contract.
        if builder.ctx.configure_errors:
            raise RuntimeError('Beta graph configuration failed; no build was submitted')
        return stand.run(builder.ctx, params, app_ctx.display)

    exit_code = 0
    if getattr(params, 'save_context_to', None) is None:
        with stager.scope('build'):
            exit_code = _run_build_with_warming_manifest(builder)
        if builder.misc_build_info_dir:
            with stager.scope('dump_results'):
                context = context or ya_make.BuildContext(builder)
                _dump_results(builder, context.owners)
    else:
        stager.start('save_context')
        with stager.scope('create_build_context'):
            context = context or ya_make.BuildContext(builder)

        context_json = context.save()
        graph_to_save = context_json.pop('graph')

        # UC uses 16 MiB blocks. Limit the number of blocks waiting for compression.
        compression_threads = max(1, min(params.ya_threads or 1, 3))
        with ucopen(params.save_context_to, mode="wb", threads=compression_threads) as context_file:
            sjson.dump(context_json, context_file)

        if graph_to_save is None and graph_output is not None:
            with open(graph_output, 'rb') as source, open(params.save_graph_to, 'wb') as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
        else:
            with ucopen(params.save_graph_to, mode="wb", threads=compression_threads) as graph_file:
                sjson.dump(graph_to_save, graph_file)

        stager.finish('save_context')

    monitoring_stage_finished('ya_make_handler')

    if distbuild_mock:
        distbuild_mock.close()

    return 0 if params.ignore_nodes_exit_code else exit_code
