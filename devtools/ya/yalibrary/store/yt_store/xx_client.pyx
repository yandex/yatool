# cython: c_string_type=str, c_string_encoding=utf8

from cpython.object cimport PyObject
from cpython.unicode cimport PyUnicode_DecodeUTF8
from cython.operator cimport dereference as deref
from cython.operator cimport preincrement as preinc
from libcpp cimport bool
from libcpp.optional cimport optional
from libcpp.pair cimport pair
from util.datetime.base cimport TDuration, TInstant
from util.folder.path cimport TFsPath
from util.generic.hash cimport THashMap
from util.generic.ptr cimport TIntrusivePtr
from util.generic.string cimport TString
from util.generic.vector cimport TVector
from util.system.types cimport i64, ui64

import atexit
import collections
from collections.abc import Mapping
import logging
import threading
import time
import weakref

from devtools.ya.core import config as core_config
from devtools.ya.core import monitoring as core_monitoring
from devtools.ya.core import report
from devtools.ya.core import sec
from devtools.ya.core import stage_tracer


YT_CACHE_EXCLUDED_P = frozenset(GetYtCacheExcludedKinds())


logger = logging.getLogger(__name__)

ctypedef const char * cstr
ctypedef size_t size_type

cdef extern from 'library/cpp/logger/priority.h':
    ctypedef enum ELogPriority:
        TLOG_EMERG,
        TLOG_ALERT,
        TLOG_CRIT,
        TLOG_ERR,
        TLOG_WARNING,
        TLOG_NOTICE,
        TLOG_INFO,
        TLOG_DEBUG,
        TLOG_RESOURCES


LOG_PRIORITY_TO_LEVEL = {
    TLOG_EMERG: logging.CRITICAL,
    TLOG_ALERT: logging.CRITICAL,
    TLOG_CRIT: logging.CRITICAL,
    TLOG_ERR: logging.ERROR,
    TLOG_WARNING: logging.WARNING,
    TLOG_NOTICE: logging.WARNING,
    TLOG_INFO: logging.INFO,
    TLOG_DEBUG: logging.DEBUG,
    TLOG_RESOURCES: logging.DEBUG,
}


thread_names = collections.defaultdict(lambda: threading.current_thread().name)


def restore_thread_name():
    threading.current_thread().name = thread_names[threading.get_ident()]


cdef extern void YaYtStoreLoggingHook(ELogPriority priority, const char *msg, size_t size) with gil:
    restore_thread_name()
    # Note: msg is not a null-terminated string
    logger.log(LOG_PRIORITY_TO_LEVEL[priority], PyUnicode_DecodeUTF8(msg, size, 'replace'))


cdef extern void YaYtStoreReportError(void* owner, const TString& errorType, const TString& errorMessage) with gil:
    restore_thread_name()
    (<YtStoreImpl>owner)._report_yt_error(errorType, errorMessage)


cdef extern void YaYtStoreReportWriteDisabled(void* owner, const TString& reason) with gil:
    (<YtStoreImpl>owner)._report_write_disabled(reason)


cdef extern void YaYtStoreStartStage(void* owner, const TString& name) with gil:
    restore_thread_name()
    if (<YtStoreImpl>owner)._stager:
        (<YtStoreImpl>owner)._stager.start(name)


cdef extern void YaYtStoreFinishStage(void* owner, const TString& name) with gil:
    restore_thread_name()
    if (<YtStoreImpl>owner)._stager:
        (<YtStoreImpl>owner)._stager.finish(name)


class YtStoreError(Exception):
    def __init__(self, message, mute=False, temporary=False):
        # Native response errors may reflect credentials, including in the full nested error.
        super().__init__(sec.cleanup(message, report.SUPPRESSIONS))
        self.mute = mute
        self.temporary = temporary

cdef public PyObject* yt_store_error = <PyObject*>YtStoreError

# include NYa::TYtStoreError definition
cdef extern from 'devtools/ya/yalibrary/store/yt_store/xx_client.hpp':
    pass

