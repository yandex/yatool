#include "add_node_context.h"

#include "module_loader.h"
#include "module_builder.h"
#include "add_dep_adaptor_inline.h"

#include <util/generic/algorithm.h>

namespace {
    TVector<TFileElemId> PropsListToDirsIds(const TPropsNodeList& props) {
        TVector<TFileElemId> dirIds;
        for (const auto& cacheId : props) {
            Y_ASSERT(IsFile(cacheId));
            dirIds.push_back(AssumeFile(ElemId(cacheId)));
        }
        return dirIds;
    }

    inline void AddInducedDepsToNode(TAddDepContext& ctx, const TVector<TDepsCacheId>& what) {
        TAddDepAdaptor& to = ctx.Node;
        const auto dummyFileElemId = ctx.Graph.Names().FileConf.DummyFile().GetElemId();
        TModule& module = ctx.Module;
        TModuleWrapper wrapper(module, ctx.YMake.Conf, ctx.YMake.GetModuleResolveContext(module));
        TFileView srcFile = ctx.Graph.GetFileName(AssumeFile(to.ElemId));
        TVector<TResolveFile> resolved;
        for (auto propNode : what) {
            const auto elemId = ElemId(propNode);
            const TFileView elemName = ctx.Graph.GetFileName(AssumeFile(elemId));
            if (elemId == dummyFileElemId) {
                YDIAG(IPRP) << "    [skip] " << elemName << Endl;
            } else {
                resolved.clear();
                wrapper.ResolveSingleInclude(srcFile, elemName.GetTargetStr(), resolved);
                if (resolved.empty()) {
                    YDIAG(IPRP) << "    [skip] " << elemName << " (sysincl resolved to nothing)" << Endl;
                } else {
                    for (const auto& incFile : resolved) {
                        YDIAG(IPRP) << "    " << elemName << " (resolved to " << TResolveFileOut(wrapper, incFile) << ")" << Endl;
                        to.AddUniqueDep(EDT_Include, FileTypeByRoot(incFile.Root()), incFile.GetElemId());
                    }
                }
            }
        }
    }

    inline void UpdateReresolveCache(TAddDepContext& ctx, TPropertyType type, const TVector<TDepsCacheId>& values) {
        if (!ctx.UpdateReresolveCache)
            return;
        auto& rawIncludes = ctx.Module.RawIncludes[AssumeFile(ctx.Node.ElemId)][type];
        for (auto id : values) {
            rawIncludes.Push(id);
        }
    }

    inline void ApplyOutputIncludes(TAddDepContext& ctx, const TAddDepContext::TPropsSearchFunction& searchProps) {
        TAddDepAdaptor& to = ctx.Node;
        TModule& module = ctx.Module;

        const TPropertyType outputIncludePropType{ctx.Graph.Names(), EVI_InducedDeps, "*"};
        const auto* outputIncludes = searchProps(outputIncludePropType);
        if (!outputIncludes)
            return;

        Y_ASSERT(UseFileId(to.NodeType));
        YDIAG(IPRP) << "Inducing OUTPUT_INCLUDE to " << to.NodeType << " " <<
            ctx.Graph.GetFileName(AssumeFile(to.ElemId)) << ":" << Endl;

        // 1. Process OUTPUT_INCLUDES via include processor
        TFileView srcFile = ctx.Graph.GetFileName(AssumeFile(to.ElemId));
        TVector<TString> includes(Reserve(outputIncludes->size()));
        const auto dummyFileElemId = ctx.Graph.Names().FileConf.DummyFile().GetElemId();
        for (const auto& cacheId : *outputIncludes) {
            TFileView include = ctx.Graph.GetFileNameByCacheId(cacheId);
            // Some resolving is already done by the producer-side action input resolver.
            if (include.GetTargetId() == dummyFileElemId) {
                YDIAG(IPRP) << "    [skip OUTPUT_INCLUDE]" << include << Endl;
            } else if (include.IsType(NPath::Unset)) {
                includes.emplace_back(include.CutType());
            } else {
                TString includeStr;
                include.GetStr(includeStr);
                includes.emplace_back(std::move(includeStr));
            }
        }

        TModuleWrapper wrapper(module, ctx.YMake.Conf, ctx.YMake.GetModuleResolveContext(module));
        auto& parserManager = ctx.YMake.IncParserManager;
        bool parserRes = parserManager.ProcessOutputIncludes(srcFile,
                                                            includes,
                                                            wrapper,
                                                            to,
                                                            ctx.Graph.Names(),
                                                            ctx.UpdIter.State);
        // 2. Fallback to simpler OUTPUT_INCLUDES handling that just adds all
        // deps to current node. We use this approach only
        // when we failed to find include processor that supports OUTPUT_INCLUDES
        // for srcFile in which case ProcessOutputIncludes will return false.
        if (!parserRes) {
            AddInducedDepsToNode(ctx, *outputIncludes);
        }
        UpdateReresolveCache(ctx, outputIncludePropType, *outputIncludes);
    }

