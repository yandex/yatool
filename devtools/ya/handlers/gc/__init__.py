import glob
import os
import logging
import sys
import time

import devtools.ya.app
import devtools.ya.core.yarg
import devtools.ya.core.common_opts
import devtools.ya.core.config as cc
import devtools.ya.build.ya_make as ym
from exts import fs
from devtools.ya.core.common_opts import CustomBuildRootOptions
from devtools.ya.build.build_opts import LocalCacheOptions, parse_size_arg, parse_timespan_arg
from devtools.ya.yalibrary.singleton_lock.resource import ResourceLock
from library.python.windows import on_win
from yalibrary.fetcher.registry_install import tool_cache_lock_path
from yalibrary.runner import result_store
import yalibrary.toolscache as tc

logger = logging.getLogger(__name__)


def _to_size_in_gb(size):
    try:
        return int(float(size) * 1024 * 1024 * 1024)
    except ValueError:
        pass

    return parse_size_arg(size)


def _to_size_in_mb(size):
    try:
        return int(float(size) * 1024 * 1024)
    except ValueError:
        pass

    return parse_size_arg(size)


def _to_timespan_in_hours(timespan):
    try:
        return int(float(timespan) * 60 * 60)
    except ValueError:
        pass

    return parse_timespan_arg(timespan)


class CollectCacheOptions(LocalCacheOptions):
    def __init__(self):
        super().__init__()
        self.object_size_limit = None
        self.age_limit = None
        self.symlinks_ttl = 0
        self.clear_snowden = False

    def consumer(self):
        return super().consumer(strip_controls_visibility=False) + [
            devtools.ya.core.yarg.ArgConsumer(
                ['--size-limit'],
                help='Strip build cache to size (in GiB if not set explicitly)',
                hook=devtools.ya.core.yarg.SetValueHook(
                    'cache_size',
                    transform=_to_size_in_gb,
                    default_value=lambda x: str(_to_size_in_gb(x) * 1.0 / 1024 / 1024 / 1024),
                ),
                group=devtools.ya.core.yarg.BULLET_PROOF_OPT_GROUP,
                visible=False,
            ),
            devtools.ya.core.yarg.ArgConsumer(
                ['--object-size-limit'],
                help='Strip build cache from large objects (in MiB if not set explicitly)',
                hook=devtools.ya.core.yarg.SetValueHook('object_size_limit', transform=_to_size_in_mb),
                group=devtools.ya.core.yarg.BULLET_PROOF_OPT_GROUP,
            ),
            devtools.ya.core.yarg.ArgConsumer(
                ['--age-limit'],
                help='Strip build cache from old objects (in hours if not set explicitly)',
                hook=devtools.ya.core.yarg.SetValueHook('age_limit', transform=_to_timespan_in_hours),
                group=devtools.ya.core.yarg.BULLET_PROOF_OPT_GROUP,
            ),
            devtools.ya.core.yarg.ArgConsumer(
                ['--clear-snowden'],
                help='Also remove Snowden telemetry cache (unsent events will be lost)',
                hook=devtools.ya.core.yarg.SetConstValueHook('clear_snowden', True),
                group=devtools.ya.core.yarg.BULLET_PROOF_OPT_GROUP,
            ),
        ]


class GarbageCollectionYaHandler(devtools.ya.core.yarg.CompositeHandler):
    def __init__(self):
        devtools.ya.core.yarg.CompositeHandler.__init__(
            self, description='Clean local build cache and old build directories'
        )
        self['cache'] = devtools.ya.core.yarg.OptsHandler(
            action=devtools.ya.app.execute(action=do_cache, respawn=devtools.ya.app.RespawnType.OPTIONAL),
            description='Strip build cache and old build directories',
            opts=[
                devtools.ya.core.common_opts.ShowHelpOptions(),
                CollectCacheOptions(),
                CustomBuildRootOptions(),
                devtools.ya.core.common_opts.AuthOptions(),
            ],
            visible=True,
        )


class FilterBySize:
    def __init__(self, size_limit):
        self.size_limit = size_limit
        self.total_size = 0
        self._items = {}

    def __call__(self, item):
        if item.uid in self._items:
            return False
        size = item.size
        self.total_size += size
        self._items[item.uid] = item
        return self.total_size < self.size_limit


class FilterByObjectSize:
    def __init__(self, size_limit):
        self.size_limit = size_limit

    def __call__(self, item):
        return item.size < self.size_limit


