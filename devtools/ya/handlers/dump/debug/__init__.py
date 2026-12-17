import datetime
import itertools
import logging
import os
import stat
import tempfile
import typing

import exts.hashing
import exts.fs
import exts.archive
import exts.yjson
import zstandard

from devtools.ya.build.build_opts import SandboxAuthOptions
from devtools.ya.build.larry_diagnostics import sanitize_saved_report

from devtools.ya.core.yarg import (
    Options,
    SingleFreeArgConsumer,
    SetValueHook,
    ArgConsumer,
    SetConstValueHook,
    ArgsValidatingException,
    UsageExample,
)
from devtools.ya.core.yarg import OptsHandler
from devtools.ya.core.common_opts import DumpDebugCommonOptions, EventLogFileOptions, ShowHelpOptions, ToolsOptions
import devtools.ya.core.config
import devtools.ya.core.logger
import devtools.ya.core.yarg.help_level
import devtools.ya.handlers.dump.reproducer as reproducer

import yalibrary.evlog as evlog_lib

from pathlib import Path

try:
    from . import dump_upload
except ImportError:
    dump_upload = None

from yalibrary.debug_store.processor import DumpItem, DumpProcessor, bundle_relative_path

import devtools.ya.app

DEFAULT_TMP_YA_PATH = '.ya/'
DEFAULT_ARC_ROOT_PATH = '/arcadia/'

PARAMS_KEYS_TO_EXCLUDE_SAVING = [
    'yt_dir',
    'arc_root',
    'bld_dir',
    'bld_root',
    'custom_build_directory',
    'docker_config_path',
]  # TODO: лучше не исключать то что мы знаем, а включать. Так мы не сломаемся от добавления нового


class PathInfo(typing.NamedTuple):
    key: str
    path: Path


class DumpDebugProcessingOptions(Options):
    def __init__(self):
        self.dump_debug_choose = None
        self.dry_run = False
        self.upload = True
        self.resource_owner = None

    @staticmethod
    def consumer():
        return [
            SingleFreeArgConsumer(
                hook=SetValueHook('dump_debug_choose'),
                help='Choose item for processing',
                required=False,
            ),
            ArgConsumer(
                ['--no-upload'],
                help="Do not upload to sandbox",
                hook=SetConstValueHook('upload', False),
                visible=devtools.ya.core.yarg.help_level.HelpLevel.ADVANCED,
            ),
            ArgConsumer(
                ['--dry-run'],
                help="Collect the selected bundle locally without uploading it to Sandbox",
                hook=SetConstValueHook('dry_run', True),
                visible=devtools.ya.core.yarg.help_level.HelpLevel.BASIC,
            ),
            ArgConsumer(
                ['--resource-owner'],
                help="Sandbox resource owner",
                hook=SetValueHook('resource_owner'),
                visible=devtools.ya.core.yarg.help_level.HelpLevel.ADVANCED,
            ),
        ]

    def postprocess(self):
        if not self.dump_debug_choose:
            return

        if self.dump_debug_choose == "last":
            self.dump_debug_choose = 1

        try:
            self.dump_debug_choose = int(self.dump_debug_choose)
            assert self.dump_debug_choose >= 0
        except BaseException:
            raise ArgsValidatingException(
                "Item must be non-positive number or `last`, not {}".format(self.dump_debug_choose)
            )


def get_ymake_args(json_data: dict[str, str], key_nums: set[str]) -> set[str]:
    all_args: set[str] = set()
    for key in key_nums:
        try:
            run_block = json_data[f"ymake_run_{key}"].get("run", {})
            if (args_list := run_block.get("args")) and isinstance(args_list, list):
                all_args.update(args_list)
        except AttributeError:
            continue

    return all_args


