#pragma once

#include <devtools/ymake/blacklist.h>
#include <devtools/ymake/isolated_projects.h>
#include <devtools/ymake/peers_rules.h>
#include <devtools/ymake/sysincl_resolver.h>
#include <devtools/ymake/licenses_conf.h>

#include <devtools/ymake/include_processors/base.h>

#include <devtools/ymake/compact_graph/dep_graph.h>

#include <devtools/ymake/options/commandline_options.h>
#include <devtools/ymake/options/startup_options.h>
#include <devtools/ymake/options/static_options.h>
#include <devtools/ymake/options/debug_options.h>
#include <devtools/ymake/options/roots_options.h>

#include <devtools/ymake/config/config.h>
#include <devtools/ymake/diag/trace.h>
#include <devtools/ymake/lang/plugin_facade.h>

#include <library/cpp/getopt/small/last_getopt.h>
#include <library/cpp/digest/md5/md5.h>
#include <library/cpp/containers/comptrie/comptrie_builder.h>

#include <util/folder/path.h>
#include <util/generic/hash.h>
#include <util/generic/hash_set.h>
#include <util/generic/ptr.h>
#include <util/generic/strbuf.h>
#include <util/generic/string.h>
#include <util/generic/vector.h>

constexpr TStringBuf MODULE_MANGLING_DELIM = "__from__";

class TFileConf;
class IMakePlanSink;
struct IMemoryPool;
struct _is;
typedef struct _is PyInterpreterState;

/// required directories - source, build, svn and path operations only
// build configuration operates local-formatted paths
class TBuildConfiguration: public TStartUpOptions, public TYmakeConfig, public TDebugOptions, public TCommandLineOptions {
public:
    IMakePlanSink* MakePlanSink = nullptr; // Borrowed for the complete configure operation.
    TString CustomData;
    TVector<TFsPath> PluginsRoots;
    TVector<TString> WarnFlags;
    TMaybe<std::underlying_type_t<EConfMsgType>> WarnLevel;

    THashMap<TString, TFsPath> CustomDataGen;
    TUserParsersList ParserPlugins;

    TVector<TFsPath> Plugins;
    THashMap<TString, THashSet<TString>> PluginDeps;
    bool PluginsInitilized = false;

    TSysinclResolver Sysincl;
    THashMap<TString, TLicenseGroup> Licenses;
    TVector<TStringBuf> IncludeExts;
    TVector<TStringBuf> LangsRequireBuildAndSrcRoots;

    TPeersRules PeersRules;
    TBlackList BlackList;
    TIsolatedProjects IsolatedProjects;
    THashSet<TString> ExcludedPeerdirs;
    TVector<TString> AutoincludeRoots;
    TCompactTrieBuilder<char, TString> AutoincludePathsTrie;
    TVector<TString> AutoincludeJsonPaths;
    THolder<NYMake::TTraceStageWithTimer> RunStageWithTimer;
    THashSet<TStringBuf> GlobRestrictionExtends{};
    bool FillModule2Nodes{false}; // fill module_dir/module_tag in target_properties
    bool FusePrefetch{false}; // parallel lstat and background reads where lstat is slow (arc FUSE)
    TVector<TString> FusePrefetchExts; // name suffixes of files to read in background

    PyInterpreterState* SubState = nullptr;
    std::function<PyInterpreterState*()> SubinterpreterStateGetter;

public:
    TBuildConfiguration();
    ~TBuildConfiguration();

    TMacroImpl* FindPluginMacro(TStringBuf name) const {
        return MacroFacade.FindMacro(name);
    }

    TVector<std::pair<TString, const TSignature*>> GetPluginMacroSignatures() const {
        return MacroFacade.GetMacroSignatures();
    }

    void RegisterPluginMacro(const TString& name, TSimpleSharedPtr<TMacroImpl> action) {
        MacroFacade.RegisterMacro(*this, name, action);
    }
    void RegisterPluginParser(const TString& ext, TSimpleSharedPtr<TParser> parser) {
        MacroFacade.RegisterParser(*this, ext, parser);
    }
    void ClearPlugins();

    void LoadPlugins();

    void AddOptions(NLastGetopt::TOpts& opts);
    void PostProcess(const TVector<TString>& freeArgs);
    void PrepareConfiguration(TMd5Sig& confMd5);

    bool IsIncludeOnly(const TStringBuf& name) const;
    bool IsRequiredBuildAndSrcRoots(const TStringBuf& lang) const;

    bool ShouldTraverseRecurses() const {
        return TraverseRecurses;
    }

    void SetTraverseRecurses(bool value) {
        TraverseRecurses = value;
    }

    bool ShouldTraverseDepsTests() const {
        return TraverseDepsTests;
    }

    bool ShouldTraverseAllRecurses() const {
        return TraverseAllRecurses;
    }

    void SetTraverseAllRecurses(bool value) {
        TraverseAllRecurses = value;
    }

    bool ShouldFailOnRecurse() const {
        return FailOnRecurse;
    }

    bool ShouldTraverseDepends() const {
        return TraverseDepends;
    }

    bool ShouldAddPeerdirsGenTests() const {
        return AddPeerdirsGenTests;
    }

    bool ShouldAddPeersToInputs() const {
        return AddPeersToInputs;
    }

