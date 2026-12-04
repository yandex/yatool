#include "proc_util.h"

#if defined(__linux__)
    #include <errno.h>
    #include <sys/prctl.h>
    #include <sys/wait.h>
    #include <sched.h>
    #include <unistd.h>

    #include <util/datetime/base.h>
    #include <util/string/builder.h>
    #include <chrono>
    #include <util/thread/factory.h>
    #include <util/system/file.h>
    #include <util/system/yassert.h>

    #ifndef PR_SET_CHILD_SUBREAPER
        #define PR_SET_CHILD_SUBREAPER 36
    #endif
#endif

#include <devtools/executor/proc_info/proc_info.h>
#include <devtools/executor/net/netns.h>

#include <library/cpp/deprecated/atomic/atomic.h>

#include <util/generic/adaptor.h>
#include <util/generic/yexception.h>
#include <util/system/getpid.h>
#include <util/system/sigset.h>
#include <util/system/winint.h>

namespace {
#if defined(_linux_)
    pid_t SubreaperChildPid;
    TAtomic SubreaperChildStatus(-1);

    void ForwardSignal(int sig) {
        int oerrno = errno;
        kill(SubreaperChildPid, sig);
        errno = oerrno;
    }

    int ShellExitCode(int status) {
        return WIFEXITED(status) ? WEXITSTATUS(status) : (WIFSIGNALED(status) ? WTERMSIG(status) + 128 : 0);
    }

    void SigChildHandler(int) {
        int oerrno = errno;
        pid_t pid;
        int status;
        while ((pid = waitpid(-1, &status, WNOHANG)) > 0) {
            if (pid == SubreaperChildPid) {
                AtomicCas(&SubreaperChildStatus, ShellExitCode(status), -1);
            }
        }
        errno = oerrno;
    }
#endif

    void TerminateProc(pid_t pid) {
#if defined(_win_)
        auto handle = OpenProcess(PROCESS_TERMINATE, false, pid);
        // Process might be already terminated
        if (handle) {
            try {
                TerminateProcess(handle, 1);
            } catch (...) {
                Cerr << "Failed to terminate process: " << LastSystemErrorText() << Endl;
            }
            CloseHandle(handle);
        }
#else
        kill(pid, SIGKILL);
#endif
    }

    void StopProc(pid_t pid) {
#if defined(_unix_)
        kill(pid, SIGSTOP);
#endif
    }
} // namespace
#ifndef CLONE_NEWUTS
    #define CLONE_NEWUTS 0x04000000
#endif
#ifndef CLONE_NEWNET
    #define CLONE_NEWNET 0x40000000
#endif
#ifndef CLONE_NEWUSER
    #define CLONE_NEWUSER 0x10000000
#endif

namespace NProcUtil {
    void TSubreaperApplicant::Close() {
#if defined(_win_)
        // All associated processes with job will be terminated
        if (JobHandle) {
            CloseHandle(JobHandle);
        }
#endif
    }

    TSubreaperApplicant::TSubreaperApplicant() {
#if defined(_linux_)
        // Keep orphaned processes around to be able to kill them later
        if (!NProcUtil::LinuxBecomeSubreaper()) {
            Cerr << "Failed to set subreaper: " << LastSystemErrorText() << Endl;
        }
#endif
#if defined(_win_)
        JobHandle = NProcUtil::WinCreateSubreaperJob();
        if (!JobHandle) {
            Cerr << "Failed to create subreaper job: " << LastSystemErrorText() << Endl;
        }
#endif
    }

    void TerminateChildren() {
        TVector<pid_t> prev;
        TVector<pid_t> children;
        auto selfPid = GetPID();
        do {
            prev = children;
            children = NProcInfo::GetChildrenPids(selfPid, true);
            for (auto pid : children) {
                StopProc(pid);
            }
            for (auto pid : Reversed(children)) {
                TerminateProc(pid);
            }
            // There might be nonkillable processes (zombies, processes that are in the core dumping state, etc)
        } while (!children.empty() && children != prev);
    }

#if defined(_linux_)
    namespace {
        constexpr TStringBuf APPARMOR_PROFILE = "rootlesskit";