cdef extern from *:
    r"""
        extern PyObject* yt_store_error;
        static void raise_yt_store_error() {
            TString message;
            bool mute = false;
            bool temporary = false;
            try {
                throw;
            } catch (const NYa::TYtStoreError& e) {
                message = e.what();
                mute = e.Mute;
                temporary = NYa::IsTemporaryYtStoreError(e);
            } catch (const std::exception& e) {
                message = TypeName(e) + ": " + e.what();
                temporary = NYa::IsTemporaryYtStoreError(e);
            } catch (...) {
                message = CurrentExceptionMessage();
            }
            // ya maps temporary errors to exit code 12, reusing Sandbox's bounded heater retries.
            PyObject* err = PyObject_CallFunction(
                yt_store_error, "sOO", message.c_str(),
                mute ? Py_True : Py_False, temporary ? Py_True : Py_False);
            if (!err) {
                return;
            }
            PyErr_SetObject(yt_store_error, err);
            Py_DECREF(err);
        }
    """
    cdef void raise_yt_store_error()


cdef extern from "devtools/ya/yalibrary/store/yt_store/xx_client.hpp" namespace "NYa":
    cdef void AtExit()
    cdef void InitializeLogger()

    enum ENodeFileFilter:
        NODE_EXCLUDE "NYa::ENodeFileFilter::Exclude"
        NODE_INCLUDE "NYa::ENodeFileFilter::Include"

    cdef cppclass TYtNodeFilterOptions:
        ENodeFileFilter Go
        ENodeFileFilter TarArchives

    bool FitsYtCacheNode(const TVector[TString]& outputs, const TString& kind, const TYtNodeFilterOptions& options) except +
    TVector[TString] GetYtCacheExcludedKinds()

    cdef cppclass TNameReTtl:
        TNameReTtl(TString nameRe, TDuration ttl)
        TString NameRe
        TDuration Ttl

    cdef cppclass TMaxCacheSize:
        TMaxCacheSize(size_t val)
        TMaxCacheSize(double val)

    cdef cppclass TYtConnectOptions:
        TString Token
        TString ProxyRole

    enum ECritLevel:
        NONE "NYa::ECritLevel::NONE"
        GET "NYa::ECritLevel::GET"
        PUT "NYa::ECritLevel::PUT"

    cdef cppclass TYtStoreOptions:
        TYtConnectOptions ConnectOptions
        void* Owner
        bool ReadOnly
        bool CheckSize
        TMaxCacheSize MaxCacheSize
        TDuration Ttl
        TVector[TNameReTtl] NameReTtls
        TString OperationPool
        TDuration RetryTimeLimit
        TDuration InitTimeout
        TDuration PrepareTimeout
        bool ProbeBeforePut
        size_t ProbeBeforePutMinSize
        ECritLevel CritLevel
        TString GSID
        bool CleanupPutArchive

    cdef cppclass TYtStore nogil:
        ctypedef TVector[TString] TUidList

        cppclass TPrepareOptions:
            TPrepareOptions()
            TUidList SelfUids
            TUidList Uids
            bool RefreshOnRead
            bool ContentUidsEnabled

        ctypedef TIntrusivePtr[TPrepareOptions] TPrepareOptionsPtr

        cppclass TPutOptions:
            TPutOptions()
            TString SelfUid
            TString Uid
            TFsPath RootDir
            TVector[TFsPath] Files
            TString Codec
            TString Cuid
            size_t ForcedSize

        cppclass TMetrics:
            TMetrics()
            THashMap[TString, TDuration] Timers
            THashMap[TString, TVector[pair[TInstant, TInstant]]] TimerIntervals
            THashMap[TString, int] Counters
            THashMap[TString, int] Failures
            THashMap[TString, size_t] DataSize
            # Cache hit
            int Requested
            int Found
            # CompressionRatio
            size_t TotalCompressedSize
            size_t TotalRawSize
            # Additional metrics
            TInstant TimeToFirstCallHas
            TInstant TimeToFirstRecvMeta

        cppclass TDataGcOptions:
            TDataGcOptions()
            i64 DataSizePerJob
            ui64 DataSizePerKeyRange

        cppclass TCreateTablesOptions:
            TCreateTablesOptions()
            TYtConnectOptions ConnectOptions
            int Version
            bool Replicated
            bool Tracked
            bool InMemory
            bool Mount
            bool IgnoreExisting
            optional[ui64] MetadataTabletCount
            optional[ui64] DataTabletCount

        cppclass TModifyTablesStateOptions:
            enum EAction:
                MOUNT "NYa::TYtStore::TModifyTablesStateOptions::EAction::MOUNT"
                UNMOUNT "NYa::TYtStore::TModifyTablesStateOptions::EAction::UNMOUNT"

            TModifyTablesStateOptions()
            TYtConnectOptions ConnectOptions
            EAction Action

        cppclass TModifyReplicaOptions:
            enum EAction:
                CREATE "NYa::TYtStore::TModifyReplicaOptions::EAction::CREATE"
                REMOVE "NYa::TYtStore::TModifyReplicaOptions::EAction::REMOVE"

            TModifyReplicaOptions()
            TYtConnectOptions ConnectOptions
            EAction Action
            optional[bool] SyncMode
            optional[bool] Enable


        TYtStore(const TString& proxy, const TString& dataDir, const TYtStoreOptions& options) except +raise_yt_store_error
        bool Disabled()
        bool ReadOnly()
        void Prepare(TPrepareOptionsPtr options) except +raise_yt_store_error
        bool Has(const TString& uid) except +raise_yt_store_error
        bool TryRestore(const TString& uid, const TString& intoDir) except +raise_yt_store_error
        bool Put(const TPutOptions& options) except +raise_yt_store_error
        void Strip() except +raise_yt_store_error
        void DataGc(const TDataGcOptions& options) except +raise_yt_store_error
        void PutStat(const TString& key, const TString& value) except +raise_yt_store_error
        TMetrics GetMetrics() except +raise_yt_store_error
        void Shutdown()
        void WaitForShutdown()
        @staticmethod
        void ValidateRegexp(const TString& re) except +ValueError
        @staticmethod
        void CreateTables(const TString& proxy, const TString& dataDir, const TCreateTablesOptions& options) except +raise_yt_store_error
        @staticmethod
        void ModifyTablesState(const TString& proxy, const TString& dataDir, const TModifyTablesStateOptions& options) except +raise_yt_store_error
        @staticmethod
        void ModifyReplica(
            const TString& proxy,
            const TString& dataDir,
            const TString& replicaProxy,
            const TString& replicaDataDir,
            const TModifyReplicaOptions& options,
        ) except +raise_yt_store_error


