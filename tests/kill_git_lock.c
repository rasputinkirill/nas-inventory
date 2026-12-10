#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int watched_fd = -1;

static int open_and_watch(const char *symbol, const char *path, int flags, mode_t mode)
{
    int (*real_open)(const char *, int, ...) = dlsym(RTLD_NEXT, symbol);
    int fd = real_open(path, flags, mode);
    const char *target = getenv("NAS_TEST_LOCK_PATH");
    const char *repository = getenv("NAS_TEST_REPOSITORY");
    char cwd[PATH_MAX];
    if (fd >= 0 && (flags & O_CREAT) && (flags & O_EXCL) && target && repository
        && getcwd(cwd, sizeof(cwd)) && !strcmp(cwd, repository)) {
        size_t length = strlen(path), target_length = strlen(target);
        if (length >= target_length && !strcmp(path + length - target_length, target)) {
            if (!getenv("NAS_TEST_KILL_ON_WRITE"))
                kill(getpid(), SIGKILL);
            watched_fd = fd;
        }
    }
    return fd;
}

#define WATCH_OPEN(name) \
int name(const char *path, int flags, ...) \
{ \
    mode_t mode = 0; \
    if ((flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE) { \
        va_list args; \
        va_start(args, flags); \
        mode = va_arg(args, mode_t); \
        va_end(args); \
    } \
    return open_and_watch(#name, path, flags, mode); \
}

WATCH_OPEN(open)
WATCH_OPEN(open64)

ssize_t write(int fd, const void *buffer, size_t count)
{
    ssize_t (*real_write)(int, const void *, size_t) = dlsym(RTLD_NEXT, "write");
    ssize_t result = real_write(fd, buffer, count);
    if (fd == watched_fd && result > 0)
        kill(getpid(), SIGKILL);
    return result;
}