    bool ShouldForceListDirInResolving() const {
        return ForceListDirInResolving;
    }

    bool ShouldCheckDependsInDart() const {
        return CheckDependsInDart;
    }

    bool ShouldReportMissingAddincls() const noexcept {
        return ReportMissingAddincls;
    }

    bool JsonDepsFromMainOutputEnabled() const noexcept {
        return JsonDepsFromMainOutputEnabled_;
    }

    bool ShouldUseGraphChangesPredictor() const noexcept {
        return UseGraphChangesPredictor;
    }

    bool ShouldUseGrandBypass() const noexcept {
        return UseGrandBypass;
    }

    void DisableGrandBypass() noexcept {
        UseGrandBypass = false;
    }

    void EnableGrandBypass() noexcept {
        UseGrandBypass = true;
    }

    bool DedicatedModuleNode() const noexcept {
        return DedicatedModuleNode_;
    }

    bool CheckForIncorrectLoops() const noexcept {
        return CheckForIncorrectLoops_;
    }

    TStringBuf GetUidsSalt() const {
        return UidsSalt;
    }

    TStringBuf GetExportSourceRoot() const {
        return ExportSourceRoot;
    }

    const THashMap<TString, TString>& GetDefaultRequirements() const {
        return DefaultRequirements;
    }

    void SetBlacklistHashChanged(bool value) {
        BlacklistHashChanged_ = value;
    }

    bool IsBlacklistHashChanged() const noexcept {
        return BlacklistHashChanged_;
    }

    void SetIsolatedProjectsHashChanged(bool value) {
        IsolatedProjectsHashChanged_ = value;
    }

    bool IsIsolatedProjectsHashChanged() const noexcept {
        return IsolatedProjectsHashChanged_;
    }

    bool IsYmakeSaveAllCachesWhenBadLoops() const noexcept {
        return YmakeSaveAllCachesWhenBadLoops_;
    }

    bool ShouldUseOnlyYmakeCache() const noexcept {
        return UseOnlyYmakeCache_;
    }

    bool ShouldLoadGraph() const noexcept {
        return LoadGraph_;
    }

    bool ShouldLoadDartCaches() const noexcept {
        return LoadDartCaches_;
    }

    bool ShouldSaveDartCaches() const noexcept {
        return SaveDartCaches_;
    }

    bool ShouldLoadJsonCacheEarly() const noexcept {
        return LoadJsonCacheEarly_;
    }

    bool ShouldLoadUidsCacheEarly() const noexcept {
        return LoadUidsCacheEarly_;
    }

    bool ShouldRestoreOutputRulesEarly() const noexcept {
        return RestoreOutputRulesEarly_;
    }

    bool ShouldLoadPLuginsLazily() const noexcept {
        return LoadPLuginsLazily_  && WriteYdx.empty();  // yndex mode requires plugins to be loaded before creating TYndex instance
    }

public:
    static const bool Workaround_AddGlobalVarsToFileNodes = true; // FIXME make it false forevermore
    IMemoryPool* GetStringPool() const { return StrPool.Get(); }

private:
    void PrepareBuildDir() const;
    void GenerateCustomData(const TStringBuf genCustomData);
    void LoadSystemHeaders(MD5& confData);
    void LoadLicenses(MD5& confData);
    void LoadAutoincludes();
    void LoadPeersRules(MD5& confData);
    void LoadBlackLists(MD5& confHash);
    void LoadIsolatedProjects(MD5& confHash);
    void FillMiscValues();
    void InitExcludedPeerdirs();
    void CompileAndRecalcAllConditions();
    void PostProcessCacheOptions();

    bool TraverseRecurses = false;
    bool TraverseAllRecurses = false;     // Including RECURSE_FOR_TESTS
    bool TraverseDepsTests = false; // Include RECURSE_FOR_TESTS of PEERDIRs
    bool FailOnRecurse = false;
    bool TraverseDepends = false;
    bool AddPeerdirsGenTests = false;
    bool AddPeersToInputs = false;
    bool ForceListDirInResolving = false;
    bool CheckDependsInDart = false;
    bool ReportMissingAddincls = true;
    bool JsonDepsFromMainOutputEnabled_ = false;
    bool DedicatedModuleNode_ = false;
    bool CheckForIncorrectLoops_ = false;
    bool UseGraphChangesPredictor = false;
    bool UseGrandBypass = false;
    bool BlacklistHashChanged_ = true; // by default require apply blacklist for all modules
    bool IsolatedProjectsHashChanged_ = true; // by default require apply isolated projects for all modules
    bool YmakeSaveAllCachesWhenBadLoops_ = false;
    bool LoadDartCaches_ = true;
    bool SaveDartCaches_ = true;
    bool LoadJsonCacheEarly_ = false;
    bool LoadUidsCacheEarly_ = false;
    bool RestoreOutputRulesEarly_ = false;
    bool LoadPLuginsLazily_ = false;

    bool UseOnlyYmakeCache_ = false;
    bool LoadGraph_ = false;

    TStringBuf UidsSalt;
    TStringBuf ExportSourceRoot;
    THashMap<TString, TString> DefaultRequirements;
    THolder<IMemoryPool> StrPool;
    TMacroFacade MacroFacade;
};
