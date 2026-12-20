/* custody-drive: the one program that may reach the Research drive's trash from launchd
 * (storage policy v5, D55; Lodewijk 2026-12-09, E3001 "Launcher instead").
 *
 * macOS charges a launchd job's disk access to the program launchd starts, and its children
 * inherit it. Full Disk Access is granted to this binary only, never to an interpreter: it
 * takes no arguments, clears the environment, and runs exactly two fixed commands, each to
 * completion, one after another:
 *     /usr/bin/python3 -I /usr/local/bin/custody.py purge
 *     /usr/bin/python3 -I /usr/local/bin/custody.py trash-offload
 * Both files are root-owned; this binary is installed root:wheel 755 in /usr/local/bin. Their
 * output and both exit codes are appended, with times, to
 *     ~/agent/notes/data-locations/custody/custody-drive.log  (public-text: ok)
 * which storage_daily.py reads for its "caches in the trash" and "trash offload" sections.
 * Exit 0 when both steps exit 0, else 1; 2 when refused (arguments, wrong user, no log).
 * No shell, no PATH lookup: absolute paths only.
 *
 * Build (shipped):  /usr/bin/clang -O2 -Wall -Werror -o custody-drive custody_drive.c
 * arm64 links carry an ad-hoc signature, so the grant follows this exact binary (its cdhash):
 * a rebuild needs the grant again. The test build overrides the paths below with -D; the
 * shipped build defines none of them.
 */
#include <errno.h>
#include <fcntl.h>
#include <pwd.h>
#include <spawn.h>
#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifndef PYTHON
#define PYTHON "/usr/bin/python3"
#endif
#ifndef CUSTODY
#define CUSTODY "/usr/local/bin/custody.py"
#endif
#ifndef RUN_UID
#define RUN_UID 502
#endif
#define LOG_REL "/agent/notes/data-locations/custody/custody-drive.log"

static void stamp(char *buf, size_t n) {
    time_t t = time(NULL);
    struct tm tm;
    localtime_r(&t, &tm);
    strftime(buf, n, "%Y-%m-%dT%H:%M:%S%z", &tm);
}

static int run(int logfd, char *const envp[], const char *step) {
    char ts[40];
    char *const argv[] = {PYTHON, "-I", CUSTODY, (char *)step, NULL};
    posix_spawn_file_actions_t fa;
    pid_t pid;
    int st, rc;

    stamp(ts, sizeof ts);
    dprintf(logfd, "%s step %s\n", ts, step);
    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_addopen(&fa, 0, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_adddup2(&fa, logfd, 1);
    posix_spawn_file_actions_adddup2(&fa, logfd, 2);
    rc = posix_spawn(&pid, PYTHON, &fa, NULL, argv, envp);
    posix_spawn_file_actions_destroy(&fa);
    if (rc != 0) {
        dprintf(logfd, "custody-drive: cannot start %s: %s\n", PYTHON, strerror(rc));
        rc = 127;
    } else {
        while (waitpid(pid, &st, 0) < 0 && errno == EINTR)
            ;
        rc = WIFEXITED(st) ? WEXITSTATUS(st) : 128 + (WIFSIGNALED(st) ? WTERMSIG(st) : 0);
    }
    stamp(ts, sizeof ts);
    dprintf(logfd, "%s exit %s %d\n", ts, step, rc);
    return rc;
}

int main(int argc, char **argv) {
    char home[1024], path[1200], ts[40];
    char henv[1100];
    int logfd, purge, offload;
    (void)argv;

    if (argc != 1) {
        fprintf(stderr, "custody-drive: takes no arguments; refused\n");
        return 2;
    }
    if (getuid() != RUN_UID) {
        fprintf(stderr, "custody-drive: runs only as uid %d; refused\n", RUN_UID);
        return 2;
    }
#ifdef TEST_HOME
    snprintf(home, sizeof home, "%s", TEST_HOME);
#else
    struct passwd *pw = getpwuid(RUN_UID);
    if (pw == NULL || pw->pw_dir == NULL || pw->pw_dir[0] != '/') {
        fprintf(stderr, "custody-drive: no home for uid %d; refused\n", RUN_UID);
        return 2;
    }
    snprintf(home, sizeof home, "%s", pw->pw_dir);
#endif
    snprintf(henv, sizeof henv, "HOME=%s", home);
    char *const envp[] = {"PATH=/usr/bin:/bin:/usr/sbin:/sbin", henv, NULL};

    snprintf(path, sizeof path, "%s%s", home, LOG_REL);
    logfd = open(path, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0644);
    if (logfd < 0) {
        fprintf(stderr, "custody-drive: cannot open %s: %s; refused\n", path, strerror(errno));
        return 2;
    }
    stamp(ts, sizeof ts);
    dprintf(logfd, "%s start\n", ts);
    purge = run(logfd, envp, "purge");
    offload = run(logfd, envp, "trash-offload");
    stamp(ts, sizeof ts);
    dprintf(logfd, "%s end purge=%d trash-offload=%d\n", ts, purge, offload);
    close(logfd);
    return (purge == 0 && offload == 0) ? 0 : 1;
}
