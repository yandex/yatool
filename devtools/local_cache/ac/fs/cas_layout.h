#pragma once

#include <util/generic/strbuf.h>
#include <util/string/ascii.h>

#include <utility>

namespace NACCache {
    enum class EShardCreation {
        AtStartup,
        OnPut,
    };

    namespace NCASLayout {
        inline constexpr TStringBuf Digits = "0123456789abcdef";
        inline constexpr size_t ShardCount = Digits.size() * Digits.size();

        inline std::pair<TStringBuf, TStringBuf> Shard(TStringBuf uid) {
            return {uid.SubStr(0, 1), uid.SubStr(1, 1)};
        }

        inline size_t DigitIndex(char digit) {
#if defined(_win_)
            // Match the existing lower-case directories on case-insensitive volumes.
            digit = AsciiToLower(digit);
#endif
            return Digits.find(digit);
        }
    }
}
