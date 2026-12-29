#pragma once

#include "node_filter.h"

#include <yt/cpp/mapreduce/interface/client.h>

#include <library/cpp/threading/cancellation/cancellation_token.h>

#include <util/folder/path.h>

#include <exception>
#include <functional>
#include <memory>

namespace NYa {
    void AtExit();
    void InitializeLogger();

    struct TNameReTtl {
        TString NameRe;
        TDuration Ttl;
    };

    enum class EEmptyProxyRole {
        InheritFromEnvironment,
        UseNoRole,
    };

    struct TYtConnectOptions {
        TString Token{};
        TString ProxyRole{};
        EEmptyProxyRole EmptyProxyRole = EEmptyProxyRole::InheritFromEnvironment;
    };

    enum class ECritLevel {
        NONE,
        GET,
        PUT
    };

    using TMaxCacheSize = std::variant<size_t, double>;
    // Immutable schema and replica coordinates only. No clients or credentials.
    struct TYtReadConfiguration;
    using TYtReadConfigurationPtr = std::shared_ptr<const TYtReadConfiguration>;

    struct TYtStoreOptions {
        TYtStoreOptions() = default;

        TYtConnectOptions ConnectOptions{};
        // Optional for noncritical reads only. The caller must match the complete
        // access profile. This store binds fresh clients with its own ConnectOptions.
        TYtReadConfigurationPtr ReadConfiguration{};
        void* Owner{};
        bool ReadOnly{true};
        bool CheckSize{};
        TMaxCacheSize MaxCacheSize{0u};
        TDuration Ttl{};
        TVector<TNameReTtl> NameReTtls{};
        TString OperationPool{};
        TDuration RetryTimeLimit{};
        TDuration InitTimeout{};
        TDuration PrepareTimeout{};
        bool ProbeBeforePut{};
        size_t ProbeBeforePutMinSize{};
        ECritLevel CritLevel{ECritLevel::NONE};
        // Read policy is independent of critical publication (CritLevel=PUT).
        bool CriticalRead{};
        TString GSID{};
        bool CleanupPutArchive{};
        NThreading::TCancellationToken Cancellation = NThreading::TCancellationToken::Default();
    };

    struct TYtStoreError : public yexception {
        TYtStoreError(bool mute = false)
            : Mute{mute}
        {
        }

        static inline TYtStoreError Muted() {
            return TYtStoreError(true);
        }

        bool Mute{};
    };

    struct TYtStoreSchemaError: public TYtStoreError {
    };

    struct TYtStoreInitTimeoutError : public TYtStoreError {
        TYtStoreInitTimeoutError()
            : TYtStoreError(true)
        {
        }
    };

    struct TYtStorePrepareTimeoutError : public TYtStoreError {
        TYtStorePrepareTimeoutError()
            : TYtStoreError(true)
        {
        }
    };

    // This exception reports about an incorrect YtStore usage or internal error.
    struct TYtStoreFatalError : public yexception {
    };

    // Preserve the cache client's retry classification when errors cross the Python boundary.
    bool IsYtStoreAuthenticationError(const std::exception& error) noexcept;
    bool IsTemporaryYtStoreError(const std::exception& error) noexcept;

    class TYtStore {
    public:
        using TUidList = TVector<TString>;

        struct TPrepareOptions : public TThrRefBase {
            TUidList SelfUids{};
            TUidList Uids{};
            bool RefreshOnRead{};
            bool ContentUidsEnabled{};
        };
        using TPrepareOptionsPtr = TIntrusivePtr<TPrepareOptions>;

        struct TPutOptions {
            TString SelfUid{};
            TString Uid{};
            TFsPath RootDir{};
            TVector<TFsPath> Files{};
            TString Codec{};
            TString Cuid{};
            size_t ForcedSize{};
        };

        enum class EPutStatus {
            Published,
            AlreadyPresent,
            TransactionConflict,
            Skipped,
            Failed,
            Cancelled,
        };

        enum class EPutErrorDelivery {
            ConfiguredException,
            TypedOutcome,
        };

        enum class EPutStage {
            Preparation,
            Archive,
            DataWrite,
            MetadataWrite,
        };

        enum class EPutFailure {
            None,
            FilesystemOrArchive,
            TemporaryBackend,
            BackendRejected,
            Unknown,
        };

        // Closed categories intentionally retain no backend text or credentials.
        struct TPutResult {
            EPutStatus Status;
            EPutStage Stage = EPutStage::Preparation;
            EPutFailure Failure = EPutFailure::None;
        };

