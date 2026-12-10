#pragma once

#include "base.h"

#include <devtools/ymake/common/npath.h>

struct TProtoImport;

class TProtoIncludeProcessor: public TStringIncludeProcessor {
public:
    explicit TProtoIncludeProcessor(TSymbols& symbols);
    ui32 Version() const override { return 4 + CommonVersion; }
    void ProcessIncludes(TAddDepAdaptor& node,
                         TModuleWrapper& module,
                         TFileView incFileName,
                         const TVector<TString>& includes) const override;

    virtual void ProcessIncludes(TAddDepAdaptor& node,
                                 TModuleWrapper& module,
                                 TFileView incFileName,
                                 const TVector<TProtoImport>& imports) const;

protected:
    void ParseProtoIncludes(TAddDepAdaptor& node,
                            TModuleWrapper& module,
                            TFileView incFileName,
                            TVector<TResolveFile>& nativeIncludes,
                            TVector<TResolveFile>& hIncludes,
                            const TVector<TProtoImport>& imports) const;
};
