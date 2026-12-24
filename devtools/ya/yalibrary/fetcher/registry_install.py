"""Install one S3 tool selector and expose complete local generations to its launcher."""

import contextlib
import enum
import errno
import functools
import hashlib
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO

from requests import exceptions as request_errors

import devtools.libs.universal_fetcher.py as universal_fetcher
from devtools.libs.yaplatform.python.platform_map import get_resource_dir_name
from devtools.ya.core.config import launch
from devtools.ya.yalibrary import process_identity
from devtools.ya.yalibrary.singleton_lock.resource import ResourceLock
from exts import http_client
from exts.path2 import platform_executable
from yalibrary import user_agent
from yalibrary.fetcher import tool_registry
from yalibrary.fetcher.cache_helper import installed
from yalibrary.fetcher.common import BINARY
from yalibrary.fetcher.resource_fetcher import fetch_resource_if_need
from yalibrary.fetcher.ufetcher import UFetcherDownloader, UnableToFetchError

logger = logging.getLogger(__name__)

_LOCK_TIMEOUT = 600
INSTALL_WAIT_TIMEOUT = 300
_INSTALL_EXIT_GRACE = 3
_MAX_RESOLUTIONS = 10
_RETRY_DELAYS = (1, 2, 4)
_INTEGRITY_ERRORS = (http_client.BadMD5Exception, universal_fetcher.IntegrityError)
_BOOTSTRAP_TIMEOUT = 15
_UNSUPPORTED_USE_LOCK = {errno.ENOTSUP, errno.ENOSYS, errno.ENOLCK, getattr(errno, 'EOPNOTSUPP', errno.ENOTSUP)}
_REQUEST_ENV = 'YA_INTERNAL_TOOL_REGISTRY_INSTALL'


class RetriableFetchError(UnableToFetchError):
    """The registry installer owns the retry budget for this HTTP failure."""


class _RegistryHttpDownloader(UFetcherDownloader):
    """Use the native HTTP transport for one registry download attempt."""

    def __init__(self, timeout_ms: int, *args):
        timeout_ms = max(1, min(30_000, timeout_ms))
        http = universal_fetcher.HttpConfig(
            universal_fetcher.HttpParams(
                user_agent=user_agent.make_user_agent(prefix='universal_fetcher'),
                connect_timeout_ms=timeout_ms,
                socket_timeout_ms=timeout_ms,
            ),
            universal_fetcher.RetryPolicy(max_retry_count=0, initial_delay_ms=0),
        )
        config = universal_fetcher.FetchersConfig(http).build()
        super().__init__(universal_fetcher.UniversalFetcher(config, logger), *args)

    @staticmethod
    def handle_error(res_info: dict) -> None:
        try:
            UFetcherDownloader.handle_error(res_info)
        except UnableToFetchError as error:
            result = res_info.get('last_attempt', {}).get('result', {})
            if result.get('status') == universal_fetcher.RETRIABLE_ERROR and 'error' in result:
                raise RetriableFetchError(str(error)) from error
            raise


class RegistryInstallError(RuntimeError):
    mute = True


class RegistryInstallTimeout(RegistryInstallError):
    """The operation exhausted its installation budget."""


