#pragma once

#include <devtools/ya/cpp/lib/config.h>
#include <devtools/ya/cpp/lib/ya_conf_json_types.h>

#include <util/generic/string.h>
#include <util/generic/vector.h>

namespace NYa::NTool {
    struct TRunnerConfig {
        TVector<TString> NameParts;
        TVector<TString> Args;
    };

    struct TToolInvocation {
        TVector<TString> NameParts;
        TString ToolName;
        TVector<TString> ToolOptions;
        NYaConfJson::TToolchainsConfig Config;
        TMaybe<TRunnerConfig> Runner;
    };

    TToolInvocation LoadToolInvocation(const IConfig& config, const TVector<TString>& args, bool runnerReference = false);
}
