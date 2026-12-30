#include "docker_fetcher.h"

#include <devtools/libs/universal_fetcher/registry/registry.h>

#include <library/cpp/json/json_value.h>
#include <library/cpp/json/json_reader.h>

#include <util/generic/yexception.h>
#include <util/string/builder.h>
#include <util/string/cast.h>
#include <util/string/join.h>
#include <util/stream/file.h>
#include <util/folder/dirut.h>
#include <util/folder/path.h>

namespace NUniversalFetcher {

    namespace {
        class TDockerFetcher: public IFetcher {
        public:
            using TParams = TDockerFetcherConfig;

            TDockerFetcher(const TParams& params, const TProcessRunnerPtr& runner, IDockerFetcherMetrics* metrics = nullptr)
                : Params_(params)
                , ProcessRunner_(runner)
                , Metrics_(metrics)
            {
                if (!Metrics_) {
                    Metrics_ = &DummyMetrics_;
                }
                if (params.AuthMode == TParams::EAuthMode::Anonymous) {
                    Y_ENSURE(!params.AuthJsonFile, "Anonymous Docker access is incompatible with AuthJsonFile");
                    Y_ENSURE(params._SkopeoArgs.empty(), "Anonymous Docker access is incompatible with extra skopeo arguments");
                }
                // TODO(trofimenkov): better access(2) check
                if (params.AuthJsonFile) {
                    TFileInput in(params.AuthJsonFile);
                    in.Skip(1);
                }
            }

            TFetchResult Fetch(const TString& uri, const TDstPath& dst_, const TFetchParams& params, TCancellationToken cancellation) override {
                auto dstPath = dst_;
                dstPath.SetFileNameIfEmpty("image.tar");

                try {
                    ui64 imageSize = GetImageSize(uri, cancellation, params.CancellationMode);
                    if (imageSize > Params_.ImageSizeLimit) {
                        Metrics_->OnTooLargeImage();
                        return {
                            .Status = EFetchStatus::NonRetriableError,
                            .Error = TStringBuilder() << "Image size (" << imageSize << ") is more than limit " << Params_.ImageSizeLimit
                        };
                    }
                } catch (const TOperationCancelledException& e) {
                    if (params.CancellationMode == EFetchCancellationMode::Cooperative) {
                        throw;
                    }
                    return ImageSizeError(e);
                } catch (const yexception& e) {
                    return ImageSizeError(e);
                }

                auto res = RunSkopeo(CopyArgs(uri, dstPath), cancellation, params.CancellationMode);
                if (cancellation.IsCancellationRequested()) {
                    Log() << TLOG_INFO << "Skopeo run cancelled";
                    return {EFetchStatus::Cancelled};
                }

                if (res.StdErr && !res.StdErr.empty() && res.StdErr.find("no image found in image index for architecture") != TString::npos) {
                    Log() << TLOG_INFO << "No image found in image index for architecture, trying to fetch it with --override-os linux";

                    res = RunSkopeo(CopyArgs(uri, dstPath, "linux"), cancellation, params.CancellationMode);
                    if (cancellation.IsCancellationRequested()) {
                        Log() << TLOG_INFO << "Skopeo run cancelled";
                        return {EFetchStatus::Cancelled};
                    }
                }

                // TODO(trofimenkov): Where Skopeo will store temporary files with layers?
                // Setup env for it like in https://a.yandex-team.ru/arcadia/library/recipes/podman_recipe/run.sh

                if (res.ExitStatus == 0) {
                    return {
                        .Status = EFetchStatus::Ok,
                        .ResourceInfo{
                            .FileName = dstPath.FileName(),
                            .Size = dstPath.GetFileSize(),
                        }
                    };
                }

                return {
                    .Status = EFetchStatus::RetriableError,
                    .Error = TStringBuilder() << "Skopeo failed, exit code: " << res.ExitStatus << ", error message: " << res.StdErr,
                    .Attrs = NJson::TJsonMap({
                        {"exit_code", res.ExitStatus},
                    }),
                };
            }

            ui64 GetImageSize(const TString& uri, const TCancellationToken& cancellation, EFetchCancellationMode mode) {
                auto resJson = GetImageInfo(uri, cancellation, mode);

                if (resJson.Has("manifests")) {
                    Log() << TLOG_INFO << "Manifests found, trying to find amd64 digest to get size";
                    auto newUri = ChooseManifest(uri, resJson);
                    Y_ENSURE(newUri);
                    resJson = GetImageInfo(newUri, cancellation, mode);
                }
                return CalcImageSize(resJson);
            }

            TLog& Log() {
                return *Log_;
            }

            void SetLogger(TLog& log) override final {
                Log_ = &log;
            }

        private:
            TFetchResult ImageSizeError(const yexception& e) {
                Metrics_->OnFailedToGetImageSize();
                return {
                    .Status = EFetchStatus::NonRetriableError,
                    .Error = e.what()
                };
            }

            IProcessRunner::TResult RunSkopeo(const TVector<TString>& args, const TCancellationToken& cancellation,
                                               EFetchCancellationMode mode, IOutputStream* output = nullptr) {
                Log() << TLOG_INFO << "Run skopeo: " << JoinSeq(" ", args);
                if (mode == EFetchCancellationMode::Cooperative) {
                    cancellation.ThrowIfCancellationRequested();
                }
                return ProcessRunner_->Run(args, {.Timeout = Params_.Timeout, .OutputStream = output}, cancellation);
            }

