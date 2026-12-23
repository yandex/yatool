import os
import functools
import sys
import logging
import typing
from collections.abc import Callable

from devtools.ya.build.graph_description import GraphNodeUid
import devtools.ya.test.const as test_consts
from exts.fs import get_file_size
import exts.fs
from library.python.windows import on_win, RETRIABLE_FILE_ERRORS
import exts.archive

import yalibrary.worker_threads as worker_threads
import yalibrary.runner.fs
from yalibrary.runner.result_store import DIRECTORY_FLAGS

from yalibrary.runner.tasks.enums import WorkerPoolType

if typing.TYPE_CHECKING:
    import yalibrary.runner.patterns


logger = logging.getLogger(__name__)


type ResultArtifacts = dict[GraphNodeUid, list[dict]]


TARED_NONE = 0
TARED_DIR = 1
TARED_NODIR = 2

TARED_KIND_STR_MAP = {
    'dir': TARED_DIR,
    'nodir': TARED_NODIR,
}


def str_to_tared_kind(tared_kind_str):
    return TARED_KIND_STR_MAP.get(tared_kind_str, TARED_NONE)


def archives_to_extract(node: dict) -> list[str]:
    """Select archives for delivery without changing the graph used for cache publication."""
    if node.get('node-type') == test_consts.NodeType.TEST and node.get('kv', {}).get(
        test_consts.FORWARDED_TEST_ARCHIVES_KEY
    ):
        return []
    return node.get('tared_outputs', [])


def _untared_path(path):
    exts = ['.tar', '.tar.zstd']
    for ext in exts:
        if path.endswith(ext):
            new_path = path[: -len(ext)]
            if new_path:
                return new_path
    return path + '_unpacked'