    inline TVector<TDepsCacheId> MapProps(TAddDepContext& ctx, TPropertyType type, const TVector<TDepsCacheId>& values) {
        TVector<TDepsCacheId> res;
        TFileView tgtFile = ctx.Graph.GetFileName(AssumeFile(ctx.Node.ElemId));
        if (auto* parser = ctx.YMake.IncParserManager.GetParserFor(tgtFile)) {
            const auto DummyFileId = ctx.Graph.Names().FileConf.DummyFile().GetElemId();
            TVector<TStringBuf> inProps;
            inProps.reserve(values.size());
            for (auto id: values) {
                if (!IsFile(id) || ElemId(id) == DummyFileId) {
                    continue;
                }
                inProps.push_back(ctx.Graph.GetFileName(AssumeFile(ElemId(id))).GetTargetStr());
            }

            if (!inProps.empty()) {
                res.reserve(inProps.size());
                for (auto file: parser->MapProps(ctx.Graph.Names(), tgtFile, type, inProps)) {
                    res.push_back(MakeDepFileCacheId(AssumeFile(ctx.Graph.Names().AddName(EMNT_MissingFile, file))));
                }
            }
        }
        return res;
    }

    bool IsPrimaryProtoHeader(const TAddDepContext& ctx) {
        const auto outputId = AssumeFile(ctx.Node.ElemId);
        if (!ctx.Graph.GetFileName(outputId).GetTargetStr().EndsWith(".pb.h")) {
            return false;
        }
        const auto* mainOutput = ctx.UpdIter.MainOutputId.FindPtr(outputId);
        // A restored graph can identify the main output by its action link.
        return mainOutput && TFileConf::GetTargetId(*mainOutput) == outputId;
    }

    inline void ApplyDepRules(TAddDepContext& ctx, const TAddDepContext::TPropsSearchFunction& searchProps) {
        if (!ctx.DepsRule)
            return;

        const TAddDepAdaptor& to = ctx.Node;
        const TIndDepsRule& rule = *ctx.DepsRule;

        for (const auto& [type, action] : rule.Actions) {
            YDIAG(IPRP) << "Inducing (" << action << ") " <<  type.GetName(ctx.Graph) <<
                " deps to " << to.NodeType << " " <<
                ctx.Graph.ToString(ctx.Graph.GetNodeById(to.NodeType, to.ElemId)) << ":" << Endl;

            switch (action) {
                case TIndDepsRule::Pass:
                    break;
                case TIndDepsRule::Map:
                    if (const auto* values = searchProps(type)) {
                        const auto mapped = MapProps(ctx, type, *values);
                        AddInducedDepsToNode(ctx, mapped);
                        UpdateReresolveCache(ctx, type, mapped);
                    }
                    break;
                case TIndDepsRule::Use:
                    if (const auto* values = searchProps(type)) {
                        if (type.GetName(ctx.Graph) == "h/private" && IsPrimaryProtoHeader(ctx)) {
                            break;
                        }
                        AddInducedDepsToNode(ctx, *values);
                        UpdateReresolveCache(ctx, type, *values);
                    }
                    break;
            }
        }
    }
}

template <class V>
size_t FindInStack(V& stack, EMakeNodeType type, TElemId elemId) {
    bool fType = UseFileId(type);
    for (size_t n = 1; n < stack.size() - 1;  ++n)
        if (UseFileId(stack[n].Node.NodeType) == fType && stack[n].Node.ElemId == elemId)
            return n;
    return 0;
}

TNodeAddCtx::TNodeAddCtx(TModule* module, TYMake& yMake, TUpdEntryStats& entry, bool isMod, TAddIterStack* stack, TFileHolder& fileContent, EReadFileContentMethod readMethod)
        : Module(module)
        , YMake(yMake)
        , Graph(YMake.Graph)
        , UpdIter(*YMake.UpdIter)
        , Entry(entry)
        , IsModule(isMod)
{
    NeedInit2 = !stack;
    if (stack) {
        Init2(*stack, fileContent, module, readMethod);
    }
}