def extract_pathes(args: set[str], start_dir: str, arc_root: str) -> list[PathInfo]:
    results: list[PathInfo] = []
    for arg in args:
        if not isinstance(arg, str):
            continue
        parts = arg.split(',')
        for part in parts:
            clean_part = part.strip()
            if '/' not in clean_part or clean_part.startswith('-') or clean_part.startswith('http'):
                continue

            if start_dir in clean_part and arc_root not in clean_part:
                full_path = Path(clean_part)
                if full_path.exists():
                    key = full_path.name if full_path.name else clean_part
                    path_info = PathInfo(key, full_path)
                    results.append(path_info)

    return results


def do_dump_debug(params):
    import app_ctx

    evlog = getattr(app_ctx, "evlog", None)

    if evlog is None:
        app_ctx.display.emit_message("[[bad]]Event log not found in app context[[rst]]")
        return -1

    proc = DumpProcessor(path=params.dump_debug_path, evlog=evlog)

    if not proc:
        app_ctx.display.emit_message("[[bad]]Could not find bundles[[rst]]")
        return -1

    if params.dump_debug_choose is None:
        for i, item in enumerate(proc):
            index = len(proc) - i
            try:
                app_ctx.display.emit_message("{}: {}".format(index, item))
            except Exception as e:
                app_ctx.display.emit_message("[[bad]]Error while print item #{}: {}[[rst]]".format(index, e))
        return

    try:
        item: DumpItem = proc[params.dump_debug_choose]
    except IndexError:
        app_ctx.display.emit_message("[[bad]]Wrong bundle number[[rst]]")
        return -1

    if params.dump_debug_choose != 1:
        logging.warning("You have chosen not the last item, some files may have been changed")

    app_ctx.display.emit_message("Will be processed: [[imp]]{}[[rst]]".format(item))

    app_ctx.display.emit_status("Processing...")
    # Здесь я неявно полагаюсь на то, что ya сохраняет logs и evlogs в чанки по дням:
    # https://a.yandex-team.ru/arc_vcs/devtools/ya/yalibrary/file_log/__init__.py?rev=e0fc01eaad7f9b59cfd26f78727ac2ba6b500265
    # https://a.yandex-team.ru/arc_vcs/devtools/ya/yalibrary/evlog/__init__.py?rev=d7174b2ea0b2b98cdaa5badb2b5e051df0718bda#L15
    # Если это поведение изменится — нужно править и здесь.
    # TODO: В идеале нужно вынести работу с чанками в отдельную библиотеку
    _LOG_DIR_NAME_FMT = '%Y-%m-%d'

    misc_root = Path(devtools.ya.core.config.misc_root())
    today = datetime.datetime.now()
    yesterday = today - datetime.timedelta(days=1)

    additional_paths = [
        (
            "{}_from_{}".format(folder, chunk.strftime(_LOG_DIR_NAME_FMT)),
            misc_root / folder / chunk.strftime(_LOG_DIR_NAME_FMT),
        )
        for folder, chunk in itertools.product(('logs', 'evlogs'), (today, yesterday))
    ]

    evlog_dirs = [path for key, path in additional_paths if key.startswith('evlogs_from_')]
    item.load()

    larry_report = item.debug_bundle_data.get('larry_diagnostics')
    if larry_report is not None:
        try:
            from devtools.ya.build.larry_service.diagnostics import collect
        except ModuleNotFoundError as error:
            if error.name not in ('devtools.ya.build.larry_service', 'devtools.ya.build.larry_service.diagnostics'):
                raise
            item.debug_bundle_data['larry_diagnostics'] = sanitize_saved_report(larry_report)
        else:
            from devtools.ya.core import sec

            suppressions = sec.mine_suppression_filter(item.debug_bundle_data)
            item.debug_bundle_data['larry_diagnostics'] = collect(larry_report, suppressions=suppressions)

    _decompress_evlog_if_needed(item)

    # Store all tools_cache logs

    tools_cache_root = item.debug_bundle_data.get('tools_cache_root', None)
    if tools_cache_root and os.path.exists(tools_cache_root):
        additional_paths.extend(_discovery_folder(tools_cache_root, "fallback.log", "tools_cache_log"))

    # Store all build_cache logs

    build_cache_root = item.debug_bundle_data.get('build_cache_root', None)
    if build_cache_root and os.path.exists(build_cache_root):
        additional_paths.extend(_discovery_folder(build_cache_root, "fallback.log", "build_cache_log"))
        additional_paths.extend(_discovery_folder(build_cache_root, "blobs.log", "build_cache_blobs_log"))

    for additional_item in ["changelist_store", "coding_agent_misc_dir", "coding_agent_log_file"]:
        additional_path = item.debug_bundle_data.get(additional_item, None)
        if additional_path and Path(additional_path).exists():
            additional_paths.append((additional_item, Path(additional_path)))

    # Store files and dirs from params
    move_paths = []
    # TODO: В теории, внутри value может быть list[str] с путями, но потребности обрабатывать такое у нас сейчас нет
    filtered_params = item.debug_bundle_data['params'].copy()
    for key in PARAMS_KEYS_TO_EXCLUDE_SAVING:
        filtered_params.pop(key, None)

    pathes: list[PathInfo] = extract_pathes(
        filtered_params,
        start_dir='/',
        arc_root=getattr(app_ctx.params, 'arc_root', DEFAULT_ARC_ROOT_PATH),
    )

    for path_info in pathes:
        if path_info.path.exists():
            additional_paths.append((path_info.key, path_info.path))

    try:
        repro_manager = reproducer.Reproducer(item)
        fully_restored_repo, path, makefile_path = repro_manager.prepare_reproducer()
        additional_paths.append(("reproducer", path))
        move_paths.append((makefile_path, Path("/Makefile")))

        ymake_call_nums = repro_manager.get_ymake_run_keys()
        args = get_ymake_args(item.debug_bundle_data, key_nums=ymake_call_nums)
        all_pathes = extract_pathes(
            args=args,
            start_dir=getattr(app_ctx.params, 'dump_debug', {}).get('cache_dir', DEFAULT_TMP_YA_PATH),
            arc_root=getattr(app_ctx.params, 'arc_root', DEFAULT_ARC_ROOT_PATH),
        )
        for path_info in all_pathes:
            if path_info.path.exists():
                additional_paths.append((path_info.key, path_info.path))

    except Exception as exc:
        logging.debug("Failed to gather reproducer due to exception", exc_info=exc)
        path = None
        fully_restored_repo = False
        move_paths = None

    item.process(
        additional_paths,
        is_last=params.dump_debug_choose == 1,
        move_paths=move_paths,
        path_to_repro=path,
        fully_restored_repo=fully_restored_repo,
        sanitize_copies=lambda root, copies: _sanitize_bundle_evlogs(
            root, copies, evlog_dirs, (item.path, item.debug_bundle_data.get('evlog_file'))
        ),
    )

    # In OPENSOURCE version we do not upload anything and just create archive file
    if dump_upload is None or not params.upload:
        working_dir = str(item.workdir)
        try:
            archive_filename = 'dump_debug.tar.zst'
            archive_path = os.path.join(os.getcwd(), archive_filename)
            folder_to_archive = working_dir
            logging.debug('Archiving folder %s', folder_to_archive)
            exts.archive.create_tar([folder_to_archive], archive_path, compression_filter=exts.archive.ZSTD)
            app_ctx.display.emit_message('Archive created: [[imp]]{}[[rst]]'.format(archive_filename))
            logging.debug("Remove workdir %s", item.workdir)
            exts.fs.ensure_removed(working_dir)
        finally:
            if not params.dry_run:
                logging.debug("Remove %s", item.workdir)
                exts.fs.ensure_removed(working_dir)
        return 0

    dump_upload.upload(item, params, app_ctx)
    return 0