_stores = []
_pool_condition = threading.Condition()
cdef size_t _pool_operations = 0
cdef bool _exiting = False


# Count under the GIL before releasing it for construction, scheduling or
# destruction. A daemon cache factory may still be in any of these at exit.
cdef void _finish_pool_operation() except *:
    global _pool_operations
    with _pool_condition:
        _pool_operations -= 1
        if not _pool_operations:
            _pool_condition.notify_all()


@atexit.register
def _on_exit():
    global _exiting
    cdef YtStoreImpl store
    AtExit()
    _exiting = True
    stores = [s for ref in _stores if (s := ref()) is not None]

    # A synchronous Prepare can be waiting for a worker that needs another
    # store to stop. Cancel every pool first, bypassing Python overrides.
    for store in stores:
        store._store_ptr.Shutdown()

    with _pool_condition:
        while _pool_operations:
            _pool_condition.wait()

    # A worker that already entered a Python callback needs the GIL to return.
    for store in stores:
        with nogil:
            store._store_ptr.WaitForShutdown()


InitializeLogger()


class YtStoreMetrics:
    def __init__(self):
        self.timers: dict[str, float] = {}
        self.time_intervals: dict[str, list[tuple[float, float]]] = {}
        self.counters: dict[str, int] = {}
        self.failures: dict[str, int] = {}
        self.data_size: dict[str, int] = {}
        # Cache hit
        self.requested = 0
        self.found= 0
        # CompressionRatio
        self.total_compressed_size = 0
        self.total_raw_size = 0
        # additional metrics
        self.time_to_first_call_has = 0.0
        self.time_to_first_recv_meta = 0.0