EMakeNodeType TNodeAddCtx::GetRegisteredNodeType(TElemId elemId) const {
    if (IsModule && ModuleDef && Module == &ModuleDef->GetModule() && Module->GetId() == elemId) {
        return Module->GetNodeType();
    }
    if (!IsModule && ElemId == elemId && NodeType == EMNT_NonParsedFile && Entry.get().ModuleData.Added) {
        return NodeType;
    }
    return EMNT_Deleted;
}

TModAddData& TNodeAddCtx::GetModuleData() {
    const auto cacheId = MakeDepsCacheId(NodeType, ElemId);
    TModAddData* modData = UpdIter.GetAddedModuleInfo(cacheId);
    Y_ASSERT(modData != nullptr);
    return *modData;
}

void TNodeAddCtx::GetOldDeps(TDeps& deps, size_t numFirst, bool allOutputs) {
    Y_ASSERT(UpdNode != TNodeId::Invalid);

    const TDepGraph::TConstNodeRef node = Graph.Get(UpdNode);
    size_t numDeps = node.Edges().Total();
    numDeps = numFirst && !allOutputs ? Min<size_t>(numFirst, numDeps) : numDeps;

    deps.Clear(); //??
    deps.Reserve(numDeps);
    for (const auto& edge : node.Edges()) {
        if (deps.Size() == numDeps) {
            break;
        }

        deps.Add(edge.Value(), edge.To()->NodeType, edge.To()->ElemId);
    }
}

void TNodeAddCtx::UseOldDeps() {
    TDeps oldDeps;
    GetOldDeps(oldDeps, 0, true);

    auto& delayedDeps = UpdIter.DelayedSearchDirDeps.GetNodeDepsByType({NodeType, ElemId}, EDT_Search);
    Y_ASSERT(Deps.Empty());
    Y_ASSERT(delayedDeps.empty());

    for (const auto& dep : oldDeps) {
        if (IsSearchDirDep(NodeType, dep.DepType, dep.NodeType)) {
            YDIAG(GUpd) << "Delaying old dep " << NodeType << " " << Graph.ToString(Graph.GetNodeById(NodeType, ElemId))
                        << " -" << dep.DepType << "> "
                        << dep.NodeType << " " << " " << dep.ElemId << " "
                        << Graph.GetFileName(dep.NodeType, AssumeFile(dep.ElemId)) << Endl;
            delayedDeps.Push(AssumeFile(dep.ElemId));
        } else {
            Deps.Add(dep.DepType, dep.NodeType, dep.ElemId);
        }
    }
}

void TNodeAddCtx::AddInputs() {
    if (!Module) {
        return;
    }
    if (IsModule) {
        //YDIAG(Dev) << "IsModule: " << ElemId << Endl;
        if (ModuleDef == nullptr || &ModuleDef->GetModule() != Module) {
            // Retriable with -xx
            ythrow TNotImplemented() << "Module was not loaded properly to Node: " <<  Graph.GetFileName(AssumeFile(ElemId));
        }
        AssertEx(ModuleBldr == nullptr && !Module->IsInputsComplete(), "Module was already processed: " + Module->GetFileName());

        ModuleBldr = new TModuleBuilder(*ModuleDef, *this, {YMake.Conf, Graph, UpdIter, YMake.Commands}, YMake.IncParserManager.Cache());
        ModuleBldr->ProcessMakeFile();
        if (!Module->SelfPeers.empty()) {
            THashSet<TString> ignoreSelfPeers;
            StringSplitter(GetCmdValue(Module->Vars.Get1("_IGNORE_PEERDIRSELF"))).Split(' ').SkipEmpty().Collect(&ignoreSelfPeers);
            for (const auto modId : Module->SelfPeers) {
                const auto mod = YMake.Modules.Get(modId);
                if (!mod || ignoreSelfPeers.contains(mod->GetTag())) {
                    continue;
                }
                const auto depType = Module->GetPeerdirType() == EPT_BuildFrom ? EDT_BuildFrom : EDT_Include;
                AddUniqueDep(depType, mod->GetNodeType(), modId);
            }
        }
        NodeType = Module->GetNodeType();
        return;
    }
}

TCreateParsedInclsResult TNodeAddCtx::CreateParsedIncls(TStringBuf type, const TVector<TResolveFile>& files) {
    return CreateParsedIncls(Module, Graph, UpdIter, UpdIter.YMake, NodeType, AssumeCmd(ElemId), type, files);
}