def _remaining_time(tool: str, deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RegistryInstallTimeout(f'Timed out waiting for {tool} installation')
    return remaining


def installation_deadline() -> float:
    """Use the native process age so ordinary startup consumes the same budget."""
    started_at = process_identity.get_process_start_time()
    elapsed = max(0, time.time() - started_at) if started_at is not None else 0
    return time.monotonic() + INSTALL_WAIT_TIMEOUT - elapsed


class InstallationWatchdog:
    """Keep the acquisition limit even when network IO or process cleanup stalls."""

    def __init__(self, tool: str, deadline: float) -> None:
        self.tool = tool
        self.deadline = deadline
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self.arm()

    def arm(self) -> None:
        def expire() -> None:
            with self._lock:
                if self._timer is timer:
                    os._exit(1)

        with self._lock:
            timer = threading.Timer(max(0, self.deadline + _INSTALL_EXIT_GRACE - time.monotonic()), expire)
            timer.daemon = True
            self._timer = timer
            timer.start()

    def check(self) -> None:
        _remaining_time(self.tool, self.deadline)

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None


class DetachedWorkerExited(RegistryInstallError):
    """The installer disappeared before reporting a result, so the caller may take over."""


class RetriableRegistryInstallError(RegistryInstallError):
    """Network attempts ended without a usable installation."""


class InstallMode(enum.StrEnum):
    SYNC = 'sync'
    ASYNC = 'async'


class UpdateResult(enum.StrEnum):
    READY = 'ready'
    BUSY = 'busy'


@dataclass(frozen=True, kw_only=True)
class RegistryRequest:
    root: str
    bottle: str
    platforms: list[str]
    query: dict
    resource_id: str | None = None
    legacy_info_path: str | None = None
    binname: str | None = None
    strip_prefix: int | None = None
    executable: tuple[str, ...] | None = None
    update_interval: int | None = None
    frozen: bool = False

    @property
    def version(self) -> str:
        return self.resource_id or self.query.get('attributes', {}).get('version', 'latest')

    def has_executable(self, root: Path) -> bool:
        if self.executable is None:
            return True
        executable = os.fspath(root.joinpath(*self.executable))
        return os.path.isfile(platform_executable(executable))

    def resolve(self, deadline: float) -> tool_registry.Resource | None:
        if self.resource_id is not None:
            return tool_registry.get_resource(self.resource_id, deadline=deadline)
        return tool_registry.find_resource(self.bottle, self.query, self.platforms, deadline=deadline)


class InstallationReport:
    """Let an updater report its result or its timeout once, even if IO is still active."""

    def __init__(
        self, tool: str, request: RegistryRequest, mode: InstallMode, role: str, emit: Callable[[dict], None]
    ) -> None:
        self._emit = emit
        self._start = time.monotonic()
        self._fields = dict(tool=tool, bottle=request.bottle, version=request.version, mode=mode.value, role=role)
        self._lock = threading.Lock()
        self._sent = False

    def __call__(self, event: dict) -> None:
        with self._lock:
            if self._sent:
                return
            self._sent = True
        try:
            self._emit({**self._fields, **event})
        except Exception:
            logger.debug('Cannot report S3 tool registry installation', exc_info=True)

    def timeout(self) -> None:
        self(
            {
                'result': 'timeout',
                'error': RegistryInstallTimeout.__name__,
                'duration_ms': int((time.monotonic() - self._start) * 1000),
            }
        )


@dataclass(frozen=True, kw_only=True)
class _LocalVersion:
    resource_id: int
    identity: str
    path: Path
    generation: int = 0


@dataclass(frozen=True)
class _UseLease:
    cache: BinaryIO
    generation: BinaryIO

    def inherit_on_exec(self) -> None:
        for lease in (self.cache, self.generation):
            os.set_inheritable(lease.fileno(), True)


def tool_cache_lock_path(tool_root: str | Path) -> Path:
    """Keep the cleanup lock outside the tool cache directory it protects."""
    return Path(tool_root).with_name('.s3-registry.gc.lock')


class RegistryInstallation:
    def __init__(self, request: RegistryRequest) -> None:
        self.request = request
        key = asdict(request)
        # A checkout's legacy metadata path does not change the S3 selector.
        del key['legacy_info_path']
        del key['update_interval']
        del key['frozen']
        self._registry_identity = tool_registry.get_identity(request.bottle)
        key['registry'] = self._registry_identity
        selector = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        self.directory = Path(request.root) / '.s3-registry' / selector
        self._cache_lock = ResourceLock(tool_cache_lock_path(request.root))
        self._install_lock = ResourceLock(self.directory / '.install.lock')
        self._launch_lock = ResourceLock(self.directory / '.launch.lock')
        self._owner_path = self.directory / '.install.lock.owner.json'
        self._refresh_stamp = self.directory / '.last-refresh'
        self._error_path = self.directory / '.last-error'

    def fresh(self) -> bool:
        interval = self.request.update_interval
        if interval is None:
            return True  # A fixed resource ID needs no further network check while installed.
        try:
            last_refresh = self._refresh_stamp.stat().st_mtime
        except FileNotFoundError:
            if (legacy := self._legacy_info()) is None:
                return False
            _, last_refresh = legacy
        return time.time() - last_refresh < interval

    def last_error(self) -> str | None:
        try:
            return self._error_path.read_text()
        except OSError:
            return None

    def is_available(self, root: str) -> bool:
        return any(version.path == Path(root) for version in self._local_versions())

    @contextlib.contextmanager
    def hold_use(self, root: str, *, wait_deadline: float | None = None) -> Iterator[_UseLease | None]:
        # Always acquire the cache-wide guard before a selector or generation lock.
        deadline = time.monotonic() + _LOCK_TIMEOUT if wait_deadline is None else wait_deadline
        while True:
            with contextlib.ExitStack() as stack:
                try:
                    cache = stack.enter_context(self._cache_lock.hold_lease(blocking=False))
                    if cache is not None:
                        # A legacy ready resource can predate the selector's coordination directory.
                        self.directory.mkdir(parents=True, exist_ok=True)
                        generation = stack.enter_context(self._use_lock(Path(root)).hold_lease(blocking=False))
                except OSError as error:
                    if error.errno not in _UNSUPPORTED_USE_LOCK:
                        raise
                    raise RegistryInstallError(
                        f'Cannot safely launch {self.request.bottle}: the S3 tool cache at {self.request.root} '
                        'does not support shared file locks'
                    ) from error
                if cache is not None:
                    yield _UseLease(cache, generation) if generation is not None and self.is_available(root) else None
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RegistryInstallTimeout(f'Timed out waiting for the {self.request.bottle} S3 tool cache cleanup')
            time.sleep(min(0.1, remaining))

    def _use_lock(self, path: Path) -> ResourceLock:
        return ResourceLock(self.directory / f'.use-{path.name}.lock')

    @contextlib.contextmanager
    def hold_launch(self, root: str, *, wait_deadline: float) -> Iterator[bool]:
        """Check availability and serialize the final exec or spawn against revocation."""
        with self._hold_launch_guard(write=False, deadline=wait_deadline):
            yield self.is_available(root)

    @contextlib.contextmanager
    def _hold_launch_guard(self, *, write: bool, deadline: float) -> Iterator[None]:
        # Unlike the use lease this descriptor closes at exec. Keep S3 IO and cleanup outside this guard.
        while True:
            remaining = _remaining_time(self.request.bottle, deadline)
            with self._launch_lock.hold(write=write, blocking=False) as locked:
                if locked:
                    yield
                    return
            time.sleep(min(0.1, remaining))

    def retain_printed_path(self, root: str) -> None:
        """Preserve an exported generation after the calling process releases its lease."""
        path = Path(root)
        if path.parent == self.directory:
            try:
                self._printed(path).touch(exist_ok=True)
            except OSError as error:
                raise RegistryInstallError(f'Cannot preserve S3 tool path {root} for the caller') from error

    def _printed(self, path: Path) -> Path:
        return self.directory / f'.printed-{path.name}'

    @contextlib.contextmanager
    def _installation_owner(self, mode: InstallMode) -> Iterator[None]:
        """Expose a diagnostic PID only while this attempt owns the install lock."""
        temporary = self._owner_path.with_suffix('.json.tmp')
        try:
            temporary.unlink(missing_ok=True)
            with temporary.open('x') as out:
                json.dump({**process_identity.current(), 'mode': mode.value}, out)
            temporary.replace(self._owner_path)
        except OSError:
            logger.debug('Cannot record the S3 installation owner for %s', self.request.bottle, exc_info=True)
        try:
            yield
        finally:
            try:
                self._owner_path.unlink(missing_ok=True)
            except OSError:
                logger.debug('Cannot clear the S3 installation owner for %s', self.request.bottle, exc_info=True)

    def installation_owner(self) -> tuple[int, InstallMode] | None:
        """Read the live owner of this selector for progress messages."""
        try:
            record = json.loads(self._owner_path.read_text())
            if not isinstance(record, dict):
                return None
            mode = InstallMode(record.get('mode'))
            if process_identity.get_process_state(record) is process_identity.ProcessState.ALIVE:
                return record['pid'], mode
        except (OSError, ValueError, OverflowError):
            pass
        return None

    def local_roots(self) -> Iterator[str]:
        for version in self._local_versions():
            yield str(version.path)

    def _local_versions(self, *, include_revoked: bool = False) -> list[_LocalVersion]:
        versions: list[_LocalVersion] = []
        try:
            entries = tuple(self.directory.iterdir())
        except FileNotFoundError:
            entries = ()
        for entry in entries:
            fields = entry.name.split('-')
            if len(fields) == 3 and fields[0].isdecimal() and fields[1].isalnum() and fields[2].isdecimal():
                versions.append(
                    _LocalVersion(resource_id=int(fields[0]), identity=fields[1], path=entry, generation=int(fields[2]))
                )
        if not self.request.frozen and (legacy := self._legacy_info()) is not None:
            versions.append(legacy[0])
        return sorted(
            (
                version
                for version in versions
                if installed(version.path)
                and (
                    include_revoked
                    or (not self._revoked(version).exists() and self.request.has_executable(version.path))
                )
            ),
            key=lambda v: (v.resource_id, v.generation),
            reverse=True,
        )

    def _legacy_info(self) -> tuple[_LocalVersion, float] | None:
        if not self.request.legacy_info_path:
            return None
        try:
            info = json.loads(Path(self.request.legacy_info_path).read_text())
            if info['tool_registry_identity'] != self._registry_identity:
                return None
            resource_id = int(info['resource_id'])
            url, integrity = info['resource_url'], info['resource_integrity']
            last_refresh = float(info['update_time'])
        except (OSError, KeyError, ValueError, TypeError, OverflowError):
            return None
        if not tool_registry.owns_cached_resource(
            self.request.bottle, self.request.query, self.request.platforms, resource_id, url
        ):
            return None
        uri = _download_uri(url, integrity)
        path = Path(self.request.root) / get_resource_dir_name(uri, self.request.strip_prefix)
        version = _LocalVersion(resource_id=resource_id, identity=_resource_identity(uri), path=path)
        return version, last_refresh

    def _revoked(self, version: _LocalVersion) -> Path:
        return self.directory / f'.revoked-{version.resource_id}-{version.identity}-{version.generation}'

    def _rollback(self, resource_id: int, *, deadline: float) -> bool:
        versions = self._local_versions(include_revoked=True)
        newer = [version for version in versions if version.resource_id > resource_id]
        if newer:
            with self._hold_launch_guard(write=True, deadline=deadline):
                for version in newer:
                    self._revoked(version).touch(exist_ok=True)

        for version in versions:
            marker = self._revoked(version)
            if not marker.exists():
                continue
            if version.generation == 0:
                # Older HTTP cache entries are addressed by integrity and can be shared by
                # multiple tools. Revoke this selector's reference and let normal GC remove it.
                continue
            try:
                with self._use_lock(version.path).hold(write=True, blocking=False) as idle:
                    if not idle or self._printed(version.path).exists():
                        continue
                    with tempfile.TemporaryDirectory(prefix='.discard-', dir=self.directory) as trash:
                        version.path.rename(Path(trash) / 'payload')
            except FileNotFoundError:
                pass
            except OSError:
                # Windows can refuse renames while an executable is running. Keep it excluded
                # from local selection and retry removal the next time we confirm the rollback.
                logger.debug('Cannot delete revoked registry resource %s', version.path, exc_info=True)
            if not version.path.exists():
                marker.unlink(missing_ok=True)
        return bool(newer)

    def _install(self, resource_id: int, uri: str, deadline: float) -> None:
        identity = _resource_identity(uri)
        destination = self.directory / f'{resource_id}-{identity}-{time.time_ns()}'
        with tempfile.TemporaryDirectory(prefix='.install-', dir=self.directory) as staging:
            options = (
                {'install_params': (BINARY, True), 'binname': self.request.binname} if self.request.binname else {}
            )
            timeout_ms = int(1000 * _remaining_time(self.request.bottle, deadline))
            result = fetch_resource_if_need(
                None,
                staging,
                uri,
                strip_prefix=self.request.strip_prefix,
                downloader_factory=functools.partial(_RegistryHttpDownloader, timeout_ms),
                **options,
            )
            _remaining_time(self.request.bottle, deadline)
            payload = Path(result.where)
            if not self.request.has_executable(payload):
                raise RegistryInstallError('The S3 archive does not contain its declared executable')
            payload.rename(destination)

    def update(
        self,
        *,
        tool: str,
        mode: InstallMode,
        force_refetch: bool,
        wait_for_lock: bool,
        report: Callable[[dict], None],
        local_ready: Callable[[], bool] | None = None,
        on_contention: Callable[[], None] | None = None,
        wait_deadline: float | None = None,
        accept_peer: bool = True,
        retry: bool = True,
    ) -> UpdateResult:
        start = time.monotonic()
        event = {
            'tool': tool,
            'bottle': self.request.bottle,
            'mode': mode.value,
            'version': self.request.version,
            'attempts': 0,
        }
        deadline = min(start + _LOCK_TIMEOUT, wait_deadline) if wait_deadline is not None else start + _LOCK_TIMEOUT
        delays = iter(_RETRY_DELAYS if retry else ())
        bad_resources: set[tuple[int, str]] = set()
        previous_roots: set[Path] | None = None
        previous_refresh: int | None = None
        try:
            while True:
                first_attempt = event['attempts'] == 0
                ready = local_ready if first_attempt else None
                with self._hold_installation(tool, mode, wait_for_lock, deadline, ready, on_contention) as status:
                    if status is not None:
                        if status is UpdateResult.BUSY:
                            event['result'] = 'busy'
                        return status
                    if ready is not None and ready():
                        if mode is InstallMode.ASYNC:
                            event['result'] = 'cached'
                        return UpdateResult.READY
                    if previous_roots is not None:
                        refresh = self._refresh_token()
                        revalidated = refresh is not None and refresh != previous_refresh
                        peer = next(
                            (v for v in self._local_versions() if revalidated or v.path not in previous_roots), None
                        )
                        if peer is not None:
                            event.update(result='cached', cache_source='peer', resource_id=peer.resource_id)
                            if self.request.version == 'latest':
                                event['version'] = str(peer.resource_id)
                            return UpdateResult.READY

                    event['attempts'] += 1
                    try:
                        self._update_locked(
                            event, force_refetch=force_refetch, bad_resources=bad_resources, deadline=deadline
                        )
                    except Exception as error:
                        retriable = _is_retriable(error)
                        delay = next(delays, None) if retriable else None
                        if retry and isinstance(error, _INTEGRITY_ERRORS):
                            if len(bad_resources) < _MAX_RESOLUTIONS:
                                delay = 0
                            else:
                                error = RegistryInstallError('Too many S3 registry changes while installing a tool')
                        if delay is None or time.monotonic() + delay >= deadline:
                            self._record_error(error)
                            if retriable:
                                event['error'] = type(error).__name__
                                raise RetriableRegistryInstallError(
                                    f'Cannot install {tool} from the S3 tool registry ({type(error).__name__})'
                                ) from error
                            raise error
                        event['last_retry_error'] = type(error).__name__
                        if accept_peer and not force_refetch:
                            previous_roots = {version.path for version in self._local_versions()}
                            previous_refresh = self._refresh_token()
                    else:
                        self._refresh_stamp.touch()
                        self._error_path.unlink(missing_ok=True)
                        return UpdateResult.READY
                # The staging directory and both locks are released before the retry delay.
                if delay:
                    time.sleep(min(delay, max(0, deadline - time.monotonic())))
                    if time.monotonic() >= deadline:
                        raise RegistryInstallTimeout(f'Timed out before retrying {tool} installation')
        except KeyboardInterrupt:
            event.update(result='interrupted', error='KeyboardInterrupt')
            raise
        except Exception as error:
            event['result'] = 'timeout' if isinstance(error, RegistryInstallTimeout) else 'error'
            event.setdefault('error', type(error).__name__)
            logger.debug('S3 registry installation failed for %s', tool, exc_info=True)
            if isinstance(error, RegistryInstallError):
                raise
            raise RegistryInstallError(
                f'Cannot install {tool} from the S3 tool registry ({type(error).__name__})'
            ) from error
        finally:
            if 'result' in event:
                event['duration_ms'] = int((time.monotonic() - start) * 1000)
                try:
                    report(event)
                except Exception:
                    logger.debug('Cannot report S3 tool registry installation', exc_info=True)

    @contextlib.contextmanager
    def _hold_installation(
        self,
        tool: str,
        mode: InstallMode,
        wait_for_lock: bool,
        deadline: float,
        local_ready: Callable[[], bool] | None,
        on_contention: Callable[[], None] | None,
    ) -> Iterator[UpdateResult | None]:
        while time.monotonic() < deadline:
            if wait_for_lock and local_ready is not None and local_ready():
                yield UpdateResult.READY
                return
            with self._cache_lock.hold(blocking=False) as cache_available:
                if cache_available:
                    self.directory.mkdir(parents=True, exist_ok=True)
                    with self._install_lock.hold(write=True, blocking=False) as locked:
                        if locked:
                            with self._installation_owner(mode):
                                yield None
                            return
            if not wait_for_lock:
                yield UpdateResult.BUSY
                return
            if cache_available and on_contention is not None:
                on_contention()
            time.sleep(0.1)
        raise RegistryInstallTimeout(f'Timed out waiting for the {tool} S3 installation lock')

    def _record_error(self, error: Exception) -> None:
        reason = str(error) if isinstance(error, RegistryInstallError) else type(error).__name__
        temporary = self._error_path.with_suffix('.error.tmp')
        temporary.write_text(reason)
        temporary.replace(self._error_path)

    def _refresh_token(self) -> int | None:
        try:
            return self._refresh_stamp.stat().st_mtime_ns
        except FileNotFoundError:
            return None

    def _update_locked(
        self, event: dict, *, force_refetch: bool, bad_resources: set[tuple[int, str]], deadline: float
    ) -> None:
        for entry in self.directory.iterdir():
            if entry.name.startswith(('.install-', '.discard-')):
                shutil.rmtree(entry, ignore_errors=True)
        resource = self.request.resolve(deadline)
        _remaining_time(self.request.bottle, deadline)
        if resource is None or resource.resource_id is None or not resource.resource_id.isdecimal():
            raise RegistryInstallError(f'S3 registry has no valid resource for {self.request.bottle}')
        resource_id = int(resource.resource_id)
        event['resource_id'] = resource_id
        if resource.version:
            event['version'] = resource.version
        elif self.request.version == 'latest':
            event['version'] = str(resource_id)
        uri = _download_uri(resource.url, resource.integrity)
        identity = _resource_identity(uri)
        if (resource_id, identity) in bad_resources:
            raise RegistryInstallError('S3 registry resolution repeated after an integrity error')
        if self._rollback(resource_id, deadline=deadline):
            event['rollback'] = True
        if not force_refetch and any(
            version.resource_id == resource_id and version.identity == identity for version in self._local_versions()
        ):
            event['result'] = 'cached'
            return
        try:
            self._install(resource_id, uri, deadline)
        except _INTEGRITY_ERRORS:
            bad_resources.add((resource_id, identity))
            raise
        event['result'] = 'installed'


def _is_retriable(error: Exception) -> bool:
    if isinstance(error, request_errors.HTTPError) and error.response is not None:
        status = error.response.status_code
        return status in (408, 429) or 500 <= status < 600
    return isinstance(
        error, (RetriableFetchError, request_errors.Timeout, request_errors.ConnectionError)
    ) and not isinstance(error, request_errors.SSLError)


def _download_uri(url: str, integrity: str) -> str:
    return f'{url}#integrity={integrity}'


def _resource_identity(uri: str) -> str:
    return hashlib.sha256(uri.encode()).hexdigest()[:24]


class DetachedWorker:
    """Parent-side reader for the detached installer's one-shot result pipe."""

    def __init__(self, pipe: BinaryIO) -> None:
        self._pipe = pipe
        self._status: queue.SimpleQueue[UpdateResult | RegistryInstallError] = queue.SimpleQueue()
        self._reader_started = False

    def poll(self) -> UpdateResult | RegistryInstallError | None:
        """Return None while the result is pending so the caller can keep checking the cache."""
        if not self._reader_started:
            threading.Thread(target=self._read, daemon=True).start()
            self._reader_started = True
        try:
            return self._status.get_nowait()
        except queue.Empty:
            return None

    def _read(self) -> None:
        """Keep a lost installer distinct from a reported terminal installation error."""
        try:
            with self._pipe as pipe:
                status = pipe.readline().decode(errors='replace').rstrip('\n')
        except (OSError, ValueError):
            status = ''
        result: UpdateResult | RegistryInstallError
        try:
            result = UpdateResult(status)
        except ValueError:
            if status.startswith('retriable: '):
                result = RetriableRegistryInstallError(status.removeprefix('retriable: '))
            elif status.startswith('timeout: '):
                result = RegistryInstallTimeout(status.removeprefix('timeout: '))
            elif status.startswith('error: '):
                result = RegistryInstallError(status.removeprefix('error: '))
            else:
                result = DetachedWorkerExited('Detached S3 installer exited without a result')
        self._status.put(result)


def start_worker(
    request: RegistryRequest,
    *,
    tool: str,
    force_refetch: bool,
    report: bool,
    wait_deadline: float,
    accept_local: bool,
    accept_peer: bool = True,
) -> DetachedWorker:
    """Start a detached installer and return its result pipe once the bootstrap exits.

    Raise OSError if starting the installer fails or times out. Warm callers can use
    the local cache without waiting for installation. YA_TIMEOUT stays with the caller,
    so its watchdog cannot interrupt the detached update.
    """
    env = dict(os.environ)
    env.pop('YA_TIMEOUT', None)
    if report:
        env[launch.SOURCE_ENV] = f'{launch.source().value}:{sys.executable}'
    env['Y_PYTHON_ENTRY_POINT'] = 'yalibrary.fetcher.registry_install:bootstrap_main'
    env[_REQUEST_ENV] = json.dumps(
        dict(
            request=asdict(request),
            tool=tool,
            force_refetch=force_refetch,
            report=report,
            accept_local=accept_local,
            accept_peer=accept_peer,
            wait_deadline=wait_deadline,
        )
    )
    if time.monotonic() >= wait_deadline:
        raise OSError('The S3 installation deadline expired before starting the installer')
    bootstrap = subprocess.Popen(
        [sys.executable],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != 'nt',
        creationflags=_windows_detach_flags(),
    )
    assert bootstrap.stdout is not None
    # A new POSIX session leaves the parent-child relationship intact. Reap the
    # short-lived bootstrap so the installer is reparented before ya execs the tool.
    try:
        status = bootstrap.wait(timeout=min(_BOOTSTRAP_TIMEOUT, max(0, wait_deadline - time.monotonic())))
    except subprocess.TimeoutExpired as error:
        bootstrap.kill()
        bootstrap.wait()
        bootstrap.stdout.close()
        raise OSError('Timed out launching detached S3 installer') from error
    if status:
        bootstrap.stdout.close()
        raise OSError(f'Cannot launch detached S3 installer (exit {status})')
    return DetachedWorker(bootstrap.stdout)


def _windows_detach_flags() -> int:
    """Detach each Windows subprocess from the caller's console and process group."""
    return (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt' else 0


def bootstrap_main() -> None:
    """Hand the status pipe to a fresh installer process and exit immediately.

    A fresh runtime avoids running Python in a fork-only child of native ya on macOS.
    """
    os.environ['Y_PYTHON_ENTRY_POINT'] = 'yalibrary.fetcher.registry_install:worker_main'
    subprocess.Popen(
        [sys.executable],
        stdin=subprocess.DEVNULL,
        stdout=sys.stdout,
        stderr=subprocess.DEVNULL,
        creationflags=_windows_detach_flags(),
    )


def worker_main() -> None:
    """Update one selector, then send a single ready, busy, or error status to ya.

    A busy installer exits so the existing owner can finish the update. A warm caller
    may close the pipe at exec. If enabled, reporting still sends the update to Snowden.
    """
    os.environ.pop('Y_PYTHON_ENTRY_POINT', None)
    payload = json.loads(os.environ.pop(_REQUEST_ENV))
    request = RegistryRequest(**payload['request'])
    event = {}
    tool = payload['tool']
    deadline = payload['wait_deadline']
    InstallationWatchdog(tool, deadline)

    reporter = timeout_report = None
    if payload['report']:

        def emit(outcome: dict) -> None:
            from devtools.ya.core.report import ReportTypes
            from yalibrary.snowden import push_event_main

            push_event_main(['--key', ReportTypes.TOOL_REGISTRY_INSTALL, '--value-json', json.dumps(outcome)])

        reporter = InstallationReport(tool, request, InstallMode.ASYNC, 'satellite', emit)
        timeout_report = threading.Timer(max(0, deadline - time.monotonic()), reporter.timeout)
        timeout_report.daemon = True
        timeout_report.start()

    try:
        install = RegistryInstallation(request)
        result = install.update(
            tool=tool,
            mode=InstallMode.ASYNC,
            force_refetch=payload['force_refetch'],
            wait_for_lock=False,
            report=event.update,
            local_ready=(lambda: next(install.local_roots(), None) is not None) if payload['accept_local'] else None,
            accept_peer=payload.get('accept_peer', True),
            wait_deadline=deadline,
        )
    except RetriableRegistryInstallError as error:
        status = 'retriable: ' + ' '.join(str(error).splitlines())
    except RegistryInstallTimeout as error:
        status = 'timeout: ' + ' '.join(str(error).splitlines())
    except RegistryInstallError as error:
        status = 'error: ' + ' '.join(str(error).splitlines())
    else:
        status = result.value
    finally:
        if timeout_report is not None:
            timeout_report.cancel()
    try:
        print(status, flush=True)
    except BrokenPipeError:
        pass
    if reporter is not None and event:
        reporter(event)
    if timeout_report is not None:
        # A soft timeout may already be writing its event. Let it finish before
        # voluntarily exiting while the independent cutoff still covers the process.
        timeout_report.join(max(0, deadline + _INSTALL_EXIT_GRACE - time.monotonic()))
