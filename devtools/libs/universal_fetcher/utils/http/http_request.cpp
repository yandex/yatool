#include "http_request.h"

#include <util/generic/yexception.h>
#include <util/stream/file.h>
#include <util/string/ascii.h>

namespace NUniversalFetcher {

    static void DoGetRequest(const TString& url, IOutputStream* output, TRedirectableHttpClient::TOptions options, const THashMap<TString, TString>& headers, THttpHeaders* outHeaders, NThreading::TCancellationToken cancellation, bool verifyHttps) {
        TStringBuf schemeHostPort = GetSchemeHostAndPort(url);
        TStringBuf scheme("");
        TStringBuf host("unknown");
        ui16 port = 0;
        GetSchemeHostAndPort(schemeHostPort, scheme, host, port);
        TStringBuf relUrl = GetPathAndQuery(url, false);

        if (port == 0) {
            if (AsciiHasPrefixIgnoreCase(scheme, "https")) {
                port = 443;
            } else if (AsciiHasPrefixIgnoreCase(scheme, "http")) {
                port = 80;
            } else {
                port = 80;
            }
        }

        options.Host(TString(scheme) + TString(host));
        options.Port(port);
        options.UseKeepAlive(false);
        options.UseConnectionPool(true);

        TRedirectableHttpClient client(options);
        if (verifyHttps) {
            client.EnableVerificationForHttps();
        }
        client.DoGet(relUrl, output, headers, outHeaders, std::move(cancellation));
    }

    void DoHttpGetRequest(const TString& url, IOutputStream* output, TRedirectableHttpClient::TOptions options, const THashMap<TString, TString>& headers, THttpHeaders* outHeaders, NThreading::TCancellationToken cancellation) {
        DoGetRequest(url, output, std::move(options), headers, outHeaders, std::move(cancellation), false);
    }

    void DoVerifiedHttpGetRequest(const TString& url, IOutputStream* output, TRedirectableHttpClient::TOptions options, const THashMap<TString, TString>& headers, THttpHeaders* outHeaders, NThreading::TCancellationToken cancellation) {
        DoGetRequest(url, output, std::move(options), headers, outHeaders, std::move(cancellation), true);
    }

}