// Note: This method does not add created node to own deps
TCreateParsedInclsResult TNodeAddCtx::CreateParsedIncls(
    TModule* module, TDepGraph& graph, TUpdIter& updIter, TYMake& yMake,
    EMakeNodeType cmdNodeType, TElemId cmdElemId /* TODO no, it's not "cmd" elem-id, see below */,
    TStringBuf type, const TVector<TResolveFile>& files
) {
    Y_ASSERT(module != nullptr);

    if (files.empty() && type == TStringBuf("*")) {
        return {nullptr, TCreateParsedInclsResult::Nothing};
    }

    YDIAG(IPRP) << "TNodeAddCtx::CreateParsedIncls for " << cmdElemId << " "
                 << graph.ToString(graph.GetNodeById(cmdNodeType, cmdElemId)) << " " << type << Endl;

    //ParsedIncls can be added from cmd-node (if in conf there is "include" option) and from file-node.
    //this property will be added by name that is formed with id of parent node =>
    //if there is a clash by id in FileConf and CommandConf we will have a clash by name and extra deps somewhere (in file or in cmd)
    //so we can modify property value (as unused in general) to avoid clash by name
    TString propName = FormatCmd(cmdElemId, TString::Join("ParsedIncls.", type),
                                 UseFileId(cmdNodeType) ? "" : "cmdOrigin");
    EMakeNodeType propType = EMNT_BuildCommand;
    TCmdElemId propElemId = AssumeCmd(graph.Names().AddName(propType, propName));
    const auto propCacheId = MakeDepsCacheId(propType, propElemId);
    auto pi = updIter.Nodes.Insert(propCacheId, &yMake, module);
    TCreateParsedInclsResult res = {pi->second.AddCtx, TCreateParsedInclsResult::Existing};
    if (files.empty()) {
        auto dummy = NPath::DummyFile();
        if (res.Node->AddUniqueDep(EDT_Include, FileTypeByRoot(dummy), dummy)) {
            res.Status = TCreateParsedInclsResult::Changed;
        };
    } else {
        for (const auto& file : files) {
            if (!file.Empty()) {
                if (res.Node->AddUniqueDep(EDT_Include, FileTypeByRoot(file.Root()), file.GetElemId())) {
                    res.Status = TCreateParsedInclsResult::Changed;
                }
            }
        }
    }
    if (res.Status == TCreateParsedInclsResult::Changed) {
        pi->second.SetReassemble(true);
        YDIAG(IPRP) << "TNodeAddCtx::CreateParsedIncls reassemble for " << cmdElemId << Endl;
    }
    pi->second.SetOnceEntered(false);
    res.Node->ElemId = propElemId;
    res.Node->NodeType = propType;
    return res;
}

void TNodeAddCtx::AddParsedIncls(TStringBuf type, const TVector<TResolveFile>& files) {
    //FIXME(IGNIETFERRO-1039): structured bindings do not work for msvc here
    auto res = CreateParsedIncls(type, files);
    if (res.Status == TCreateParsedInclsResult::Changed) {
        AddUniqueDep(EDT_Property, res.Node->NodeType, res.Node->ElemId);
    }
}

void TNodeAddCtx::AddDirsToProps(const TDirs& dirs, TStringBuf propName) {
    AddDirsToProps(dirs.SaveAsIds(), propName);
}

void TNodeAddCtx::AddDirsToProps(const TVector<TFileElemId>& dirIds, TStringBuf propName) {
    if (dirIds.empty() && IntentByName(propName.Before('.'), false) == EVI_MaxId) {
        return;
    }
    auto cmdName = FormatCmd(ElemId, propName, "");
    AddDep(EDT_Property, EMNT_BuildCommand, cmdName);
    auto propNodeCacheId = Deps.Back().CacheId();

    auto propNodeIt = UpdIter.Nodes.Insert(propNodeCacheId, &YMake, Module);
    auto& propNodeDelayedDeps = UpdIter.DelayedSearchDirDeps.GetDepsByType(EDT_Search)[propNodeCacheId];

    propNodeIt->second.SetOnceEntered(false);
    propNodeIt->second.Props.ClearValues();
    propNodeIt->second.SetReassemble(true);
    propNodeDelayedDeps.clear();

    for (const auto& dirId : dirIds) {
        propNodeDelayedDeps.Push(dirId);
        YDIAG(GUpd) << "Delaying prop dir dep " << NodeType << " " << Graph.ToString(Graph.GetNodeById(NodeType, ElemId))
                    << " " << (ui64)propNodeCacheId << " -> " << dirId << " "
                    << Graph.GetFileName(dirId) << Endl;
    }
}

void TNodeAddCtx::AddDirsToProps(const TPropsNodeList& props, TStringBuf propName) {
    AddDirsToProps(PropsListToDirsIds(props), propName);
}