        void WriteProcFile(TStringBuf filename, TStringBuf value) {
            TFile file(TString(filename), OpenExisting | WrOnly | Seq | CloseOnExec);
            file.Write(value.data(), value.size());
        }

        void ChangeAppArmorProfile() {
            // These are Linux LSM procfs ABI paths, not distribution-specific paths.
            // Prefer the AppArmor-specific interface and fall back to the legacy shared LSM interface.
            constexpr TStringBuf paths[] = {
                "/proc/self/attr/apparmor/current",
                "/proc/self/attr/current",
            };
            const TString command = TStringBuilder() << "changeprofile " << APPARMOR_PROFILE;

            for (const auto path : paths) {
                if (access(path.data(), F_OK) == 0) {
                    WriteProcFile(path, command);
                    return;
                }
            }

            ythrow yexception() << "AppArmor process attribute interface is unavailable";
        }

        void SetGroupsDeny() {
            WriteProcFile("/proc/self/setgroups", "deny");
        }

        void MapId(TStringBuf filename, uint32_t from, uint32_t to) {
            const TString mapping = TStringBuilder() << from << ' ' << to << ' ' << 1;
            WriteProcFile(filename, mapping);
        }

        enum class EProbeResult {
            Supported,
            Unsupported,
            TimedOut,
        };

        EProbeResult ProbeNetworkIsolation(ENetworkIsolationStrategy strategy, std::chrono::steady_clock::time_point deadline) {
            const pid_t pid = fork();
            if (pid < 0) {
                return EProbeResult::Unsupported;
            }

            if (pid == 0) {
                try {
                    UnshareNs(strategy);
                    _exit(0);
                } catch (...) {
                    _exit(1);
                }
            }

            int status = 0;
            for (;;) {
                const pid_t waitResult = waitpid(pid, &status, WNOHANG);
                if (waitResult == pid) {
                    return WIFEXITED(status) && WEXITSTATUS(status) == 0
                               ? EProbeResult::Supported
                               : EProbeResult::Unsupported;
                }
                if (waitResult < 0 && errno != EINTR) {
                    return EProbeResult::Unsupported;
                }
                if (std::chrono::steady_clock::now() >= deadline) {
                    Cerr << "Warning: network isolation probe timed out (pid " << pid
                         << ", strategy " << (strategy == ENetworkIsolationStrategy::Direct ? "direct" : "apparmor-rootlesskit")
                         << "); disabling network isolation" << Endl;
                    kill(pid, SIGKILL);
                    // SIGKILL does not immediately finish an uninterruptible syscall.
                    // Reap in the background so cleanup cannot block server startup.
                    SystemThreadFactory()->Run([pid]() {
                        int status = 0;
                        while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {
                        }
                    });
                    return EProbeResult::TimedOut;
                }
                Sleep(TDuration::MilliSeconds(1));
            }
        }
    } // namespace

    ENetworkIsolationStrategy DetectNetworkIsolationStrategy() {
        const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(15);
        for (const auto strategy : {ENetworkIsolationStrategy::Direct, ENetworkIsolationStrategy::AppArmorRootlesskit}) {
            const auto result = ProbeNetworkIsolation(strategy, deadline);
            if (result == EProbeResult::Supported) {
                return strategy;
            }
            if (result == EProbeResult::TimedOut) {
                // A timed-out probe starts a reaper thread; do not fork another probe afterwards.
                break;
            }
        }

        return ENetworkIsolationStrategy::Unsupported;
    }