            struct TRegistryFlags {
                const char* NoCreds;
                const char* VerifyTls;
                const char* AuthFile;
            };

            void AppendRegistryArgs(TVector<TString>& args, TRegistryFlags flags) const {
                if (Params_.AuthMode == TParams::EAuthMode::Anonymous) {
                    args.insert(args.end(), {flags.NoCreds, flags.VerifyTls});
                } else if (Params_.AuthJsonFile) {
                    args.insert(args.end(), {flags.AuthFile, Params_.AuthJsonFile});
                }
                args.insert(args.end(), Params_._SkopeoArgs.begin(), Params_._SkopeoArgs.end());
            }

            TVector<TString> CopyArgs(const TString& uri, const TDstPath& dstPath, const TString& overrideOs = {}) const {
                TVector<TString> args{Params_.SkopeoBinaryPath, "--insecure-policy"};
                if (overrideOs) {
                    args.insert(args.end(), {"--override-os", overrideOs});
                }
                args.insert(args.end(), {"copy", uri, TString("docker-archive:") + dstPath.FilePath()});
                AppendRegistryArgs(args, {.NoCreds = "--src-no-creds", .VerifyTls = "--src-tls-verify=true", .AuthFile = "--src-authfile"});

                return args;
            }

            ui64 CalcImageSize(const NJson::TJsonValue& jsonManifest) {
                ui64 size = 0;
                size += jsonManifest["config"]["size"].GetUIntegerSafe();
                for (auto& layer : jsonManifest["layers"].GetArraySafe()) {
                    size += layer["size"].GetUIntegerSafe();
                }
                return size;
            }

            TString ChooseManifest(const TString uri, const NJson::TJsonValue& jsonManifest) {
                NJson::TJsonValue::TArray manifests = jsonManifest["manifests"].GetArraySafe();
                Y_ENSURE(manifests.size() > 0);
                // skopeo rejects name:tag@digest, so drop the tag along with the digest
                TStringBuf name = TStringBuf(uri).Before('@');
                const size_t slash = name.rfind('/');
                const size_t colon = name.rfind(':');
                if (colon != TStringBuf::npos && (slash == TStringBuf::npos || colon > slash)) {
                    name = name.Head(colon);
                }
                auto urlWithImageName = TString(name);
                for (auto& manifest : manifests) {
                    if (manifest["platform"]["architecture"].GetStringSafe() == "amd64") {
                        TString digest = manifest["digest"].GetStringSafe();
                        auto newUri = TStringBuilder() << urlWithImageName << "@" << digest;
                        return newUri;
                    }
                }
                Log() << TLOG_INFO << "No amd64 manifest found, trying to find any digest to get size";
                auto newUri = TStringBuilder() << urlWithImageName << "@" << manifests[0]["digest"].GetStringSafe();
                return newUri;
            }

            NJson::TJsonValue GetImageInfo(const TString& uri, const TCancellationToken& cancellation, EFetchCancellationMode mode) {
                TVector<TString> args{Params_.SkopeoBinaryPath, "inspect", "--raw"};
                AppendRegistryArgs(args, {.NoCreds = "--no-creds", .VerifyTls = "--tls-verify=true", .AuthFile = "--authfile"});
                args.push_back(uri);

                TStringStream stdOut;
                auto res = RunSkopeo(args, cancellation, mode, &stdOut);
                if (mode == EFetchCancellationMode::Cooperative) {
                    cancellation.ThrowIfCancellationRequested();
                }
                if (res.ExitStatus) {
                    ythrow yexception() << "Failed to run skopeo: " << res.StdErr;
                }

                NJson::TJsonValue resJson;
                if (!NJson::ReadJsonTree(stdOut.Str(), &resJson)) {
                    ythrow yexception() << "Can't parse skopeo inspect output";
                }

                return resJson;
            }

        private:
            TParams Params_;
            TProcessRunnerPtr ProcessRunner_;
            TLog* Log_ = nullptr;
            IDockerFetcherMetrics* Metrics_ = nullptr;
            static IDockerFetcherMetrics DummyMetrics_;
        };

        IDockerFetcherMetrics TDockerFetcher::DummyMetrics_;
    }

    TDockerFetcherConfig TDockerFetcherConfig::FromJson(const NJson::TJsonValue& json) {
        TDockerFetcherConfig ret;
        if (json.Has("skopeo_binary")) {
            ret.SkopeoBinaryPath = json["skopeo_binary"].GetStringSafe();
        }
        if (json.Has("auth_json_file")) {
            ret.AuthJsonFile = json["auth_json_file"].GetStringSafe();
        }
        if (json.Has("timeout")) {
            ret.Timeout = FromString<TDuration>(json["timeout"].GetStringSafe());
        }
        if (json.Has("image_size_limit")) {
            ret.ImageSizeLimit = json["image_size_limit"].GetUIntegerSafe();
        }
        if (json.Has("_skopeo_args")) {
            for (auto& arg : json["_skopeo_args"].GetArraySafe()) {
                ret._SkopeoArgs.push_back(arg.GetStringSafe());
            }
        }
        return ret;
    }

    TFetcherPtr CreateDockerFetcher(const TDockerFetcherConfig& params, const TProcessRunnerPtr& runner, IDockerFetcherMetrics* metrics) {
        return new TDockerFetcher(params, runner, metrics);
    }

}