void TNodeAddCtx::InitDepsRule() {
    TFileView file = Graph.GetFileName(NodeType, AssumeFile(ElemId));
    Y_ASSERT(file.GetContextType() != ELT_Action);
    if (!DepsRuleSet) {
        SetDepsRuleByName(file.GetTargetStr());
    }
}

const TIndDepsRule* TNodeAddCtx::SetDepsRuleByName(TStringBuf name) {
    DepsRule = YMake.IncParserManager.IndDepsRuleByPath(name);
    DepsRuleSet = true;
    return DepsRule;
}

void TNodeAddCtx::LeaveModule() {
    Y_ASSERT(Module != nullptr);
    YDIAG(GUpd) << "LeaveModule " << ElemId << Endl;
    YDIAG(Dev) << "LeaveModule: " << Module->GetFileName() << Endl;
}

void TNodeAddCtx::NukeModule() {
    Y_ASSERT(Module != nullptr);

    if (IsModule) {
        YDIAG(GUpd) << "NukeModule " << ElemId << Endl;
        YDIAG(Dev) << "NukeModule: " << Module->GetFileName() << Endl;
        if (ModuleDef != nullptr) {
            delete ModuleDef;
            ModuleDef = nullptr;
        }
        if (Module != nullptr) {
            YMake.Modules.Destroy(*Module);
        }
    }
}

void TNodeAddCtx::RemoveIncludeDeps(ui64 startFrom) {
    if (!PartEdit || startFrom >= Deps.Size()) {
        return;
    }
    auto e = std::remove_if(Deps.begin() + startFrom, Deps.end(), [](const TAddDepDescr& d) {
        if (TBuildConfiguration::Workaround_AddGlobalVarsToFileNodes)
            return d.DepType == EDT_Include && d.NodeType != EMNT_BuildCommand;
        else
            return d.DepType == EDT_Include;
    });
    Deps.Erase(e, Deps.end());
}

TNodeAddCtx::~TNodeAddCtx() {
    if (IsModule && ModuleDef != nullptr) {
        delete ModuleDef;
    }
    GetEntry().AddCtx = nullptr;
}

void TNodeAddCtx::Init2(TAddIterStack& stack, TFileHolder& fileContent, TModule* mod, EReadFileContentMethod readMethod) {
    NeedInit2 = false;
    TDGIterAddable& st = stack.back();
    if (NodeType == EMNT_Deleted) { // parser code can't set this type so using as a flag is OK
        NodeType = st.Node.NodeType;
    }
    ElemId = st.Node.ElemId;
    UpdNode = st.NodeStart;

    Y_ASSERT(UpdNode != TNodeId::Invalid || st.CurDep || Graph.GetNodeById(NodeType, ElemId).Id() == TNodeId::Invalid);
    if (Y_UNLIKELY(Diag()->FU) && UseFileId(NodeType) && UpdNode == TNodeId::Invalid) {
        Cerr << "NEW: " << Graph.Names().FileNameById(AssumeFile(ElemId)) << Endl;
    }
    if (st.CurDep) {
        UseOldDeps();
        PartEdit = true;
        st.CurDep = 0;
    }
    if (UseFileId(NodeType)) {
        auto fileName = Graph.Names().FileNameById(AssumeFile(ElemId));
        if (readMethod == EReadFileContentMethod::FORCED && IsFileType(NodeType)) {
            if (!fileContent) {
                fileContent = Graph.Names().FileConf.GetFileById(fileName.GetElemId());
            }
            if (fileContent->GetName().IsType(NPath::Source) && !fileContent->IsNotFound()) {
                fileContent->UpdateContentHash();
            }
        }
        YMake.Parser->ProcessFile(fileName, *this, stack, fileContent, mod);
    } else {
        auto cmdName = Graph.Names().CmdNameById(AssumeCmd(ElemId));
        YMake.Parser->ProcessCommand(cmdName, *this, stack);
    }
}

