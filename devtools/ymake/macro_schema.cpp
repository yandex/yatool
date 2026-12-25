#include "macro_schema.h"

#include "conf.h"

#include <library/cpp/json/json_value.h>
#include <library/cpp/json/writer/json.h>
#include <library/cpp/svnversion/svnversion.h>

#include <util/stream/output.h>

namespace {
    NJson::TJsonValue SignatureToJson(const TSignature& signature) {
        NJson::TJsonValue result(NJson::JSON_MAP);
        auto& positional = result["positional"];
        positional.SetType(NJson::JSON_ARRAY);
        for (const auto& name : signature.ScalarPositionalArgs()) {
            positional.AppendValue(name);
        }
        if (signature.HasVararg()) {
            result["vararg"] = signature.GetVarargName();
        } else {
            result["vararg"].SetType(NJson::JSON_NULL);
        }
        auto& keywords = result["keywords"];
        keywords.SetType(NJson::JSON_MAP);
        keywords.GetMapSafe().reserve(signature.GetKeyArgsNum());
        for (const auto& [name, keyword] : signature.GetKeywords()) {
            switch (keyword.Kind) {
                case TKeyword::Flag:
                    keywords[name] = "flag";
                    break;
                case TKeyword::Scalar:
                    keywords[name] = "scalar";
                    break;
                case TKeyword::Array:
                    keywords[name] = "array";
                    break;
            }
        }
        return result;
    }

    NJson::TJsonValue ModuleToJson(const TString& name, const TModuleConf& module) {
        NJson::TJsonValue result(NJson::JSON_MAP);
        auto& aliases = result["aliases"];
        aliases.SetType(NJson::JSON_MAP);
        aliases.GetMapSafe().reserve(module.MacroAliases.size());
        for (const auto& [alias, target] : module.MacroAliases) {
            aliases[alias] = target;
        }
        auto& variants = result["variants"];
        variants.SetType(NJson::JSON_MAP);
        variants.GetMapSafe().reserve(module.SubModules.size());
        // Use the parser's naming rule: variants without a parent have no Name.
        for (const auto& [tag, _] : module.SubModules) {
            variants[tag] = TString::Join(tag, MODULE_MANGLING_DELIM, name);
        }
        return result;
    }
}

void DumpMacroSchema(const TBuildConfiguration& conf) {
    NJson::TJsonValue schema(NJson::JSON_MAP);
    schema["version"] = 1;
    auto& provenance = schema["provenance"];
    provenance["ymake_revision"] = GetProgramCommitId();
    provenance["config_digest"] = Md5SignatureAsBase64(conf.YmakeConfWoRulesMD5);
    auto& macros = schema["macros"];
    auto& plugins = schema["plugins"];
    auto& modules = schema["modules"];
    macros.SetType(NJson::JSON_MAP);
    plugins.SetType(NJson::JSON_MAP);
    modules.SetType(NJson::JSON_MAP);

    size_t macroCount = 0;
    size_t moduleCount = 0;
    for (const auto& [_, block] : conf.BlockData) {
        if (block.ModuleConf) {
            ++moduleCount;
        } else if (block.CmdProps) {
            ++macroCount;
        }
    }
    macros.GetMapSafe().reserve(macroCount);
    modules.GetMapSafe().reserve(moduleCount);

    // Classify by resolved metadata: 'module' declarations with only command
    // properties have no ModuleConf and expose their signatures in macros.
    for (const auto& [name, block] : conf.BlockData) {
        if (block.ModuleConf) {
            modules[name] = ModuleToJson(name, *block.ModuleConf);
        } else if (block.CmdProps) {
            macros[name] = SignatureToJson(block.CmdProps->Signature());
        }
    }
    // Keep plugin signatures separate: a matching .conf declaration does not
    // prove the argument contract of an opaque plugin or built-in handler.
    // A null plugin signature means no formal contract is exposed, not zero arguments.
    const auto pluginSignatures = conf.GetPluginMacroSignatures();
    plugins.GetMapSafe().reserve(pluginSignatures.size());
    for (const auto& [name, signature] : pluginSignatures) {
        plugins[name] = signature ? SignatureToJson(*signature) : NJson::TJsonValue(NJson::JSON_NULL);
    }

    auto& output = conf.Cmsg();
    NJsonWriter::TBuf writer(NJsonWriter::HEM_DONT_ESCAPE_HTML, &output);
    // Sort object keys so hash-table iteration order does not affect output.
    writer.WriteJsonValue(&schema, true);
    output << '\n';
    // Flush the borrowed dump stream so buffered write errors propagate to the caller.
    output.Flush();
}