    void UnshareNs(ENetworkIsolationStrategy strategy) {
        Y_ASSERT(strategy != ENetworkIsolationStrategy::Unsupported);
        if (strategy == ENetworkIsolationStrategy::AppArmorRootlesskit) {
            ChangeAppArmorProfile();
        }

        char hostbuffer[256] = {};
        if (gethostname(hostbuffer, sizeof(hostbuffer)) != 0) {
            ythrow TSystemError() << "Cannot read hostname before creating network namespace";
        }
        hostbuffer[sizeof(hostbuffer) - 1] = '\0';
        TString newHostName(hostbuffer);

        uid_t real_euid = geteuid();
        gid_t real_egid = getegid();
        int unshare_flags = CLONE_NEWNET | CLONE_NEWUSER | CLONE_NEWUTS;

        if (unshare(unshare_flags) != 0) {
            ythrow TSystemError() << "Cannot create user, network and UTS namespaces";
        }
        if (sethostname(newHostName.c_str(), newHostName.size()) != 0) {
            ythrow TSystemError() << "Cannot restore hostname in private UTS namespace";
        }

        MapId("/proc/self/uid_map", 0, real_euid);
        SetGroupsDeny();
        MapId("/proc/self/gid_map", 0, real_egid);

        NNetNs::IfUp("lo", "127.0.0.1", "255.0.0.0");
    }

    bool LinuxBecomeSubreaper(std::function<void()> cleanupAfterFork) {
        if (SubreaperChildPid) {
            return true;
        }
        if (prctl(PR_SET_CHILD_SUBREAPER, 1) != 0) {
            return false;
        }
        sigset_t oldmask, newmask;
        Y_ABORT_UNLESS(SigFillSet(&newmask) == 0);
        Y_ABORT_UNLESS(SigProcMask(SIG_SETMASK, &newmask, &oldmask) == 0);

        SubreaperChildPid = fork();
        if (SubreaperChildPid < 0) {
            ythrow TSystemError() << "Cannot fork";
        } else if (SubreaperChildPid == 0) {
            prctl(PR_SET_PDEATHSIG, SIGTERM);
            Y_ABORT_UNLESS(SigProcMask(SIG_SETMASK, &oldmask, nullptr) == 0);
            return true;
        }
        // Parent
        struct sigaction sa;
        memset(&sa, 0, sizeof(sa));
        sa.sa_handler = SIG_IGN;
        sa.sa_flags = SA_SIGINFO | SA_RESTART;

        sa.sa_handler = SigChildHandler;
        Y_ABORT_UNLESS(sigaction(SIGCHLD, &sa, nullptr) == 0);

        sa.sa_handler = ForwardSignal;
        Y_ABORT_UNLESS(sigaction(SIGABRT, &sa, nullptr) == 0);
        Y_ABORT_UNLESS(sigaction(SIGHUP, &sa, nullptr) == 0);
        Y_ABORT_UNLESS(sigaction(SIGINT, &sa, nullptr) == 0);
        Y_ABORT_UNLESS(sigaction(SIGQUIT, &sa, nullptr) == 0);
        Y_ABORT_UNLESS(sigaction(SIGTERM, &sa, nullptr) == 0);
        Y_ABORT_UNLESS(SigProcMask(SIG_SETMASK, &oldmask, nullptr) == 0);

        cleanupAfterFork();

        int status = 0;
        pid_t pid = 0;
        while (SubreaperChildStatus == -1 && (pid = waitpid(SubreaperChildPid, &status, 0)) < 0 && errno == EINTR) {
        }
        if (pid == SubreaperChildPid) {
            AtomicCas(&SubreaperChildStatus, ShellExitCode(status), -1);
        }
        TerminateChildren();
        _exit(SubreaperChildStatus);
        return true;
    }
#elif defined(_win_)
    void* WinCreateSubreaperJob() {
        HANDLE jobHandle = CreateJobObject(nullptr, nullptr);
        if (!jobHandle) {
            return nullptr;
        }
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION jobInfo = {};
        jobInfo.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
        if (!SetInformationJobObject(jobHandle, JobObjectExtendedLimitInformation, &jobInfo, sizeof(jobInfo))) {
            return nullptr;
        }
        if (!AssignProcessToJobObject(jobHandle, GetCurrentProcess())) {
            return nullptr;
        }
        return jobHandle;
    }
#endif
} // namespace NProcUtil