void TNodeAddCtx::WriteHeader() {
    Deps.Lock();
    FlushState->FlushPos = 0;
    if (UpdNode != TNodeId::Invalid) {
        const TDepTreeNode node = Graph.Get(UpdNode).Value();

        // This is desirable property (though not required), so let's debug it
        // FIXME: temporary fix for directories which shouldn't be handled in some cases
        //        another fix for File reparsed as Makefile
        if (NodeType != node.NodeType) {
            YDIAG(Dev) << "WriteHeader: Node type mismatch for "
                        << Graph.GetFileName(node.NodeType, AssumeFile(node.ElemId))
                        << " new: " << NodeType << " != old: " << node.NodeType << Endl;
        }
        const bool registeredRoleChange = GetRegisteredNodeType(ElemId) == NodeType &&
            ((node.NodeType == EMNT_NonParsedFile && IsModuleType(NodeType)) ||
             (IsModuleType(node.NodeType) && NodeType == EMNT_NonParsedFile));
        Y_ASSERT(NodeType == node.NodeType || (IsDirType(NodeType) && IsDirType(node.NodeType)) || (NodeType == EMNT_MakeFile && node.NodeType == EMNT_File) ||
                 (NodeType == EMNT_File && node.NodeType == EMNT_MissingFile) || registeredRoleChange);

        if (registeredRoleChange && IsModuleType(NodeType)) {
            TIndDepsRule::ResetNodeFlags(Graph.GetFileNodeData(ElemId));
        }

        AssertEx(IsFileType(NodeType) == IsFileType(node.NodeType), "Inplace node type changes are prohibited");
        AssertEx(ElemId == node.ElemId, "Inplace node renames are prohibited");
        Graph.Get(UpdNode)->NodeType = NodeType;
        FlushState->NodeId = UpdNode;
        Graph.Get(UpdNode).ClearEdges();
    } else {
        FlushState->NodeId = Graph.AddNode(NodeType, ElemId).Id();
    }
    YDIAG(NATR) << ElemId << " -> " << FlushState->NodeId << "\n";
}

TFlushState::TFlushState(TDepGraph& graph, TNodeId oldNodeId, EMakeNodeType newNodeType) {
    if (oldNodeId == TNodeId::Invalid) {
        IsNewNode = true;
        return;
    }

    auto node = graph.Get(oldNodeId);

    if (newNodeType != node->NodeType) {
        IsNewNode = true;
        return;
    }

    CheckEdges_ = ShouldCheckEdgesChanged(newNodeType);
    if (CheckEdges_) {
        for (auto oldEdge : node.Edges()) {
            OldEdges_.emplace(oldEdge.To().Id(), oldEdge.Value());
        }
    }
}

void TFlushState::FinishFlush(TDepGraph& graph, TDepGraph::TNodeRef node) {
    // By default the flush is a sign of a structure change in every node
    // and a sign of a content change in nodes which could be checked for a content change.
    bool structureChanged = true;
    bool contentChanged = ShouldCheckContentChanged(node->NodeType);

    // We can also additionally check already existent nodes whether they really had changes.
    if (!IsNewNode) {
        if (CheckEdges_ && !AreEdgesChanged(node))
            structureChanged = false;

        // Should not flush file node if its content isn't changed.
        // So the flush signs a changed content.
        // TODO: This assert actually triggers. Should investigate.
        // Y_ASSERT(graph.Names().FileConf.GetFileDataById(node->ElemId).Changed);
        // contentChanged = true
        if (ShouldCheckContentChanged(node->NodeType))
            if (!graph.Names().FileConf.GetFileDataById(AssumeFile(node->ElemId)).Changed)
                contentChanged = false;
    }

    node->State.SetLocalChanges(structureChanged, contentChanged);
}

bool TFlushState::AreEdgesChanged(TDepGraph::TConstNodeRef nodeRef) const {
    auto hasOldEdge = [&](TNodeId toNodeId, EDepType edgeType) {
        return OldEdges_.find(std::make_pair(toNodeId, edgeType)) != OldEdges_.end();
    };

    size_t newEdgesCount = 0;
    for (auto newEdge : nodeRef.Edges()) {
        if (!hasOldEdge(newEdge.To().Id(), newEdge.Value()))
            return true;
        ++newEdgesCount;
    }

    return newEdgesCount != OldEdges_.size();
}

