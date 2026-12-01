#include "watchdog.h"

#include <util/datetime/base.h>
#include <util/generic/ptr.h>
#include <util/system/env.h>
#include "util/system/getpid.h"
#include "util/system/thread.h"

#include <csignal>
#include <cstdio>

#ifndef _win_
    #include <cstring>
    #include <unistd.h>
#endif

#ifdef _win_
    #define SIGNAL SIGABRT
#else
    #define SIGNAL SIGQUIT
#endif

struct WatchdogOptions {
    TDuration timeout;
    int signal;
};

void Terminate(THolder<WatchdogOptions>& opts) {
#ifdef _win_
    std::fprintf(stderr, "Raise signal %d\n", opts->signal);
    raise(opts->signal);
#else
    std::fprintf(
        stderr,
        "Shut down process group %ld with signal %s\n",
        static_cast<long>(getpgid(GetPID())),
        strsignal(opts->signal));
    kill(0, opts->signal);
#endif
}

void RunWatchdogTimer(THolder<WatchdogOptions> opts) {
    Sleep(opts->timeout);
    Terminate(opts);
}

void* RunWatchdogTimerInThread(void* watchdog_opts) {
    THolder<WatchdogOptions> opts((WatchdogOptions*)watchdog_opts);
    RunWatchdogTimer(std::move(opts));
    return nullptr;
}

void InitWatchdogFromEnv() {
    auto raw_timeout = GetEnv("YA_TIMEOUT");
    if (!raw_timeout) {
        return;
    }
    auto timeout = TDuration::Parse(raw_timeout);
    // The timer starts before handler logging is initialized and can fire during setup.
    std::fprintf(stderr, "Wait for %s\n", timeout.ToString().c_str());

    auto opts = new WatchdogOptions{timeout, SIGNAL};
    TThread t(RunWatchdogTimerInThread, opts);
    t.Start();
    t.Detach();
}