class FilterByAge:
    def __init__(self, age_limit):
        self.age_limit = age_limit
        self.now = time.time()

    def __call__(self, item):
        return item.timestamp > self.now - self.age_limit


def _truncate_file(path):
    try:
        flags = os.O_WRONLY | os.O_TRUNC
        if hasattr(os, 'O_NOFOLLOW'):
            flags |= os.O_NOFOLLOW
        file_descriptor = os.open(path, flags)
        os.close(file_descriptor)
    except OSError:
        logger.debug('Failed to truncate log %s', path, exc_info=True)


def _clean_dir_selectively(logs, file_dir, file_name, truncate_suffixes=()):
    current_log = os.path.join(file_dir, file_name) if file_dir else ''
    try:
        for date_name in os.listdir(logs):
            date_dir = os.path.join(logs, date_name)
            if os.path.islink(date_dir) or not os.path.isdir(date_dir):
                if date_dir != current_log:
                    fs.remove_tree_safe(date_dir)
                continue

            try:
                entries = os.listdir(date_dir)
            except OSError:
                logger.debug('Failed to inspect log directory %s', date_dir, exc_info=True)
                continue

            for entry in entries:
                path = os.path.join(date_dir, entry)
                if path == current_log:
                    continue
                if (
                    truncate_suffixes
                    and entry.endswith(truncate_suffixes)
                    and not os.path.islink(path)
                    and os.path.isfile(path)
                ):
                    _truncate_file(path)
                    continue
                fs.remove_tree_safe(path)

            try:
                if not os.listdir(date_dir):
                    os.rmdir(date_dir)
            except OSError:
                logger.debug('Failed to remove log directory %s', date_dir, exc_info=True)
    except OSError as e:
        logger.debug('Cleaning %s root failed %s', logs, e)


def _truncate_legacy_snowden_logs():
    snowden_root = os.path.join(cc.misc_root(), 'snowden')
    if os.path.islink(snowden_root):
        return
    for store_dir in glob.iglob(os.path.join(snowden_root, 'v*')):
        if os.path.islink(store_dir) or not os.path.isdir(store_dir):
            continue
        path = os.path.join(store_dir, 'snowden_daemon.log')
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        _truncate_file(path)


def _clean_logs():
    logger.debug('Cleaning logs root')

    try:
        import app_ctx

        file_dir, file_name = os.path.split(app_ctx.file_log)
    except Exception as e:
        file_dir, file_name = ('', '')
        logger.debug('Log name was not obtained %s', e)

    _clean_dir_selectively(cc.logs_root(), file_dir, file_name, truncate_suffixes=('.snowden.log',))


def _clean_evlogs():
    logger.debug('Cleaning evlogs root')

    try:
        import app_ctx

        file_dir, file_name = os.path.split(app_ctx.evlog._fileobj.name)
    except Exception as e:
        file_dir, file_name = ('', '')
        logger.debug('Log name was not obtained %s', e)

    evlogs = os.path.join(cc.misc_root(), 'evlogs')
    _clean_dir_selectively(evlogs, file_dir, file_name)


def _clean_log_viewer_cache():
    logger.debug('Cleaning log viewer cache root')
    fs.remove_tree_safe(os.path.join(cc.misc_root(), 'log_viewer'))


def _clean_tools():
    running_ya_bin_dir = os.path.dirname(sys.argv[0])
    base_running_ya_bin_dir = os.path.basename(running_ya_bin_dir).replace('_d', '')
    tool_root = cc.tool_root()
    tools_dir = os.path.dirname(tool_root)
    cache_lock_path = str(tool_cache_lock_path(tool_root))
    errors = 0
    for i in os.listdir(tools_dir):
        full_path = os.path.join(tools_dir, i)
        if full_path == cache_lock_path:
            continue
        if i == 'v4':
            if len(glob.glob(os.path.join(full_path, '*.corrupted'))) == 0:
                tc.unlock_all()
                continue
            else:
                errors += 1
        elif full_path == running_ya_bin_dir:
            continue
        elif full_path == tool_root:
            try:
                # The shared guard covers both managed S3 generations and adopted legacy tools.
                with ResourceLock(cache_lock_path).hold(write=True, blocking=False) as idle:
                    if idle:
                        logger.debug('Cleaning tool cache %s', full_path)
                        fs.remove_tree_safe(full_path)
                    else:
                        logger.info('Keeping tool cache %s while an S3 tool is in use or being installed', full_path)
            except OSError:
                errors += 1
                logger.warning('Cannot lock tool cache %s for cleanup', full_path, exc_info=True)
            continue
        elif os.path.isfile(full_path):
            try:
                if os.path.getsize(full_path) < 1024 * 100:
                    with open(full_path) as f:
                        if base_running_ya_bin_dir in f.read():
                            continue
            except Exception:
                errors += 1
        logger.debug('Cleaning tool %s', full_path)
        fs.remove_tree_safe(full_path)
    return errors