TNodeId TNodeAddCtx::Flush(TAddIterStack& stack, TAutoPtr<TNodeAddCtx>& me, bool lastTry) {
    Y_ASSERT(!FlushDone);

    for (size_t n = 1; n < stack.size() - 1; n++) {
        const auto& item = stack[n];
        const TDepTreeNode& node = item.Node;
        const TUpdEntryPtr& entry = item.EntryPtr;
        if (UseFileId(node.NodeType) == UseFileId(NodeType) && node.ElemId == ElemId && entry && entry->second.AddCtx == me.Get()) {
            Y_UNUSED(me.Release()); // Flush will be performed deeper on stack
            return TNodeId::Invalid;
        }
    }

    YDIAG(Dev) << "Flush node " << (UseFileId(NodeType) ?
        Graph.GetFileName(NodeType, AssumeFile(ElemId)).GetTargetStr() : Graph.GetCmdName(NodeType, AssumeCmd(ElemId)).GetStr()) << Endl;

    if (!FlushState) {
        FlushState.Reset(new TFlushState{Graph, UpdNode, NodeType});
        WriteHeader();
    }

    if (UseFileId(NodeType)) {
        TNodeData& nodeData = Graph.GetFileNodeData(ElemId);
        nodeData.NodeModStamp = YMake.TimeStamps.CurStamp();
    }

    auto nodeRef = Graph.GetNodeById(NodeType, ElemId);

    for (auto depsIterator = Deps.begin() + FlushState->FlushPos; depsIterator != Deps.end(); ++depsIterator) {
        const TAddDepDescr& dep = *depsIterator;
        if (IsDepDeleted(dep) || (IsSearchDirDep(NodeType, dep.DepType, dep.NodeType))) {
            continue;
        }
        TNodeId depNodeId = Graph.GetNodeById(dep.NodeType, dep.ElemId).Id();

        if (Y_UNLIKELY(depNodeId == TNodeId::Invalid)) {
            size_t positionInStack = FindInStack(stack, dep.NodeType, dep.ElemId);
            if (!positionInStack) {
                auto relocationIt = YMake.Parser->RelocatedNodes.find(MakeDepsCacheId(dep.NodeType, dep.ElemId));
                if (relocationIt != YMake.Parser->RelocatedNodes.end()) {
                    TElemId newId = relocationIt->second.ElemId;
                    EMakeNodeType newType = relocationIt->second.NodeType;
                    depNodeId = Graph.GetNodeById(newType, newId).Id();
                    if (depNodeId != TNodeId::Invalid) {
                        nodeRef.AddEdge(depNodeId, dep.DepType);
                        continue;
                    }

                    positionInStack = FindInStack(stack, newType, newId);
                    Y_ASSERT(positionInStack);
                } else if (lastTry) {
                    depNodeId = Graph.AddNode(dep.NodeType, dep.ElemId).Id();
                    if (depNodeId != TNodeId::Invalid) {
                        nodeRef.AddEdge(depNodeId, dep.DepType);
                        continue;
                    }
                } else if (stack.back().IsInducedDep) {
                    // Flush InducedDep node along with its owning node
                    positionInStack = stack.size() - 2;
                }
            }
            FlushState->FlushPos = depsIterator - Deps.begin();

            stack[positionInStack].RegisterDelayed(me);
            return FlushState->NodeId;
        }

        Y_ASSERT(depNodeId != TNodeId::Invalid);
        nodeRef.AddEdge(depNodeId, dep.DepType);
    }

    FlushState->FinishFlush(Graph, nodeRef);
    TNodeId nodeId = FlushState->NodeId;
    FlushState.reset();
    FlushDone = true;
    return nodeId;
}

bool TNodeAddCtx::IsDepDeleted(const TAddDepDescr& dep) const {
    if (dep.DepType != EDT_Property || dep.NodeType != EMNT_Property) {
        return false;
    }
    TStringBuf propName = GetPropertyName(Graph.GetCmdName(dep.NodeType, AssumeCmd(dep.ElemId)).GetStr());
    return propName == "DELETED";
}

void TNodeAddCtx::DeleteDep(size_t idx) {
    const auto& oldDep = Deps[idx];
    TStringBuf oldName = Graph.GetCmdName(oldDep.NodeType, AssumeCmd(oldDep.ElemId)).GetStr();
    auto propId = Graph.Names().AddName(EMNT_Property, FormatProperty("DELETED", oldName));
    Deps.Replace(idx, EDT_Property, EMNT_Property, propId);
}

void TNodeAddCtx::UpdCmdStamp(TNameDataStore<TCommandData, TCmdView>& conf, TTimeStamps& stamps, bool changed) {
    auto& data = conf.GetById(RawElemId(ElemId));
    if (UpdNode == TNodeId::Invalid || changed) {
        data.CmdModStamp = stamps.CurStamp();
    }
}

void TNodeAddCtx::UpdCmdStampForNewCmdNode(TNameDataStore<TCommandData, TCmdView>& conf, TTimeStamps& stamps, bool changed) {
    auto& data = conf.GetById(TVersionedCmdId(AssumeCmd(ElemId)).CmdId());
    if (UpdNode == TNodeId::Invalid || changed) {
        data.CmdModStamp = stamps.CurStamp();
    }
}

bool TMaybeNodeUpdater::AddUniqueDep(EDepType depType, EMakeNodeType elemNodeType, TElemId elemId) {
    if (Deps.Push({depType, elemNodeType, elemId})) {
        SavedRequests.push_back(ERequestType::SingleDep);
    }
    return true;
}

