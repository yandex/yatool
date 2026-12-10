#include "proto_parser.h"

#include <devtools/ymake/common/content_holder.h>

#include <util/generic/vector.h>

namespace {
    // Replace block comments with whitespace. Quotes and // comments can contain
    // a literal /* which must not start a block comment on subsequent lines.
    TStringBuf StripBlockComments(TStringBuf line, bool& inComment, TString& buf) {
        if (!inComment && !line.Contains("/*")) {
            return line;
        }
        buf.clear();
        char quote = 0;
        while (!line.empty()) {
            if (inComment) {
                const auto end = line.find("*/");
                if (end == TStringBuf::npos) {
                    break;
                }
                line.Skip(end + 2);
                inComment = false;
            } else if (!quote && line.SkipPrefix("/*")) {
                buf += ' ';
                inComment = true;
            } else if (!quote && line.StartsWith("//")) {
                break;
            } else {
                const char ch = line.front();
                line.Skip(1);
                buf += ch;
                if (quote && ch == '\\' && !line.empty()) {
                    buf += line.front();
                    line.Skip(1);
                } else if (ch == quote) {
                    quote = 0;
                } else if (!quote && (ch == '"' || ch == '\'')) {
                    quote = ch;
                }
            }
        }
        return buf;
    }
}

TProtoIncludesParser::TProtoIncludesParser()
    : TIncludesParserBase("import", "//")
{
}

void TProtoIncludesParser::Parse(IContentHolder& file, TVector<TProtoImport>& imports) const {
    TStringBuf input = file.GetContent();
    TStringBuf line;
    size_t lineNumber = 0;
    bool inComment = false;
    TString stripped;
    TString pendingImport;
    while (input.ReadLine(line) && NeedParseLine(++lineNumber)) {
        line = StripBlockComments(line, inComment, stripped);
        line = line.SubStr(line.find_first_not_of(" \t"));
        if (!pendingImport.empty()) {
            if (line.empty() || line.StartsWith(CommentSign)) {
                continue;
            }
            pendingImport.append(line);
            line = pendingImport;
        }
        if (!line.StartsWith(IncPrefix)) {
            continue;
        }
        // A block comment can split the import declaration across physical lines.
        if (inComment && line.find_first_of("\"'<") == TStringBuf::npos) {
            if (pendingImport.empty()) {
                pendingImport = line;
            }
            continue;
        }
        TString path;
        TStringBuf qualifier;
        if (ParseIncludeLineBase(line, path, file, IncPrefix, CommentSign, &qualifier)) {
            imports.push_back({std::move(path), qualifier != "public"});
        }
        pendingImport.clear();
    }
}
