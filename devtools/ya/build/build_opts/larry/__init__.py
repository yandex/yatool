import os
import sys

import app_config

from devtools.ya.build.build_opts.larry.channel import ManagedChannel
from devtools.ya.core import yarg
from devtools.ya.core.yarg import groups
from devtools.ya.core.yarg.consumers import Consumer

SYNC_ADDRESS = 'sync:'


def is_grpc_address(address: str | None) -> bool:
    return address is not None and address.startswith(('grpc:', 'sync:'))


def _validate_publication_file_size(options: object) -> None:
    max_file_size = getattr(options, 'dist_cache_max_file_size', 0)
    if isinstance(max_file_size, bool) or not isinstance(max_file_size, int) or not 0 <= max_file_size < 2**64:
        raise yarg.ArgsValidatingException(
            '--dist-cache-max-file-size must be a nonnegative 64-bit size for Larry publication'
        )


def validate_yt_publication_selection(address, options):
    if not getattr(options, 'yt_store', False) or getattr(options, 'yt_readonly', True):
        return
    if not address.startswith('sync:'):
        raise yarg.ArgsValidatingException('YT publication requires an isolated sync Larry address')
    _validate_publication_file_size(options)
    warming = getattr(options, 'yt_local_warming_runner', 'classic') == 'larry-sync'
    if not warming:
        if getattr(options, 'yt_store_crit', None) is not None:
            raise yarg.ArgsValidatingException('Critical YT failure policies are not supported with Larry publication')
        if (
            getattr(options, 'yt_replace_result_yt_upload_only', False)
            or getattr(options, 'yt_store_codec', None) == 'no_data'
        ):
            raise yarg.ArgsValidatingException('Metadata-only Yndexer uploads are not supported with Larry')
    elif getattr(options, 'yt_store_codec', None) == 'no_data' and not getattr(
        options, 'yt_replace_result_yt_upload_only', False
    ):
        raise yarg.ArgsValidatingException('no_data requires explicit Yndexer upload-only selection')
    if getattr(options, 'clear_build', False):
        raise yarg.ArgsValidatingException('Forced execution cannot be combined with YT publication')


def validate_bazel_publication_selection(address: str | None, options: object) -> None:
    if getattr(options, 'bazel_remote_readonly', True):
        return
    if not app_config.in_house:
        raise yarg.ArgsValidatingException('--bazel-remote-put is not supported with Larry')
    if not getattr(options, 'bazel_remote_store', False):
        raise yarg.ArgsValidatingException('--bazel-remote-put requires --bazel-remote-store with Larry')
    if not (address or '').startswith(SYNC_ADDRESS):
        raise yarg.ArgsValidatingException('--bazel-remote-put requires an isolated sync Larry address')
    if getattr(options, 'clear_build', False):
        raise yarg.ArgsValidatingException('Forced execution cannot be combined with Bazel publication')
    _validate_publication_file_size(options)


class _SetLarryRunnerFromCli(yarg.SetValueHook):
    def __call__(self, options: yarg.Options, address: str) -> None:
        super().__call__(options, address)
        options._larry_runner_from_cli = True


class YtLocalWarmingRunnerOptions(yarg.Options):
    def __init__(self) -> None:
        super().__init__()
        self.yt_local_warming_runner = 'classic'

    @staticmethod
    def consumer() -> list[Consumer]:
        return [
            yarg.ArgConsumer(
                ['--yt-local-warming-runner'],
                help='Choose classic or isolated Larry after local/DistBuild warming selection',
                hook=yarg.SetValueHook('yt_local_warming_runner', values=['classic', 'larry-sync']),
                group=groups.LARRY_OPT_GROUP,
                visible=yarg.HelpLevel.INTERNAL,
            ),
            yarg.ConfigConsumer('yt_local_warming_runner'),
        ]

    def postprocess(self) -> None:
        if self.yt_local_warming_runner not in ('classic', 'larry-sync'):
            raise yarg.ArgsValidatingException('yt_local_warming_runner must be classic or larry-sync')


