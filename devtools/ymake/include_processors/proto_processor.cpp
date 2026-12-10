#include "proto_processor.h"

#include <devtools/ymake/add_dep_adaptor_inline.h>
#include <devtools/ymake/include_parsers/proto_parser.h>
#include <devtools/ymake/module_wrapper.h>
#include <devtools/ymake/ymake.h>

static const TVector<TStringBuf>& InducedHeaderExts(const TStringBuf& name, const TModuleWrapper& module, TVector<TStringBuf>& exts) {
    TStringBuf varName;
    TStringBuf defExt;
    if (NPath::Extension(name) == TStringBuf("ev")) {
        varName = TStringBuf("EV_HEADER_EXTS");
        defExt = TStringBuf(".ev.pb.h");
    } else if (NPath::Extension(name) == TStringBuf("cfgproto")) {
        varName = TStringBuf("CFGPROTO_HEADER_EXTS");
        defExt = TStringBuf(".cfgproto.pb.h");
    } else {
        varName = TStringBuf("PROTO_HEADER_EXTS");
        defExt = TStringBuf(".pb.h");
    }
    TStringBuf extsValue = module.Get(varName);
    exts.clear();
    if (extsValue.size()) {
        Split(extsValue, " ", exts);
    } else {
        exts.emplace_back(defExt);
    }
    return exts;
}

static TString ApplyHeader(const TStringBuf& name, const TStringBuf& ext) {
    return TString::Join(NPath::NoExtension(name), ext);
}

TProtoIncludeProcessor::TProtoIncludeProcessor(TSymbols& symbols) {
    Rule.Actions.clear();
    Rule.Actions.push_back(std::make_pair(TPropertyType{symbols, EVI_InducedDeps, "proto"}, TIndDepsRule::EAction::Use));
    Rule.Actions.push_back(std::make_pair(TPropertyType{symbols, EVI_InducedDeps, "h"}, TIndDepsRule::EAction::Pass));
    Rule.Actions.push_back(std::make_pair(TPropertyType{symbols, EVI_InducedDeps, "cpp"}, TIndDepsRule::EAction::Pass));
    Rule.Actions.push_back(std::make_pair(TPropertyType{symbols, EVI_InducedDeps, "h+cpp"}, TIndDepsRule::EAction::Pass));

}

void TProtoIncludeProcessor::ProcessIncludes(TAddDepAdaptor& node,
                                             TModuleWrapper& module,
                                             TFileView incFileName,
                                             const TVector<TString>& includes) const {
    // OUTPUT_INCLUDES supplies paths without proto import declarations.
    TVector<TProtoImport> imports(Reserve(includes.size()));
    for (const auto& path : includes) {
        imports.push_back({path, false});
    }
    ProcessIncludes(node, module, incFileName, imports);
}

void TProtoIncludeProcessor::ProcessIncludes(TAddDepAdaptor& node,
                                             TModuleWrapper& module,
                                             TFileView incFileName,
                                             const TVector<TProtoImport>& imports) const {
    TVector<TResolveFile> hIncludes;
    TVector<TResolveFile> nativeIncludes;
    ParseProtoIncludes(node, module, incFileName, nativeIncludes, hIncludes, imports);
}

void TProtoIncludeProcessor::ParseProtoIncludes(TAddDepAdaptor& node,
                                                TModuleWrapper& module,
                                                TFileView incFileName,
                                                TVector<TResolveFile>& nativeIncludes,
                                                TVector<TResolveFile>& hIncludes,
                                                const TVector<TProtoImport>& imports) const {
    TVector<TString> paths(Reserve(imports.size()));
    TVector<TResolveFile> rawParsedImports(Reserve(imports.size()));
    TVector<TResolveFile> privateHeaders;
    const bool directHeaders = module.GetModule().GetTag() == "CPP_PROTO_DIRECT_HEADERS";
    TVector<TStringBuf> exts;
    for (const auto& import : imports) {
        paths.push_back(import.Path);
        rawParsedImports.push_back(module.MakeUnresolved(import.Path));
        auto& headers = directHeaders && import.IsPrivate ? privateHeaders : hIncludes;
        for (const auto& ext : InducedHeaderExts(import.Path, module, exts)) {
            const TString header = ApplyHeader(import.Path, ext);
            headers.push_back(module.MakeUnresolved(NPath::CutAllTypes(header)));
        }
    }

    module.ResolveLocalIncludes(incFileName, paths, nativeIncludes, LanguageId);
    if (!nativeIncludes.empty()) {
        AddIncludesToNode(node, nativeIncludes, module);
    }
    node.AddParsedIncls("raw_proto_deps", rawParsedImports);
    node.AddParsedIncls("h+cpp", hIncludes);
    if (!privateHeaders.empty()) {
        node.AddParsedIncls("h/private", privateHeaders);
    }
}