def _sanitize_bundle_evlogs(workdir, copies, directories, selected):
    workdir_real = workdir.resolve()

    def in_workdir(path):
        try:
            return path.resolve().is_relative_to(workdir_real)
        except (OSError, RuntimeError):
            return False

    def copied_path(source, kind):
        if not isinstance(source, (str, os.PathLike)) or not source:
            return None
        relative = bundle_relative_path(source)
        info = copies.get(str(relative), {})
        if info.get('type') != kind or info.get('status') not in ('OK', 'ERROR'):
            return None
        if os.path.abspath(info['original_path']) != os.path.abspath(source):
            return None
        candidate = workdir / relative
        if in_workdir(candidate):
            return candidate

    copied_evlogs = set(filter(None, (copied_path(path, 'file') for path in selected)))
    for directory in directories:
        if copied := copied_path(directory, 'dir'):
            copied_evlogs.update(copied.rglob('*'))
    for path in sorted(copied_evlogs):
        if not in_workdir(path) or path.is_symlink() or not path.is_file():
            continue
        temporary = None
        try:
            # Directory copies preserve permissions. Make only the staging
            # parent writable so the sanitized copy can replace the original.
            parent = path.parent
            mode = parent.stat().st_mode
            if not mode & stat.S_IWUSR:
                parent.chmod(stat.S_IMODE(mode) | stat.S_IWUSR)
            # Windows will refuse to replace or remove a read-only file.
            if os.name == 'nt':
                mode = path.stat().st_mode
                if not mode & stat.S_IWUSR:
                    path.chmod(stat.S_IMODE(mode) | stat.S_IWUSR)
            has_records = False
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                temporary = Path(file.name)
                compressed = evlog_lib.is_compressed(str(path))
                stream = zstandard.ZstdCompressor(level=1).stream_writer(file, closefd=False) if compressed else file
                with stream:
                    for record in evlog_lib.EvlogReader(str(path)):
                        value = record.get('value')
                        if (
                            record.get('namespace') == 'dump_debug'
                            and isinstance(value, dict)
                            and value.get('key') == 'larry_diagnostics'
                        ):
                            report = value.get('value')
                            if not isinstance(report, dict):
                                continue
                            value['value'] = sanitize_saved_report(report)
                        stream.write((exts.yjson.dumps(record) + '\n').encode())
                        has_records = True
            if not has_records and path.stat().st_size:
                raise ValueError('Nonempty evlog contains no readable records')
            temporary.replace(path)
        except Exception:
            # The bundle must not retain an unsanitized copy after a read or write failure.
            path.unlink()
            logging.warning("Omitting unreadable event log from debug bundle: %s", path.name)
            yield path
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _decompress_evlog_if_needed(item):
    path = item.path

    if not path:
        return

    path_as_str = str(path)
    if not evlog_lib.is_compressed(path_as_str):
        return

    decompressed_evlog_filepath = os.path.splitext(path_as_str)[0]
    if os.path.exists(decompressed_evlog_filepath):
        return

    evlog_reader = evlog_lib.EvlogReader(path_as_str)
    with open(decompressed_evlog_filepath, "a+") as fout:
        for record in evlog_reader:
            fout.write(exts.yjson.dumps(record) + '\n')


def _discovery_folder(tools_cache_root, base_name, item_key):
    for item_ in os.listdir(tools_cache_root):  # type: str
        if item_.startswith(base_name):
            index = item_[len(base_name) :] or "0"
            yield ("{}_{}".format(item_key, index), Path(tools_cache_root) / item_)


debug_handler = OptsHandler(
    action=devtools.ya.app.execute(action=do_dump_debug, respawn=devtools.ya.app.RespawnType.OPTIONAL),
    description="List saved ya runs or collect and upload a selected run's diagnostic bundle for troubleshooting",
    opts=[
        DumpDebugCommonOptions(),
        DumpDebugProcessingOptions(),
        EventLogFileOptions(),
        SandboxAuthOptions(),
        ShowHelpOptions(),
        ToolsOptions(),
    ],
    visible=True,
    examples=[
        UsageExample('{prefix} last', 'Collect and upload the latest diagnostic bundle for troubleshooting'),
        UsageExample('{prefix} 3', 'Collect and upload the third-latest diagnostic bundle'),
        UsageExample('{prefix}', 'List saved runs without collecting or uploading a bundle'),
        UsageExample('{prefix} last --dry-run', 'Collect the latest bundle locally without uploading it'),
    ],
)