class LarryOptions(YtLocalWarmingRunnerOptions):
    def __init__(self) -> None:
        super().__init__()
        self.larry_addr = None
        self.use_larry = None
        self.larry_managed_channel = ManagedChannel.BETA
        self._larry_runner_from_cli = False
        self.yt_local_warming_report = None
        self.bazel_warming_repair_root: str | None = None
        self.larry_requested_addr = None
        self.larry_local_cache = True
        self.larry_proactive_update_interval = 86400
        # Additional exact names; the adapter retains its built-in defaults.
        self.larry_environment_whitelist = []
        self.larry_test_environment_whitelist = []

    @staticmethod
    def consumer() -> list[Consumer]:
        return YtLocalWarmingRunnerOptions.consumer() + [
            yarg.ArgConsumer(
                ['--yt-local-warming-report'],
                help='Stream local Larry warming outcomes as JSON lines to this file',
                hook=yarg.SetValueHook('yt_local_warming_report'),
                group=groups.LARRY_OPT_GROUP,
                visible=yarg.HelpLevel.INTERNAL,
            ),
            yarg.ConfigConsumer('yt_local_warming_report'),
            yarg.ArgConsumer(
                ['--larry-runner'],
                help=(
                    'Select a Larry runner. '
                    'On Linux, macOS (Apple Silicon) and Windows, sync: runs one gRPC build '
                    'with the Larry release pinned by the checkout. '
                    'With YT enabled, explicit proxy/directory/role settings from flags, environment or config '
                    '(including values equal to defaults) require a gRPC address. '
                    'Legacy JSON services also reject explicit credentials. '
                    'sync:<path> runs a gRPC child. '
                    'On Windows, local: and sync: select a one-shot gRPC build. '
                    'These YT restrictions do not apply with --no-yt-store. '
                    'See devtools/ya/build/larry_client/README.md for YT profile compatibility.'
                ),
                hook=_SetLarryRunnerFromCli('larry_addr'),
                group=groups.LARRY_OPT_GROUP,
                visible=yarg.HelpLevel.INTERNAL,
            ),
            yarg.ArgConsumer(
                ['--larry-no-local-cache'],
                help='Omit local artifact caching in Larry; retain configured remote caches',
                hook=yarg.SetConstValueHook('larry_local_cache', False),
                group=groups.LARRY_OPT_GROUP,
                visible=False,
            ),
            yarg.ArgConsumer(
                ['--bazel-warming-repair-root'],
                help='Export finalized results from a forced local Larry repair build into a fresh private directory.',
                hook=yarg.SetValueHook('bazel_warming_repair_root'),
                group=groups.LARRY_OPT_GROUP,
                visible=yarg.HelpLevel.INTERNAL,
            ),
            yarg.ConfigConsumer('larry_local_cache'),
            yarg.ConfigConsumer('larry_proactive_update_interval'),
            yarg.ConfigConsumer('use_larry'),
            yarg.ConfigConsumer('larry_betta_addr', hook=yarg.SetValueHook('larry_addr')),
            yarg.ConfigConsumer('larry_environment_whitelist'),
            yarg.ConfigConsumer('larry_test_environment_whitelist'),
        ]

    def postprocess(self) -> None:
        super().postprocess()
        if self.yt_local_warming_report is not None and (
            not isinstance(self.yt_local_warming_report, str) or not self.yt_local_warming_report
        ):
            raise yarg.ArgsValidatingException('yt_local_warming_report must be a nonempty path')
        if self.yt_local_warming_report is not None and self.yt_local_warming_runner != 'larry-sync':
            raise yarg.ArgsValidatingException('yt_local_warming_report requires the larry-sync warming runner')
        if self.use_larry is not None and not self._larry_runner_from_cli:
            if not isinstance(self.use_larry, str):
                raise yarg.ArgsValidatingException('use_larry must be a Larry runner address')
            self.larry_addr = self.use_larry
            self.larry_managed_channel = ManagedChannel.STABLE
        if self.larry_addr is not None and self.larry_addr.startswith('grpc-sync:'):
            raise yarg.ArgsValidatingException('Use sync: to run a Larry gRPC subprocess')
        if type(self.larry_proactive_update_interval) is not int or self.larry_proactive_update_interval < 0:
            raise yarg.ArgsValidatingException('larry_proactive_update_interval must be nonnegative integer seconds')
        for option in ('larry_environment_whitelist', 'larry_test_environment_whitelist'):
            names = getattr(self, option)
            if not isinstance(names, list) or any(
                not isinstance(name, str) or not name or '=' in name or '\x00' in name for name in names
            ):
                raise yarg.ArgsValidatingException(f'{option} must be a list of valid environment names')

    def postprocess2(self, params: yarg.Options) -> None:
        root = getattr(params, 'bazel_warming_repair_root', None)
        if root is not None and (
            not app_config.in_house
            or sys.platform != 'linux'
            or not (self.larry_addr or '').startswith(SYNC_ADDRESS)
            or not os.path.isabs(root)
            or not getattr(params, 'clear_build', False)
            or getattr(params, 'bazel_remote_store', False)
            or getattr(params, 'yt_store', False)
        ):
            raise yarg.ArgsValidatingException(
                'Bazel repair export requires a private absolute directory and forced Linux Larry sync without remote caches'
            )
        if self.larry_addr is None:
            return

        if sys.platform == 'win32' and self.larry_addr == 'local:':
            self.larry_requested_addr = self.larry_addr
            self.larry_addr = 'sync:'

        validate_local_runner(self.larry_managed_channel.client_address(self.larry_addr), params)