class ResultNodeTask(object):
    node_type = 'ResultNode'
    worker_pool_type = WorkerPoolType.BASE

    def __init__(
        self,
        node,
        ctx,
        callback,
        need_output,
        output_result,
        need_symlinks,
        symlink_result,
        suppress_outputs_conf,
        install_result,
        bin_result,
        lib_result,
        res,
        need_test_trace_file,
        provider=None,
    ):
        self._ok = True
        self._node = node
        self._ctx = ctx
        self._callback = callback
        self._build_root = None
        self._need_output = need_output
        self._output_result = output_result
        self._need_symlinks = need_symlinks
        self._suppress_outputs_conf = suppress_outputs_conf
        self._symlink_result = symlink_result
        self._install_result = install_result
        self._bin_result = bin_result
        self._lib_result = lib_result
        self._res = res
        self._need_test_trace_file = need_test_trace_file

        self._provider = provider
        logger.debug("ResultsNodeTask for %s created (provider=%s)", self._node.uid, self._provider)

    @staticmethod
    def _wrap_os_error(func: Callable[..., str], built: str, output: str, **kwargs) -> str | None:
        try:
            return func(built, output, **kwargs)
        except Exception as exc:
            import errno

            if isinstance(exc, OSError) and exc.errno in (
                errno.EEXIST,
                errno.ENOENT,
            ):
                logger.debug('Concurrent processing of result %s from %s', output, built)
            elif on_win() and isinstance(exc, WindowsError) and exc.winerror in RETRIABLE_FILE_ERRORS:
                logger.debug('Concurrent processing of result %s from %s', output, built)
            else:
                raise

    @staticmethod
    def _make_output(built: str, output: str, tared: bool) -> None:
        if tared:
            exts.archive.extract_from_tar(built, output, apply_mtime=True)
        else:
            if os.path.exists(output) and os.path.isdir(output):
                logger.warning("Not creating hardlink to %s: %s exists and is a directory", built, output)
                return

            yalibrary.runner.fs.make_hardlink(built, output, retries=1, prepare=True)
            built_file_size = get_file_size(built)
            output_file_size = get_file_size(output)
            if built_file_size != output_file_size:
                logger.warning('File %s size mismatch: expected %d got %d', output, built_file_size, output_file_size)

    def _is_suppressed_output(self, path: str) -> bool:
        default_suppress_outputs = self._suppress_outputs_conf['default_suppress_outputs']
        add_result = self._suppress_outputs_conf['add_result']
        suppress_outputs = self._suppress_outputs_conf['suppress_outputs']
        return (
            any([path.endswith(x) for x in default_suppress_outputs])
            and not any([path.endswith(x) for x in add_result])
        ) or any([path.endswith(x) for x in suppress_outputs])

    # exts.fs.ensure_removed and shutil.rmtree remove whole trees. A result
    # snapshot must retain suppressed paths at any depth, so inspect each entry.
    # On POSIX the same walk uses directory descriptors to avoid following links.
    def _prepare_directory(self, path: str, result_path: str) -> None:
        """Remove previous results while leaving explicitly suppressed paths untouched."""
        exts.fs.create_dirs(path)
        with os.scandir(path) as entries:
            for entry in entries:
                child_result_path = os.path.join(result_path, entry.name)
                if self._is_suppressed_output(child_result_path):
                    continue
                if os.path.isjunction(entry.path):
                    os.rmdir(entry.path)
                elif entry.is_dir(follow_symlinks=False):
                    self._prepare_directory(entry.path, child_result_path)
                    if not os.listdir(entry.path):
                        os.rmdir(entry.path)
                else:
                    exts.fs.ensure_removed(entry.path)

    def _reset_directory(self, directory_fd: int, result_path: str) -> None:
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                child_result_path = os.path.join(result_path, entry.name)
                if self._is_suppressed_output(child_result_path):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    child_fd = os.open(entry.name, DIRECTORY_FLAGS, dir_fd=directory_fd)
                    try:
                        self._reset_directory(child_fd, child_result_path)
                        if not os.listdir(child_fd):
                            os.rmdir(entry.name, dir_fd=directory_fd)
                    finally:
                        os.close(child_fd)
                else:
                    os.unlink(entry.name, dir_fd=directory_fd)

    def _make_directory_output(
        self,
        _built: str,
        output: str,
        _tared: bool,
        *,
        result_path: str,
        replace_snapshot: bool,
        directory_fd: int | None = None,
    ) -> None:
        if directory_fd is not None:
            if replace_snapshot:
                self._reset_directory(directory_fd, result_path)
        elif replace_snapshot:
            self._prepare_directory(output, result_path)
        else:
            exts.fs.create_dirs(output)

    def _process_output(
        self,
        output: str,
        pat: "yalibrary.runner.patterns.Patterns",
        tared_kind: int = TARED_NONE,
        legacy_install: bool = False,
        legacy_bin_dir: bool = False,
        legacy_lib_dir: bool = False,
    ) -> bool:
        if not output.startswith('$(B'):
            return False

        built = pat.fill(output)

        if not os.path.isfile(built):
            logger.debug('Cannot build target %s', output)
            # self.err[output].append([])
            return False

        if tared_kind == TARED_DIR:
            output = _untared_path(output)

        path = pat.fill(output.replace('$(BUILD_ROOT)', ''))
        return self._publish_result(
            built,
            path,
            action=self._make_output,
            tared_kind=tared_kind,
            legacy_install=legacy_install,
            legacy_bin_dir=legacy_bin_dir,
            legacy_lib_dir=legacy_lib_dir,
        )

    def _process_directory(
        self, output: str, pat: "yalibrary.runner.patterns.Patterns", *, replace_snapshot: bool = True
    ) -> bool:
        if not output.startswith('$(B'):
            return False

        built = pat.fill(output)
        path = pat.fill(output.replace('$(BUILD_ROOT)', ''))
        return self._publish_result(
            built,
            path,
            action=functools.partial(self._make_directory_output, result_path=path, replace_snapshot=replace_snapshot),
            directory=True,
            replace_snapshot=replace_snapshot,
        )

    def _publish_result(
        self,
        built: str,
        path: str,
        *,
        action: Callable[[str, str, bool], None],
        directory: bool = False,
        replace_snapshot: bool = False,
        tared_kind: int = TARED_NONE,
        legacy_install: bool = False,
        legacy_bin_dir: bool = False,
        legacy_lib_dir: bool = False,
    ) -> bool:
        result = {}

        if self._need_test_trace_file and built.endswith('ytest.report.trace'):
            result['trace_file'] = built

        tared = tared_kind != TARED_NONE
        tared_nodir = tared_kind == TARED_NODIR

        if not self._is_suppressed_output(path):
            # Persistent output on demand
            if self._need_output:
                if directory:
                    result['artifact'] = self._output_result.put_directory(
                        built, path, target_action=action, replace_existing=replace_snapshot
                    )
                else:
                    result['artifact'] = self._wrap_os_error(
                        self._output_result.put,
                        built,
                        path,
                        action=action,
                        forced_existing_dir_removal=tared,
                        tared=tared,
                        tared_nodir=tared_nodir,
                    )

            # Output for symlinks
            if self._need_symlinks:
                if directory:
                    result['symlink'] = self._symlink_result.put_directory(
                        built, path, target_action=action, replace_existing=replace_snapshot
                    )
                else:
                    result['symlink'] = self._wrap_os_error(
                        self._symlink_result.put,
                        built,
                        path,
                        target_action=action,
                        forced_existing_dir_removal=tared,
                        tared=tared,
                        tared_nodir=tared_nodir,
                    )

            if legacy_install:
                self._wrap_os_error(
                    self._install_result.put,
                    built,
                    path,
                    action=action,
                    forced_existing_dir_removal=tared,
                )

            if legacy_bin_dir:
                self._wrap_os_error(
                    self._bin_result.put,
                    built,
                    path,
                    action=action,
                    forced_existing_dir_removal=tared,
                )

            if legacy_lib_dir:
                self._wrap_os_error(
                    self._lib_result.put,
                    built,
                    path,
                    action=action,
                    forced_existing_dir_removal=tared,
                )

        self._res[self._node.uid].append(result)

        return True

    def __call__(self, deps):
        for x in [self._provider] if self._provider else deps:
            if hasattr(x, 'build_root') and x.build_root.ok:
                pat = self._ctx.patterns.sub()
                pat['BUILD_ROOT'] = x.build_root.path
                self._build_root = x.build_root.path

                bin_target = self._node.target_properties.get('module_type') == 'bin'
                so_target = self._node.target_properties.get('module_type') == 'so'
                union_target = self._node.target_properties.get('module_type') == 'bundle'
                legacy_install = (bin_target or so_target or union_target) and self._ctx.opts.install_dir
                legacy_bin_dir = bin_target and self._ctx.opts.generate_bin_dir
                legacy_lib_dir = so_target and self._ctx.opts.generate_lib_dir

                # A directory result is a snapshot. Reset its destination before
                # copying files, so artifacts removed by the next run cannot survive.
                # Archive-backed hints already reset their tree during extraction.
                replace_snapshot = (
                    bool(self._node.dir_outputs)
                    and not self._node.stable_dir_outputs
                    and not any(x.build_root.dir_outputs_archive_map.values())
                )
                files = x.build_root.snapshot_result_output() if replace_snapshot else x.build_root.result_output
                empty_directories = x.build_root.empty_dir_outputs

                if replace_snapshot:
                    directories = sorted(
                        self._node.dir_outputs,
                        key=lambda directory: len(os.path.normpath(pat.fill(directory)).split(os.sep)),
                    )
                    for directory in directories:
                        self._ok &= self._process_directory(directory, pat)

                tared_outputs = self._node.tared_outputs
                for o in files:
                    if o not in tared_outputs:
                        self._ok &= self._process_output(
                            o,
                            pat,
                            legacy_install=legacy_install,
                            legacy_bin_dir=legacy_bin_dir,
                            legacy_lib_dir=legacy_lib_dir,
                        )
                    else:
                        self._ok &= self._process_output(
                            o, pat, str_to_tared_kind(self._node.kv.get('tared_kind', 'dir'))
                        )

                # File results create their parents implicitly. Empty directory
                # outputs need the same stores and suppression rules, including
                # cache hits where the directory exists only in metadata.
                # The declared roots have already been reset. Stale metadata
                # must not remove files published above.
                for directory in empty_directories:
                    self._ok &= self._process_directory(directory, pat, replace_snapshot=False)

                x.build_root.dec()

                break
        else:
            self._ok = False
        self._callback(
            {
                'uid': self._node.uid,
                'status': 0 if self._ok else 1,
                'build_root': self._build_root,
                'result_node': True,
            }
        )
        logger.debug("Result node %s processed successfully: %s", self._node.uid, self._ok)

    def __str__(self):
        return 'Result({})'.format(str(self._node))

    def res(self):
        return worker_threads.ResInfo(io=1)

    def status(self):
        tags = ['[[alt1]]RESULT[[rst]]']
        if not self._ok:
            tags.append('[[bad]]FAILED[[rst]]')

        return self._node.fmt(tags)

    def prio(self):
        return sys.maxsize

    def short_name(self):
        return 'result[{}]'.format(self._node.kv.get('p', '??'))
