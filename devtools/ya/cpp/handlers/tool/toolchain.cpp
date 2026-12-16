#include "toolchain.h"
#include "toolchain_helpers.h"

#include <devtools/ya/cpp/lib/class_registry.h>
#include <devtools/ya/cpp/lib/config.h>
#include <devtools/ya/cpp/lib/logger.h>
#include <devtools/ya/cpp/lib/process.h>

#include <util/string/ascii.h>
#include <util/string/join.h>

#ifndef _win_
    #include <util/system/env.h>

    #include <sys/resource.h>
#endif

namespace NYa::NTool {
// Search path separator
#ifdef _win_
    constexpr char PATHSEP = ';';
#else
    constexpr char PATHSEP = ':';
#endif

    namespace {
        TVector<TString> BuildRunnerArgs(
            const TTool& tool,
            const TToolRunner& runner,
            const TVector<TString>& toolOptions)
        {
            constexpr TStringBuf rootVariable = "$(ROOT)";
            constexpr TStringBuf executableVariable = "$(EXECUTABLE)";
            TVector<TString> args;
            args.reserve(runner.Args.size() + 1 + toolOptions.size());
            bool executableSubstituted = false;
            for (TStringBuf remaining : runner.Args) {
                TString expanded;
                for (size_t pos = remaining.find("$("); pos != TStringBuf::npos; pos = remaining.find("$(")) {
                    expanded.append(remaining.Head(pos));
                    remaining.Skip(pos);
                    if (remaining.SkipPrefix(rootVariable)) {
                        expanded += tool.ToolChainPath.GetPath();
                    } else if (remaining.SkipPrefix(executableVariable)) {
                        expanded += tool.ToolPath.GetPath();
                        executableSubstituted = true;
                    } else {
                        expanded += '$';
                        remaining.Skip(1);
                    }
                }
                expanded += remaining;
                args.push_back(std::move(expanded));
            }
            if (!executableSubstituted) {
                args.push_back(tool.ToolPath.GetPath());
            }
            args.insert(args.end(), toolOptions.begin(), toolOptions.end());
            return args;
        }
    }

    TTool GetTool(const IConfig& config, const NYaConfJson::TToolchainsConfig& toolConfig, const TString& toolName, const TCanonizedPlatform& forPlatform) {
        TVector<IToolChainPathGetter*> toolChainPathGetters = TSingletonClassFactory<IToolChainPathGetter>::Get()->GetAllObjects();

        const TFsPath toolRoot = config.ToolRoot();
        if (!toolRoot.Exists()) {
            throw yexception() << "Tool root doesn't exist: " << toolRoot;
        }

        const NYaConfJson::TToolChain& toolChain = NPrivate::ResolveTool(toolConfig, toolName);

        const NYaConfJson::TToolChainTool& toolChainTool = toolChain.Tools.at(toolName);
        TString bottleName = toolChainTool.Bottle.GetRef();
        const NYaConfJson::TBottle& bottle = toolConfig.Bottles.at(bottleName);

        TFsPath toolChainPath = NPrivate::GetToolChainPath(config, toolRoot, toolChainPathGetters, bottle, forPlatform);
        TFsPath toolPath = NPrivate::GetToolPath(toolChainPath, toolName, bottle, toolChainTool);
#ifdef _win_
        if (!AsciiHasSuffixIgnoreCase(toolPath.GetPath(), ".exe")) {
            TFsPath candidate(toolPath.GetPath() + ".exe");
            if (candidate.IsFile()) {
                toolPath = std::move(candidate);
            }
        }
#endif

        return TTool{toolName, toolChainPath, toolPath, toolChain.Env};
    }

    void ExecTool(
        const IConfig& config,
        const TTool& tool,
        TVector<TString> toolOptions,
        const TMaybe<TToolRunner>& runner,
        TExecve execve)
    {
        // Preserve YA_SOURCE_ROOT so tools can invoke the ya script from the same source root.
        // Remove other environment variables set by 'ya' wrapper.
        // They are actually one-time ya-bin parameters rather than inheritable environment
        // for all descendant processes.
        auto filter = [](const TString& key, const TString&) {
            return !(key == "RESPAWNS_PARAM" or key == "YA_PYVER_SET_FORCED" or key == "YA_PYVER_REQUIRE");
        };
        THashMap<TString, TString> env = Environ(filter);

        env["YA_TOOL"] = tool.ToolPath;

        const auto applyToolEnv = [&](const TTool& source) {
            if (source.Env) {
                for (const auto& [key, val] : *source.Env) {
                    TString realVal = JoinSeq(PATHSEP, val);
                    SubstGlobal(realVal, "$(ROOT)", source.ToolChainPath.GetPath());
                    env[key] = realVal;
                }
            }
        };
        if (runner) {
            applyToolEnv(runner->Tool);
        }
        applyToolEnv(tool);
#ifndef _win_
        if (tool.ToolName == "gdb") {
            // gdb does not fit in 8 MB stack with large cores (DEVTOOLS-5040).
            struct rlimit limits{};
            getrlimit(RLIMIT_STACK, &limits);
            rlim_t newLimit = 128 << 20;
            if (limits.rlim_max != RLIM_INFINITY) {
                newLimit = Min(limits.rlim_max, newLimit);
            }
            if (newLimit > limits.rlim_cur) {
                limits.rlim_cur = newLimit;
            }
            setrlimit(RLIMIT_STACK, &limits);
            const auto arcadia_root = TryGetEnv("YA_TOOL_GDB_ARCADIA_ROOT");
            if (const auto& root = arcadia_root ? TFsPath(*arcadia_root) : config.ArcadiaRoot()) {
                toolOptions.insert(toolOptions.begin(), {"-ex", "set substitute-path /-S/ " + root.GetPath() + "/"});
                toolOptions.insert(toolOptions.begin(), {"-ex", "set filename-display absolute"});
            }
        }
#endif

        if (runner) {
            toolOptions = BuildRunnerArgs(tool, *runner, toolOptions);
        }
        execve(runner ? runner->Tool.ToolPath : tool.ToolPath, toolOptions, env, {});
    }
}
