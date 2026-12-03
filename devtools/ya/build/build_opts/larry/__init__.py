import sys

import app_config

from devtools.ya.core import yarg
from devtools.ya.core.yarg import groups

SYNC_ADDRESS = 'sync:'


def is_grpc_address(address: str | None) -> bool:
    return address is not None and address.startswith(('grpc:', 'sync:'))


def validate_yt_publication_selection(address, options):
    if not getattr(options, 'yt_store', False) or getattr(options, 'yt_readonly', True):
        return
    if not address.startswith('sync:'):
        raise yarg.ArgsValidatingException('YT publication requires an isolated sync Larry address')
    if getattr(options, 'yt_store_crit', None) is not None:
        raise yarg.ArgsValidatingException('Critical YT failure policies are not supported with Larry publication')
    if (
        getattr(options, 'yt_replace_result_yt_upload_only', False)
        or getattr(options, 'yt_store_codec', None) == 'no_data'
    ):
        raise yarg.ArgsValidatingException('Metadata-only Yndexer uploads are not supported with Larry')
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
    max_file_size = getattr(options, 'dist_cache_max_file_size', 0)
    if type(max_file_size) is not int or not 0 <= max_file_size < 2**64:
        raise yarg.ArgsValidatingException('--dist-cache-max-file-size must be a nonnegative 64-bit size for Larry')


class LarryOptions(yarg.Options):
    def __init__(self):
        super().__init__()
        self.larry_addr = None
        self.larry_requested_addr = None
        self.larry_local_cache = True
        self.larry_proactive_update_interval = 86400
        # Additional exact names; the adapter retains its built-in defaults.
        self.larry_environment_whitelist = []
        self.larry_test_environment_whitelist = []

    @staticmethod
    def consumer():
        return [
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
                hook=yarg.SetValueHook('larry_addr'),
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
            yarg.ConfigConsumer('larry_local_cache'),
            yarg.ConfigConsumer('larry_proactive_update_interval'),
            yarg.ConfigConsumer('larry_betta_addr', hook=yarg.SetValueHook('larry_addr')),
            yarg.ConfigConsumer('larry_environment_whitelist'),
            yarg.ConfigConsumer('larry_test_environment_whitelist'),
        ]

    def postprocess(self):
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
        if self.larry_addr is None:
            return

        if sys.platform == 'win32' and self.larry_addr == 'local:':
            self.larry_requested_addr = self.larry_addr
            self.larry_addr = 'sync:'

        # Validate the selected runner before graph construction: otherwise distbuild
        # silently wins dispatch, and local-runner limits can be silently ignored.
        # Keep Larry compatibility here, using yarg's merged, processed options.
        if getattr(params, 'use_distbuild', False):
            raise yarg.ArgsValidatingException('--larry-runner cannot be combined with --dist')

        validate_yt_publication_selection(self.larry_addr, params)

        if self.larry_addr == SYNC_ADDRESS and sys.platform not in ('linux', 'darwin', 'win32'):
            raise yarg.ArgsValidatingException('A Larry sync address without a path requires Linux, macOS or Windows')

        if getattr(params, 'yt_store', False) and not is_grpc_address(self.larry_addr):
            # SetValueHook tracks CLI, environment and config assignments even
            # when the explicitly supplied value equals a built-in default.
            yt_overrides = ['yt_proxy', 'yt_dir', 'yt_proxy_role', 'yt_token', 'yt_token_path']
            if any(getattr(params, f'_{name}_counter', 0) for name in yt_overrides):
                raise yarg.ArgsValidatingException('Per-build YT settings require a gRPC Larry address')

        unsupported = (
            ('--lld-threads', getattr(params, 'lld_threads', None) is not None),
            # SetValueHook counts CLI, environment and config assignments, including
            # explicit zero/default values; automatic LTO defaults are not requests.
            ('--link-threads', bool(getattr(params, '_link_threads_counter', 0))),
            ('--memory-limit', getattr(params, 'memory_limit', None) is not None),
            ('--bazel-remote-warming-manifest', getattr(params, 'bazel_remote_warming_manifest', None) is not None),
        )
        for option, requested in unsupported:
            if requested:
                raise yarg.ArgsValidatingException(f'{option} is not supported with Larry')

        if getattr(params, 'bazel_remote_warming', False) and any(
            getattr(params, name, False)
            for name in ('run_tagged_tests_on_sandbox', 'frepkage_target_uid', 'force_create_frepkage')
        ):
            raise yarg.ArgsValidatingException(
                'Larry Bazel warming cannot dispatch tests to Sandbox or prepare test packages'
            )

        validate_bazel_publication_selection(self.larry_addr, params)
