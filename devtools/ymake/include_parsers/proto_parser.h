#pragma once

#include "base.h"

struct TProtoImport {
    TString Path;
    bool IsPrivate;

    bool operator==(const TProtoImport&) const = default;
};

class TProtoIncludesParser: public TIncludesParserBase {
public:
    TProtoIncludesParser();
    void Parse(IContentHolder& file, TVector<TProtoImport>& imports) const;
};
