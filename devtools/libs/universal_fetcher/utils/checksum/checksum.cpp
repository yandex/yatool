#include "checksum.h"

#include "sha512.h"

#include <util/generic/yexception.h>
#include <util/system/file.h>
#include <util/stream/file.h>
#include <util/string/cast.h>

#include <library/cpp/digest/md5/md5.h>
#include <library/cpp/string_utils/base64/base64.h>
#include <library/cpp/openssl/crypto/sha.h>
#include <library/cpp/json/json_writer.h>

namespace NUniversalFetcher {

    void TChecksumInfo::ToJson(NJson::TJsonValue& ret) const {
        ret["algorithm"] = ToString(Algorithm);
        ret["value"] = Digest;
    }

    TString TChecksumInfo::ToJsonString() const {
        NJson::TJsonValue json;
        ToJson(json);
        return NJson::WriteJson(json);
    }

    bool IsDigestOk(EHashAlgorithm algo, const TString& data) {
        switch (algo) {
        case EHashAlgorithm::Md5:
            return data.size() == 16;
        case EHashAlgorithm::Sha1:
            return data.size() == NOpenSsl::NSha1::DIGEST_LENGTH;
        case EHashAlgorithm::Sha512:
            return data.size() == NOpenSsl::NSha512::DIGEST_LENGTH;
        }
    }

    TString GetMd5Hash(MD5& md5) {
        TString result = TString::TUninitialized(33);
        md5.End(result.begin());
        result.erase(32);
        return result;
    }

    namespace {
        template <class THash>
        TString CalcShaDigest(IInputStream& input) {
            THash hash;
            char block[16 * 1024];
            while (const auto size = input.Read(block, sizeof(block))) {
                hash.Update(block, size);
            }
            const auto digest = hash.Final();
            return TString(reinterpret_cast<const char*>(digest.data()), digest.size());
        }
    } // namespace

    TString CalcContentDigest(EHashAlgorithm algo, const TString& filepath) {
        const TFile file(filepath, OpenExisting | RdOnly | CloseOnExec);
        TUnbufferedFileInput input(file);

        switch (algo) {
            case EHashAlgorithm::Md5: {
                ui8 digest[16];
                MD5().Update(&input).Final(digest);
                return TString(reinterpret_cast<const char*>(digest), sizeof(digest));
            }
            case EHashAlgorithm::Sha1:
                return CalcShaDigest<NOpenSsl::NSha1::TCalcer>(input);
            case EHashAlgorithm::Sha512:
                return CalcShaDigest<NOpenSsl::NSha512::TCalcer>(input);
        }
        ythrow yexception() << "Unsupported hash algorithm";
    }

}