cdef class YtStoreImpl:
    cdef TYtStore* _store_ptr
    _proxy: str
    _data_dir: str
    _is_heater: bool
    _stager: stage_tracer.StageTracer.GroupStageTracer | None

    def __init__(
        self,
        proxy: str,
        data_dir: str,
        token: str | None,
        proxy_role: str | None,
        readonly: bool,
        check_size: bool,
        max_cache_size: int | str | None,
        ttl_hours: int | None,
        name_re_ttls: dict[str, int] | None,
        operation_pool: str | None,
        retry_time_limit: float | None,
        init_timeout: float | None,
        prepare_timeout: float | None,
        probe_before_put: bool,
        probe_before_put_min_size: int | None,
        crit_level: str | None,
        gsid: str | None,
        stager: stage_tracer.StageTracer.GroupStageTracer | None,
        allow_tar: bool,
        allow_go: bool,
        cleanup_put_archive: bool = False,
    ):
        self._proxy = proxy
        self._data_dir = data_dir
        self._is_heater = crit_level == "put"
        self._stager = stager
        self._allow_tar = allow_tar
        self._yt_cache_excluded_p = YT_CACHE_EXCLUDED_P - {'GO'} if allow_go else YT_CACHE_EXCLUDED_P

        cdef TString c_proxy = proxy
        cdef TString c_data_dir = data_dir
        cdef TYtStoreOptions options
        options.ConnectOptions = YtStoreImpl._get_connect_options(token, proxy_role)
        options.Owner = <void*> self
        options.ReadOnly = readonly
        options.CleanupPutArchive = cleanup_put_archive
        options.CheckSize = check_size
        if max_cache_size:
            if isinstance(max_cache_size, int):
                options.MaxCacheSize = TMaxCacheSize(<size_t>max_cache_size)
            else:
                options.MaxCacheSize = TMaxCacheSize(float(max_cache_size))
        if ttl_hours:
            options.Ttl = TDuration.Hours(ttl_hours)
        if name_re_ttls:
            for name_re, ttl in name_re_ttls.items():
                options.NameReTtls.push_back(TNameReTtl(name_re, TDuration.Hours(ttl)))
        if operation_pool:
            options.OperationPool = operation_pool
        if retry_time_limit:
            options.RetryTimeLimit = YtStoreImpl._as_duration(retry_time_limit)
        if init_timeout:
            options.InitTimeout = YtStoreImpl._as_duration(init_timeout)
        if prepare_timeout:
            options.PrepareTimeout = YtStoreImpl._as_duration(prepare_timeout)
        options.ProbeBeforePut = probe_before_put
        if probe_before_put_min_size:
            options.ProbeBeforePutMinSize = probe_before_put_min_size
        if crit_level:
            if crit_level == "get":
                options.CritLevel = ECritLevel.GET
            elif crit_level == "put":
                options.CritLevel = ECritLevel.PUT
            else:
                raise ValueError(f"Unknown crit_level value: {crit_level}")
        if gsid:
            options.GSID = gsid
        self._create_store(proxy=c_proxy, data_dir=c_data_dir, options=options)

    cdef void _create_store(self, const TString& proxy, const TString& data_dir, const TYtStoreOptions& options) except *:
        global _pool_operations
        # A first import from the daemon factory can be too late for atexit.
        if not threading.main_thread().is_alive() or _exiting:
            raise RuntimeError("Cannot create a YT store during interpreter shutdown")
        _pool_operations += 1
        try:
            with nogil:
                self._store_ptr = new TYtStore(proxy, data_dir, options)
            if _exiting:
                # The exit handler took its snapshot while we were in new.
                self._store_ptr.Shutdown()
                with nogil:
                    self._store_ptr.WaitForShutdown()
            else:
                _stores.append(weakref.ref(self))
        finally:
            _finish_pool_operation()

    def __dealloc__(self):
        global _pool_operations
        if _exiting:
            # Let OS destroy everything
            self._store_ptr = NULL
        elif self._store_ptr != NULL:
            _pool_operations += 1
            try:
                # Workers may need the GIL to log during termination.
                with nogil:
                    del self._store_ptr
            finally:
                _finish_pool_operation()

    def disabled(self) -> bool:
        return self._store_ptr.Disabled()

    def readonly(self) -> bool:
        return self._store_ptr.ReadOnly()

    def fits(self, node):
        if isinstance(node, Mapping):
            outputs = node["outputs"]
            kv = node.get("kv") or {}
        else:
            outputs = node.outputs
            kv = node.kv or {}

        p = kv.get('p')
        cdef TString kind = p if isinstance(p, str) else ""
        cdef TVector[TString] native_outputs = outputs
        # Store adapters configure these Python attributes independently of the
        # native backend. Keep that policy state and share the eligibility logic.
        cdef TYtNodeFilterOptions filter_options
        filter_options.TarArchives = NODE_INCLUDE if self._allow_tar else NODE_EXCLUDE
        filter_options.Go = NODE_INCLUDE if 'GO' not in self._yt_cache_excluded_p else NODE_EXCLUDE
        return FitsYtCacheNode(native_outputs, kind, filter_options)

    def prepare(self,
        self_uids: list[str],
        uids: list[str],
        refresh_on_read=False,
        content_uids=False,
    ) -> None:
        cdef TYtStore.TPrepareOptionsPtr options = new TYtStore.TPrepareOptions()
        for u in self_uids:
            options.Get().SelfUids.push_back(u)
        for u in uids:
            options.Get().Uids.push_back(u)
        options.Get().RefreshOnRead = refresh_on_read
        options.Get().ContentUidsEnabled = content_uids
        global _pool_operations
        if _exiting:
            return
        _pool_operations += 1
        try:
            with nogil:
                self._store_ptr.Prepare(options)
        finally:
            _finish_pool_operation()

    def _do_has(self, uid: str) -> bool:
        cdef TString c_uid = uid
        cdef bool c_result
        with nogil:
            c_result = self._store_ptr.Has(c_uid)
        return c_result

    def _do_try_restore(self, uid: str, into_dir: str, *args, **kwargs) -> bool:
        cdef TString c_uid = uid
        cdef TString c_into_dir = into_dir
        cdef bool c_result
        with nogil:
            c_result = self._store_ptr.TryRestore(c_uid, c_into_dir)
        return c_result

    def _do_put(
        self,
        self_uid: str,
        uid: str,
        root_dir: str,
        files: list[str],
        codec: str | None = None,
        cuid: str | None = None,
        forced_size: int | None = None
    ) -> bool:
        cdef TYtStore.TPutOptions options
        options.SelfUid = self_uid
        options.Uid = uid
        options.RootDir = TFsPath(<TString>(root_dir))
        for f in files:
            options.Files.push_back(TFsPath(<TString>(f)))
        if codec:
            options.Codec = codec
        if cuid:
            options.Cuid = cuid
        if forced_size:
            options.ForcedSize = forced_size
        cdef bool c_result
        with nogil:
            c_result = self._store_ptr.Put(options)
        return c_result

    def get_metrics(self) -> YtStoreMetrics:
        cdef TYtStore.TMetrics c_metrics = self._store_ptr.GetMetrics()

        metrics = YtStoreMetrics()

        timers_it = c_metrics.Timers.begin()
        while timers_it != c_metrics.Timers.end():
            metrics.timers[deref(timers_it).first] = deref(timers_it).second.SecondsFloat()
            preinc(timers_it)

        cdef TVector[pair[TInstant, TInstant]].iterator int_it
        time_int_it = c_metrics.TimerIntervals.begin()
        while time_int_it != c_metrics.TimerIntervals.end():
            intervals = metrics.time_intervals[deref(time_int_it).first] = []
            int_it = deref(time_int_it).second.begin()
            while int_it != deref(time_int_it).second.end():
                intervals.append((deref(int_it).first.SecondsFloat(), deref(int_it).second.SecondsFloat()))
                preinc(int_it)
            preinc(time_int_it)

        counters_it = c_metrics.Counters.begin()
        while counters_it != c_metrics.Counters.end():
            metrics.counters[deref(counters_it).first] = deref(counters_it).second
            preinc(counters_it)

        failures_it = c_metrics.Failures.begin()
        while failures_it != c_metrics.Failures.end():
            metrics.failures[deref(failures_it).first] = deref(failures_it).second
            preinc(failures_it)

        data_size_it = c_metrics.DataSize.begin()
        while data_size_it != c_metrics.DataSize.end():
            metrics.data_size[deref(data_size_it).first] = deref(data_size_it).second
            preinc(data_size_it)

        metrics.requested = c_metrics.Requested
        metrics.found = c_metrics.Found

        metrics.total_compressed_size = c_metrics.TotalCompressedSize
        metrics.total_raw_size = c_metrics.TotalRawSize

        metrics.time_to_first_call_has = c_metrics.TimeToFirstCallHas.SecondsFloat()
        metrics.time_to_first_recv_meta = c_metrics.TimeToFirstRecvMeta.SecondsFloat()

        return metrics

    @property
    def avg_compression_ratio(self):
        metrics = self.get_metrics()
        if metrics.total_raw_size:
            return metrics.total_compressed_size / metrics.total_raw_size
        return 1.0

    def strip(self):
        with nogil:
            self._store_ptr.Strip()

    def data_gc(
        self,
        data_size_per_job: int | None = None,
        data_size_per_key_range: int | None = None,
    ) -> None:
        cdef TYtStore.TDataGcOptions options
        if data_size_per_job:
            options.DataSizePerJob = data_size_per_job
        if data_size_per_key_range:
            options.DataSizePerKeyRange = data_size_per_key_range
        with nogil:
            self._store_ptr.DataGc(options)

    def put_stat(self, key: str, value: bytes):
        cdef TString c_key = key
        cdef TString c_value = value
        with nogil:
            self._store_ptr.PutStat(c_key, c_value)

    @staticmethod
    def validate_regexp(re_str: str) -> None:
        TYtStore.ValidateRegexp(re_str)

    @staticmethod
    def create_tables(
        proxy: str,
        data_dir: str,
        version: int,
        token: str | None = None,
        proxy_role: str | None = None,
        replicated: bool = False,
        tracked: bool = False,
        in_memory: bool = False,
        mount: bool = False,
        ignore_existing: bool = False,
        metadata_tablet_count: int | None = None,
        data_tablet_count: int | None = None,
    ):
        cdef TString c_proxy = proxy
        cdef TString c_data_dir = data_dir
        cdef TYtStore.TCreateTablesOptions options
        cdef ui64 c_metadata_tablet_count
        cdef ui64 c_data_tablet_count
        options.ConnectOptions = YtStoreImpl._get_connect_options(token, proxy_role)
        options.Version = version
        options.Replicated = replicated
        options.Tracked = tracked
        options.InMemory = in_memory
        options.Mount = mount
        options.IgnoreExisting = ignore_existing
        if metadata_tablet_count is not None:
            # Cython cannot cast python object to the std::optional
            c_metadata_tablet_count = metadata_tablet_count
            options.MetadataTabletCount = c_metadata_tablet_count
        if data_tablet_count is not None:
            # Cython cannot cast python object to the std::optional
            c_data_tablet_count = data_tablet_count
            options.DataTabletCount = c_data_tablet_count

        TYtStore.CreateTables(c_proxy, c_data_dir, options)

    @staticmethod
    def _change_state(
        proxy: str,
        data_dir: str,
        action: TYtStore.TModifyTablesStateOptions.EAction,
        token: str | None,
        proxy_role: str | None,
    ):
        cdef TString c_proxy = proxy
        cdef TString c_data_dir = data_dir
        cdef TYtStore.TModifyTablesStateOptions options
        options.ConnectOptions = YtStoreImpl._get_connect_options(token, proxy_role)
        options.Action = action
        TYtStore.ModifyTablesState(c_proxy, c_data_dir, options)

    @staticmethod
    def mount(proxy: str, data_dir: str, token: str | None = None, proxy_role: str | None = None):
        YtStoreImpl._change_state(proxy, data_dir, TYtStore.TModifyTablesStateOptions.EAction.MOUNT, token, proxy_role)

    @staticmethod
    def unmount(proxy: str, data_dir: str, token: str | None = None, proxy_role: str | None = None):
        YtStoreImpl._change_state(proxy, data_dir, TYtStore.TModifyTablesStateOptions.EAction.UNMOUNT, token, proxy_role)

    @staticmethod
    def setup_replica(
        proxy: str,
        data_dir: str,
        replica_proxy: str,
        replica_data_dir: str,
        token: str | None = None,
        proxy_role: str | None = None,
        replica_sync_mode: bool | NoneType = None,
        enable: bool | NoneType = None,
    ):
        cdef TString c_proxy = proxy
        cdef TString c_data_dir = data_dir
        cdef TString c_replica_proxy = replica_proxy
        cdef TString c_replica_data_dir = replica_data_dir
        cdef bool c_replica_sync_mode
        cdef bool c_enable
        cdef TYtStore.TModifyReplicaOptions options
        options.ConnectOptions = YtStoreImpl._get_connect_options(token, proxy_role)
        options.Action = TYtStore.TModifyReplicaOptions.EAction.CREATE
        if replica_sync_mode is not None:
            # Cython cannot cast python object to the std::optional
            c_replica_sync_mode = replica_sync_mode
            options.SyncMode = c_replica_sync_mode
        if enable is not None:
            # Cython cannot cast python object to the std::optional
            c_enable = enable
            options.Enable = c_enable
        TYtStore.ModifyReplica(c_proxy, c_data_dir, c_replica_proxy, c_replica_data_dir, options)

    @staticmethod
    def remove_replica(
        proxy: str,
        data_dir: str,
        replica_proxy: str,
        replica_data_dir: str,
        token: str | None = None,
        proxy_role: str | None = None,
    ):
        cdef TString c_proxy = proxy
        cdef TString c_data_dir = data_dir
        cdef TString c_replica_proxy = replica_proxy
        cdef TString c_replica_data_dir = replica_data_dir
        cdef TYtStore.TModifyReplicaOptions options
        options.ConnectOptions = YtStoreImpl._get_connect_options(token, proxy_role)
        options.Action = TYtStore.TModifyReplicaOptions.EAction.REMOVE
        TYtStore.ModifyReplica(c_proxy, c_data_dir, c_replica_proxy, c_replica_data_dir, options)

    @staticmethod
    cdef TDuration _as_duration(float seconds) noexcept:
        if seconds > 0 and int(seconds * 1_000_000) == 0:
            raise ValueError(f"Too small duration: {seconds}")
        return TDuration.MicroSeconds(int(seconds * 1_000_000))

    def _report_write_disabled(self, reason):
        try:
            restore_thread_name()
            import app_ctx

            evlog = getattr(app_ctx, 'evlog', None)
            if evlog:
                evlog.get_writer('yt_store')(
                    'write-disabled',
                    schema_version=1,
                    reason=reason,
                    yt_proxy=self._proxy,
                    yt_dir=self._data_dir,
                )
        except Exception:
            logger.debug('Failed to report disabled YT cache writes', exc_info=True)

    def _report_yt_error(self, err_type, msg):
        labels = {
            "error_type": err_type,
            "yt_proxy": self._proxy,
            "yt_dir": self._data_dir,
            "is_heater": self._is_heater,
        }

        try:
            import app_ctx

            if hasattr(app_ctx, 'metrics_reporter'):
                app_ctx.metrics_reporter.report_metric(
                    core_monitoring.MetricNames.YT_CACHE_ERROR,
                    labels=labels,
                    urgent=True,
                    report_type=report.ReportTypes.YT_CACHE_METRICS,
                )
        except Exception:
            logger.debug('Failed to report yt cache error metric to snowden', exc_info=True)

        labels['error'] = msg
        labels['user'] = core_config.get_user()

        report.telemetry.report(
            report.ReportTypes.YT_CACHE_ERROR,
            labels,
        )

    def shutdown(self):
        self._store_ptr.Shutdown();

    @staticmethod
    cdef TYtConnectOptions _get_connect_options(token: str | None, proxy_role: str | None) noexcept:
        cdef TYtConnectOptions options
        if token:
            options.Token = token
        if proxy_role:
            options.ProxyRole = proxy_role
        return options