bool TMaybeNodeUpdater::AddUniqueDep(EDepType depType, EMakeNodeType elemNodeType, TStringBuf elemName) {
    AddUniqueDep(depType, elemNodeType, Names.AddName(elemNodeType, elemName));
    return true;
}

bool TMaybeNodeUpdater::HasAnyDeps() const {
    return !Deps.empty();
}

void TMaybeNodeUpdater::AddParsedIncls(TStringBuf type, const TVector<TResolveFile>& files) {
    ParsedIncls.push_back({TString(type), files});
    SavedRequests.push_back(ERequestType::Includes);
}

void TMaybeNodeUpdater::AddDirsToProps(const TDirs& dirs, TStringBuf propName) {
    AddDirsToProps(dirs.SaveAsIds(), propName);
}

void TMaybeNodeUpdater::AddDirsToProps(const TVector<TFileElemId>& dirIds, TStringBuf propName) {
    ParsedDirs.push_back({TString(propName), dirIds});
    SavedRequests.push_back(ERequestType::Dirs);
}

void TMaybeNodeUpdater::AddDirsToProps(const TPropsNodeList& props, TStringBuf propName) {
    AddDirsToProps(PropsListToDirsIds(props), propName);
}

bool TMaybeNodeUpdater::HasChangesInDeps(TConstDepNodeRef otherNode) const {
    size_t depsCount = 0;
    bool hadPrivateHeaders = false;
    for (const auto& dep : otherNode.Edges()) {
        // We should ignore order of the deps because new deps will be sorted
        // after graph constructions, and old deps already are.
        if (IsPropertyDep(dep)) {
            if (otherNode->NodeType == EMNT_File && dep.To()->NodeType == EMNT_BuildCommand &&
                GetCmdName(TDepGraph::GetCmdName(dep.To()).GetStr()) == "ParsedIncls.h/private") {
                hadPrivateHeaders = true;
            }
        } else if (otherNode->NodeType == EMNT_NonParsedFile && EqualToOneOf(dep.Value(), EDT_BuildFrom, EDT_BuildCommand, EDT_OutTogether, EDT_OutTogetherBack)) {
            // Do not consider BuildFrom and BuildCommand edges for generated files
        } else {
            depsCount++;
            if (!Deps.has(TAddDepDescr{dep.Value(), dep.To()->NodeType, dep.To()->ElemId})) {
                // Try to respect InclFixer changes to avoid false positive results.
                if (IsIncludeFileDep(dep)) {
                    Y_ASSERT(UseFileId(dep.To()->NodeType));
                    TFileView name = Names.FileNameById(AssumeFile(dep.To()->ElemId));
                    if (name.IsType(NPath::Source)) {
                        auto unsetElemId = Names.FileConf.GetIdNx(NPath::SetType(name.GetTargetStr(), NPath::Unset));
                        auto isFixedInclude = Deps.has(TAddDepDescr{dep.Value(), EMNT_MissingFile, unsetElemId});
                        if (isFixedInclude) {
                            continue;
                        }
                    }
                }
                return true;
            }
        }
    }
    if (depsCount != Deps.size()) {
        return true;
    }
    // A module can switch proto header mode without changing the source file or its includes.
    return otherNode->NodeType == EMNT_File &&
        hadPrivateHeaders != AnyOf(ParsedIncls, [](const auto& prop) { return prop.Type == "h/private"; });
}

void TMaybeNodeUpdater::UpdateNode(TAddDepAdaptor& node) const {
    auto depsIt = Deps.begin();
    auto inclsIt = ParsedIncls.begin();
    auto dirsIt = ParsedDirs.begin();

    for (const auto& requestType : SavedRequests) {
        switch (requestType) {
            case ERequestType::SingleDep: {
                const auto& dep = *depsIt++;
                node.AddUniqueDep(dep.DepType, dep.NodeType, dep.ElemId);
                break;
            }
            case ERequestType::Includes: {
                const auto& includes = *inclsIt++;
                node.AddParsedIncls(includes.Type, includes.Includes);
                break;
            }
            case ERequestType::Dirs: {
                const auto& dirs = *dirsIt++;
                node.AddDirsToProps(dirs.Dirs, dirs.Type);
                break;
            }
        }
    }
}

void TAddDepContext::InduceDeps(const TAddDepContext::TPropsSearchFunction& searchProps) {
    ApplyOutputIncludes(*this, searchProps);
    ApplyDepRules(*this, searchProps);
}