        struct TDataGcOptions {
            i64 DataSizePerJob{};
            ui64 DataSizePerKeyRange{};
        };

        struct TMetrics {
            THashMap<TString, TDuration> Timers{};
            THashMap<TString, TVector<std::pair<TInstant, TInstant>>> TimerIntervals{};
            THashMap<TString, int> Counters{};
            THashMap<TString, int> Failures{};
            THashMap<TString, size_t> DataSize{};
            // Cache hit
            int Requested{};
            int Found{};
            // CompressionRatio
            size_t TotalCompressedSize{};
            size_t TotalRawSize{};
            // Additional metrics
            TInstant TimeToFirstCallHas{};
            TInstant TimeToFirstRecvMeta{};
        };

        struct TCreateTablesOptions {
            TYtConnectOptions ConnectOptions{};
            unsigned Version{};
            bool Replicated{};
            bool Tracked{};
            bool InMemory{};
            bool Mount{};
            bool IgnoreExisting{};
            std::optional<ui64> MetadataTabletCount{};
            std::optional<ui64> DataTabletCount{};
        };

        struct TModifyTablesStateOptions {
            enum EAction {
                MOUNT,
                UNMOUNT
            };

            TYtConnectOptions ConnectOptions{};
            EAction Action;
        };

        struct TModifyReplicaOptions {
            enum EAction {
                CREATE,
                REMOVE
            };

            TYtConnectOptions ConnectOptions{};
            EAction Action{CREATE};
            std::optional<bool> SyncMode{};
            std::optional<bool> Enable{};
        };

    public:
        // Blocking discovery. No graph reads. Throws the original native failure.
        // InitTimeout bounds result validity (default 5 s). Cancellation stops
        // subsequent reads and retries. An in-flight HTTP call drains before return.
        static TYtReadConfigurationPtr DiscoverReadConfiguration(
            const TString& proxy, const TString& dataDir, const TYtStoreOptions& options);
        TYtStore(const TString& proxy, const TString& dataDir, const TYtStoreOptions& options);
        ~TYtStore();

        enum class EInitializationResult {
            Ready,
            Disabled,
            AuthenticationRejected,
        };

        // Blocking: call only on an executor intended for native YT operations.
        EInitializationResult WaitForInitialization();
        EInitializationResult WaitForInitialization(std::exception_ptr& failure);
        bool Disabled() const noexcept;
        // Request-local original cause; no backend diagnostic crosses the protocol boundary.
        std::exception_ptr GetFailureCause() const;
        bool ReadOnly() const noexcept;
        void Prepare(TPrepareOptionsPtr options);
        // Wait for the operation itself, including an error that disabled the store.
        void WaitForPreparation();
        bool Has(const TString& uid);
        // Unlike Has(), excludes service metadata that intentionally has no archive.
        // This is a metadata hint, not a check of payload availability or integrity.
        bool HasArtifactMetadata(const TString& uid);
        bool TryRestore(const TString& uid, const TString& intoDir);

        // Detaches one artifact and its replica clients from this prepared store.
        // The returned operation uses the caller's cancellation, not Shutdown() on this store.
        using TPreparedRestore = std::function<bool(const TString& intoDir, NThreading::TCancellationToken cancellation)>;
        TPreparedRestore MakePreparedRestore(const TString& uid);
        bool Put(const TPutOptions& options);
        TPutResult PutWithOutcome(const TPutOptions& options,
                                  EPutErrorDelivery delivery = EPutErrorDelivery::ConfiguredException);
        TMetrics GetMetrics() const;
        void Strip();
        void DataGc(const TDataGcOptions& options);
        void PutStat(const TString& key, const TString& value);
        void Shutdown() noexcept;
        // After Shutdown, join the store's workers. Must not race with Prepare
        // or another join. Python callers must release the GIL.
        void WaitForShutdown() noexcept;

        static void ValidateRegexp(const TString& re);
        static void CreateTables(const TString& proxy, const TString& dataDir, const TCreateTablesOptions& options);
        static void ModifyTablesState(const TString& proxy, const TString& dataDir, const TModifyTablesStateOptions& options);
        static void ModifyReplica(const TString& proxy, const TString& dataDir, const TString& replicaProxy, const TString& replicaDataDir, const TModifyReplicaOptions& options);

    public:
        // For test purpose only
        struct TInternalState;
        std::unique_ptr<TInternalState> GetInternalState();

    private:
        class TImpl;
        std::unique_ptr<TImpl> Impl_;
    };
}
