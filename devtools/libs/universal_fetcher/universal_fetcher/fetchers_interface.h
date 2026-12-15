#pragma once

#include "dst_path.h"

#include <devtools/libs/universal_fetcher/utils/checksum/checksum.h>

#include <library/cpp/logger/priority.h>
#include <library/cpp/logger/log.h>
#include <library/cpp/json/json_value.h>
#include <library/cpp/threading/cancellation/cancellation_token.h>

#include <util/generic/hash.h>
#include <util/generic/string.h>
#include <util/generic/ptr.h>
#include <util/generic/vector.h>
#include <util/datetime/base.h>
#include <stdexcept>

namespace NUniversalFetcher {

    using TLogBackendPtr = THolder<::TLogBackend>;
    using namespace NThreading;

    enum class EFetchStatus {
        Ok /* "ok" */,
        RetriableError /* "retriable_error" */,
        NonRetriableError /* "non_retriable_error" */,
        InternalError /* "internal_error" */,
        Cancelled /* "cancelled" */,
    };

    struct TTransportRequest {
        TString TransportName;
        TString Endpoint;
        TInstant StartTime;
        TDuration Duration;
        TMaybe<TString> Error;
        NJson::TJsonMap Attrs;

        void ToJson(NJson::TJsonValue&) const;
    };

    struct TResourceInfo {
        TString FileName{};
        bool Executable = false;
        ui64 Size = 0;
        TMaybe<TChecksumInfo> Checksum{};
        // id -- sbx id
        // rights: read/write?
        // type: sandbox resource type
        // state: sandbox resource state
        NJson::TJsonMap Attrs{}; // Sandbox

        void ToJson(NJson::TJsonValue&) const;
    };

    struct TFetchResult {
        EFetchStatus Status = EFetchStatus::Ok;
        TMaybe<TString> Error{};
        TResourceInfo ResourceInfo{}; // TODO(trofimenkov): TMaybe<>
        TVector<TTransportRequest> TransportHistory{};
        NJson::TJsonMap Attrs{};
        TMaybe<TString> CleanupError{};
        bool WritersUnsettled = false;

        void ToJson(NJson::TJsonValue&) const;
    };

    using TFetchProgressCallback = std::function<void(ui64, ui64)>;

    enum class EFetchCancellationMode {
        Default,
        Cooperative,
    };

    struct TFetchParams {
        struct TProgressReporting {
            TFetchProgressCallback Callback = [](ui64, ui64) {};
            TDuration MinInterval = TDuration::Seconds(5);
        };

        TMaybe<TProgressReporting> ProgressReporting = Nothing();
        // Overrides TUniversalFetcher::TRetriesConfig::SandboxMaxServerErrorRetryCount for this download
        TMaybe<int> SandboxMaxServerErrorRetryCount = Nothing();
        // Sandbox resources only: skip the skynet transport for this download even if it is in TransportsOrder
        bool SandboxDisableSkynet = false;
        // Cooperative mode interrupts retry waits and stops fallback on cancellation.
        EFetchCancellationMode CancellationMode = EFetchCancellationMode::Default;
    };

    class IFetcher {
    public:
        virtual ~IFetcher() {
        }

        virtual TFetchResult Fetch(const TString& uri, const TDstPath& path, const TFetchParams& params, TCancellationToken cancellation) = 0;

        virtual void SetLogger(TLog&) = 0;
    };

    using TFetcherPtr = TAtomicSharedPtr<IFetcher>;

    // A process may still own its destination. Callers must preserve temporary
    // files and propagate this terminal error without retry or fallback.
    class TUnsettledProcessError final: public std::runtime_error {
    public:
        using std::runtime_error::runtime_error;
    };

    class IProcessRunner {
    public:
        virtual ~IProcessRunner() {
        }

        struct TRunParams {
            TDuration Timeout = TDuration::Max();
            IOutputStream* OutputStream = nullptr;
            IOutputStream* ErrorStream = nullptr;
        };

        struct TResult {
            int ExitStatus = 0;
            TString StdOut;
            TString StdErr;
        };

        virtual TResult Run(const TVector<TString>& cmd, const TRunParams& params, TCancellationToken cancellation = TCancellationToken::Default()) = 0;
    };

    using TProcessRunnerPtr = TAtomicSharedPtr<IProcessRunner>;

}
