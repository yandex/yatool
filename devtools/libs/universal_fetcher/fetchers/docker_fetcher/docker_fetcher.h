#pragma once

#include <util/generic/size_literals.h>
#include <devtools/libs/universal_fetcher/universal_fetcher/fetchers_interface.h>

namespace NJson {
    class TJsonValue;
}

namespace NUniversalFetcher {

    class IDockerFetcherMetrics {
    public:
        virtual void OnFailedToGetImageSize() {};
        virtual void OnTooLargeImage() {};

        virtual ~IDockerFetcherMetrics() {
        }
    };

    struct TDockerFetcherConfig {
        enum class EAuthMode {
            Default,
            Anonymous,
        };

        TString SkopeoBinaryPath = "skopeo"; // name (if under PATH) or full path
        TString AuthJsonFile; // auth_json_file
        TDuration Timeout = TDuration::Minutes(5);
        // Estimate from the config and layers of the amd64 or first manifest.
        // The archive size and the platform selected by copy can differ.
        ui64 ImageSizeLimit = 3_GB;

        TVector<TString> _SkopeoArgs = {};  // only for testing !!!

        // Anonymous disables registry login lookup and requires TLS verification.
        // It cannot be combined with AuthJsonFile or test arguments.
        // The process runner controls client certificate selection separately.
        EAuthMode AuthMode = EAuthMode::Default;

        static TDockerFetcherConfig FromJson(const NJson::TJsonValue&);
    };

    TFetcherPtr CreateDockerFetcher(const TDockerFetcherConfig&, const TProcessRunnerPtr& runner, IDockerFetcherMetrics* metrics = nullptr);

}