def do_cache(opts):
    build_root = opts.custom_build_directory or cc.build_root()
    cache_factory = ym.CacheFactory(opts)

    cache = None
    try:
        cache = cache_factory.get_local_cache_instance(build_root)
    except Exception:
        logger.exception("While initializing cache")

    lock = ym.make_lock(opts, build_root, write_lock=True)

    with lock:
        if opts.cache_stat:
            import app_ctx

            if not cache:
                app_ctx.display.emit_message("Cache not initialized, can't show stats")
            else:
                cache.analyze(app_ctx.display)
            errors = 0
        else:
            errors = _do_collect_cache(cache, build_root, opts)

        if cache:
            cache.flush()

        logger.debug(
            "ya gc stats %s",
            {
                'cache_size': opts.cache_size,
                'object_size_limit': opts.object_size_limit,
                'age_limit': opts.age_limit,
                'symlinks_ttl': opts.symlinks_ttl,
                'errors': errors,
            },
        )


def _do_collect_cache(cache, build_root, opts):
    _truncate_legacy_snowden_logs()
    _rm_tree('Cleaning tmp root', cc.tmp_path())
    _rm_tree('Cleaning pycache root', cc.pycache_path())
    if getattr(opts, 'clear_snowden', False):
        _rm_tree('Cleaning snowden root', os.path.join(cc.misc_root(), 'snowden'))
    _rm_tree('Cleaning build root', os.path.join(build_root, 'build_root'))
    _rm_tree('Cleaning conf root', os.path.join(build_root, 'conf'))
    _rm_tree('Cleaning misc conf root', os.path.join(cc.misc_root(), 'conf'))

    errors = _clean_tools()

    _rm_tree('Cleaning tmp root', os.path.join(cc.misc_root(), 'tmp'))

    _clean_logs()
    _clean_evlogs()
    _clean_log_viewer_cache()

    if not on_win():
        logger.debug('Cleaning symres')
        symres_dir = os.path.join(build_root, 'symres')
        src_dir = cc.find_root(fail_on_error=False) or ""
        if os.path.isdir(symres_dir):
            logger.debug('Cleaning symres %s for %s, ttl=%s', symres_dir, src_dir, opts.symlinks_ttl)
            result_store.SymlinkResultStore(symres_dir, src_dir).sieve(
                state=None, ttl=opts.symlinks_ttl, cleanup=opts.symlinks_ttl == 0
            )

    if hasattr(cache, '_store_path'):
        for build_dir in os.listdir(os.path.join(build_root, 'cache')):
            full_path = os.path.join(build_root, 'cache', build_dir)
            if cache._store_path == full_path:
                if len(glob.glob(os.path.join(full_path, '*.corrupted'))) == 0:
                    continue
                else:
                    errors += 1
            logger.debug('Cleaning cache directory %s', full_path)
            fs.remove_tree_safe(full_path)

    if opts.cache_size is not None and opts.object_size_limit is None and opts.age_limit is None:
        logger.debug('Cleaning for total size %s', opts.cache_size)
        if hasattr(cache, 'strip'):
            cache.strip(FilterBySize(opts.cache_size))
        elif hasattr(cache, 'strip_total_size'):
            cache.strip_total_size(float(opts.cache_size))

        from yalibrary.toolscache import tc_force_gc

        tc_force_gc(opts.cache_size)

    if opts.object_size_limit is not None:
        logger.debug('Cleaning for object size %s', opts.object_size_limit)
        if hasattr(cache, 'strip'):
            cache.strip(FilterByObjectSize(opts.object_size_limit))
        elif hasattr(cache, 'strip_max_object_size'):
            cache.strip_max_object_size(opts.object_size_limit)

    if opts.age_limit is not None:
        logger.debug('Cleaning for age %s', opts.age_limit)
        if hasattr(cache, 'strip'):
            cache.strip(FilterByAge(opts.age_limit))
        elif hasattr(cache, 'strip_max_age'):
            cache.strip_max_age(opts.age_limit)

    return errors


def _rm_tree(desc: str, path: str) -> None:
    logger.debug(f'{desc} {path}')
    fs.remove_tree_safe(path)
