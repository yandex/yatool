#pragma once

#include <util/generic/strbuf.h>
#include <util/generic/string.h>
#include <util/generic/vector.h>

namespace NYa {
    enum class ENodeFileFilter {
        Exclude,
        Include,
    };

    struct TYtNodeFilterOptions {
        ENodeFileFilter Go = ENodeFileFilter::Exclude;
        ENodeFileFilter TarArchives = ENodeFileFilter::Exclude;
    };

    inline constexpr TStringBuf YtCacheExcludedKinds[] = {
        "UN",
        "PK",
        "GO",
        "ld",
        "SB",
        "CP",
        "DL",
        "TS_JST",
        "TSHRM",
        "TSPW",
    };

    template <class TOutputs>
    bool IsYtCacheNodeEligible(const TOutputs& outputs, TStringBuf kind, const TYtNodeFilterOptions& options) {
        if (outputs.empty()) {
            return false;
        }
        for (const auto excluded : YtCacheExcludedKinds) {
            if (kind == excluded && !(kind == "GO" && options.Go == ENodeFileFilter::Include)) {
                return false;
            }
        }
        bool allTar = true;
        for (const auto& output : outputs) {
            const TStringBuf path{output};
            if (path.StartsWith("$(BUILD_ROOT)/library/cpp/build_info")) {
                return false;
            }
            allTar = allTar && path.EndsWith(".tar");
        }
        return options.TarArchives == ENodeFileFilter::Include || !allTar;
    }

    bool FitsYtCacheNode(const TVector<TString>& outputs, const TString& kind, const TYtNodeFilterOptions& options);
    TVector<TString> GetYtCacheExcludedKinds();
} // namespace NYa