def validate_local_runner(address, params):
    # Used early for the global selector and after estimation for local warming.
    # Validate merged options before dispatch can silently ignore local limits.
    if getattr(params, 'use_distbuild', False):
        raise yarg.ArgsValidatingException('--larry-runner cannot be combined with --dist')

    validate_yt_publication_selection(address, params)

    if address == SYNC_ADDRESS and sys.platform not in ('linux', 'darwin', 'win32'):
        raise yarg.ArgsValidatingException('A Larry sync address without a path requires Linux, macOS or Windows')

    if (
        sys.platform.startswith('linux')
        and not is_grpc_address(address)
        and getattr(params, 'set_nice_value_explicit', False)
    ):
        raise yarg.ArgsValidatingException('--nice requires a grpc: or sync: Larry address')

    if getattr(params, 'yt_store', False) and not is_grpc_address(address):
        # SetValueHook tracks CLI, environment and config assignments even
        # when the explicitly supplied value equals a built-in default.
        yt_overrides = ['yt_proxy', 'yt_dir', 'yt_proxy_role', 'yt_token', 'yt_token_path']
        if any(getattr(params, f'_{name}_counter', 0) for name in yt_overrides):
            raise yarg.ArgsValidatingException('Per-build YT settings require a gRPC Larry address')

    if getattr(params, 'link_threads_explicit', False):
        link_threads = params.link_threads
        if (
            not getattr(params, 'link_threads_value_valid', True)
            or type(link_threads) is not int
            or not 0 <= link_threads <= 4294967295
        ):
            raise yarg.ArgsValidatingException('--link-threads requires a non-negative integer fitting uint32')

    unsupported = (
        ('--lld-threads', getattr(params, 'lld_threads', None) is not None),
        ('--memory-limit', getattr(params, 'memory_limit', None) is not None),
    )
    for option, requested in unsupported:
        if requested:
            raise yarg.ArgsValidatingException(f'{option} is not supported with Larry')

    manifest_requested = getattr(params, 'bazel_remote_warming_manifest', None) is not None
    if manifest_requested:
        if sys.platform != 'linux' or not address.startswith(SYNC_ADDRESS):
            raise yarg.ArgsValidatingException('A Bazel warming manifest with Larry requires Linux sync')
        if getattr(params, 'yt_local_warming_runner', 'classic') != 'classic':
            raise yarg.ArgsValidatingException('A Bazel warming manifest requires the explicit Larry runner')
        if getattr(params, 'bazel_remote_warming_persistence_config', None) is not None:
            raise yarg.ArgsValidatingException('Inline Bazel warming persistence is not supported with Larry')

    if (manifest_requested or getattr(params, 'bazel_remote_warming', False)) and any(
        getattr(params, name, False)
        for name in ('run_tagged_tests_on_sandbox', 'frepkage_target_uid', 'force_create_frepkage')
    ):
        raise yarg.ArgsValidatingException(
            'Larry Bazel warming cannot dispatch tests to Sandbox or prepare test packages'
        )

    validate_bazel_publication_selection(address, params)
