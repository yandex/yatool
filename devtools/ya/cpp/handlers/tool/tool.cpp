#include "options.h"
#include "tool_config.h"
#include "toolchain.h"
#include "toolscache.h"

#include <devtools/ya/cpp/lib/snowden/snowden.h>

#include <devtools/libs/yaplatform/platform.h>
#include <devtools/ya/cpp/lib/class_registry.h>
#include <devtools/ya/cpp/lib/config.h>
#include <devtools/ya/cpp/lib/ya_handler.h>
#include <devtools/ya/cpp/lib/logger.h>

#include <util/stream/output.h>
#include <util/string/builder.h>
#include <util/string/join.h>
#include <util/generic/yexception.h>
#include <util/system/env.h>

#ifdef _win_
    #include <util/charset/wide.h>
    #include <util/system/error.h>
    #include <util/system/winint.h>

    #include <algorithm>
    #include <string>
#endif

namespace NYa::NTool {
    namespace {
        TString NormalizePrintedPath(const TString& path) {
#ifdef _win_
            const auto utf16 = UTF8ToWide(path);
            std::wstring widePath(utf16.begin(), utf16.end());
            std::replace(widePath.begin(), widePath.end(), L'\\', L'/');
            const int length = static_cast<int>(widePath.size());
            // Match Python's os.path.normcase before printing the path with forward slashes.
            const int lowerLength = LCMapStringEx(
                LOCALE_NAME_INVARIANT, LCMAP_LOWERCASE, widePath.data(), length, nullptr, 0, nullptr, nullptr, 0);
            if (!lowerLength) {
                throw TSystemError() << "Cannot normalize tool path";
            }
            std::wstring lowerPath(lowerLength, L'\0');
            if (!LCMapStringEx(
                    LOCALE_NAME_INVARIANT, LCMAP_LOWERCASE,
                    widePath.data(), length, lowerPath.data(), lowerLength, nullptr, nullptr, 0)) {
                throw TSystemError() << "Cannot normalize tool path";
            }
            return WideToUTF8(lowerPath.data(), lowerPath.size());
#else
            return path;
#endif
        }

        void ProcessDoubleDashes(TToolInvocation& invocation, bool swallowDoubleDash) {
            auto& opts = invocation.ToolOptions;
            if (opts.empty()) {
                return;
            }
            // Remove the double dash immediately after the tool name.
            if (opts.front() == "--") {
                opts.erase(opts.begin());
                return;
            }
            if (!swallowDoubleDash) {
                return;
            }
            for (auto it = opts.begin(); it != opts.end(); ++it) {
                if (*it == "--") {
                    opts.erase(it);
                    return;
                }
            }
        }
    } // namespace

    void ToolFastPath(const TToolOptions& options, const TVector<TStringBuf>& args) {
        if (GetEnv("YA_TOOL_REGISTRY_NAME")) {
            throw yexception()
                << "Tool registry mode requires the Python tool handler; "
                   "allow the Python fallback or unset YA_TOOL_REGISTRY_NAME";
        }

        TVector<TString> expandedArgs;
        expandedArgs.reserve(args.size());
        for (const auto& arg : args) {
            expandedArgs.emplace_back(arg);
        }

        const IConfig& config = GetConfig();
        TToolInvocation invocation = LoadToolInvocation(config, options.Args);
        ProcessDoubleDashes(invocation, options.SwallowDoubleDash);
        DEBUG_LOG << "Run tool fast path: " << invocation.ToolName << " " << JoinSeq(" ", invocation.ToolOptions) << "\n";
        DEBUG_LOG << "Cwd: " << TFsPath::Cwd() << "\n";
        DEBUG_LOG << "Home: " << config.HomeDir() << "\n";
        DEBUG_LOG << "Ya dir: " << config.MiscRoot() << "\n";
        DEBUG_LOG << "Tool root: " << config.ToolRoot() << "\n";

        TCanonizedPlatform forPlatform = options.HostPlatform ? TCanonizedPlatform(options.HostPlatform) : MyPlatform();
        DEBUG_LOG << "Platform: '" << forPlatform.AsString() << "'\n";

        NTool::TTool tool = NTool::GetTool(config, invocation.Config, invocation.ToolName, forPlatform);
        DEBUG_LOG << "Tool chain path: '" << tool.ToolChainPath << "'\n";
        DEBUG_LOG << "Tool path: '" << tool.ToolPath << "'\n";

        auto toolsCache = MakeHolder<NTool::TToolsCache>(config);
        toolsCache->Notify(tool.ToolChainPath);

        if (options.PrintToolChainPath) {
            Cout << tool.ToolChainPath << Endl;
            toolsCache->Lock(tool.ToolChainPath);
            if (!NSnowden::ReportingDisabled(expandedArgs)) {
                NSnowden::EnsureDaemon(config);
                NSnowden::ReportToolHandlerEvent(expandedArgs, invocation.NameParts, invocation.ToolOptions);
            }
            return;
        }
        if (options.PrintPath) {
            Cout << NormalizePrintedPath(tool.ToolPath.GetPath()) << Endl;
            toolsCache->Lock(tool.ToolChainPath);
            if (!NSnowden::ReportingDisabled(expandedArgs)) {
                NSnowden::EnsureDaemon(config);
                NSnowden::ReportToolHandlerEvent(expandedArgs, invocation.NameParts, invocation.ToolOptions);
            }
            return;
        }

        TMaybe<TToolRunner> runner;
        if (invocation.Runner) {
            const auto& runnerConfig = *invocation.Runner;
            auto runnerInvocation = LoadToolInvocation(config, runnerConfig.NameParts, /*runnerReference=*/true);
            if (runnerInvocation.Runner) {
                throw yexception() << "Tool '" << runnerInvocation.ToolName << "' has its own runner";
            }
            auto runnerTool = GetTool(config, runnerInvocation.Config, runnerInvocation.ToolName, forPlatform);
            for (const TTool* dependency : {&tool, &runnerTool}) {
                if (!dependency->ToolPath.IsFile()) {
                    throw yexception() << "File for tool '" << dependency->ToolName << "' doesn't exist: " << dependency->ToolPath;
                }
            }
            if (runnerTool.ToolChainPath != tool.ToolChainPath) {
                toolsCache->Notify(runnerTool.ToolChainPath);
            }
            runner = TToolRunner{std::move(runnerTool), runnerConfig.Args};
        }

        toolsCache.reset();

        if (!NSnowden::ReportingDisabled(expandedArgs)) {
            NSnowden::EnsureDaemon(config);
            NSnowden::ReportToolHandlerEvent(expandedArgs, invocation.NameParts, invocation.ToolOptions);
            NSnowden::ReportToolExecutionEvent(
                config,
                invocation.ToolName,
                tool.ToolPath.GetPath(),
                invocation.ToolOptions);
        }

        ExecTool(config, tool, std::move(invocation.ToolOptions), runner);
    }

    struct TToolHandler: public IYaHandler {
        void Run(const TVector<TStringBuf>& args) override {
            TToolOptions options{};
            try {
                ParseOptions(options, args);
                ToolFastPath(options, args);
            } catch (const yexception& e) {
                TStringStream err;
                err << "Tool fast path failed with error: " << e.what() << "\n";
                ERROR_LOG << err.Str();
                if (options.PrintFastPathError) {
                    Cerr << err.Str();
                }
                if (options.NoFallbackToPython) {
                    exit(1);
                }
                return;
            }
            exit(0);
        }
    };

    static TClassRegistrar<IYaHandler, TToolHandler> registration{"tool"};
} // namespace NYa::NTool
