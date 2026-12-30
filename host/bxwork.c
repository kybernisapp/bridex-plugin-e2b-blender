// Every process of one scene sees its own folder, $BX_WORK, as /work, and $BX_TMP
// as /tmp. Without BX_TMP, /tmp stays what it is.
//
// Agents' scripts use these fixed folders. In a cloud sandbox they are real
// folders; on a Mac many scenes share one system, so this library is loaded into
// Blender and its Python with DYLD_INSERT_LIBRARIES and rewrites the paths on
// their way to the system and back. It is not a guard: what a scene may touch is
// decided by the sandbox profile around it.
//
// macOS drops DYLD_INSERT_LIBRARIES for a binary with a hardened runtime (build.sh
// signs Blender and its Python again without it) and for the system's own programs,
// so /bin/sh and the like do not see the scene's /work and /tmp. The folders must exist
// when a process starts: their real paths are looked up once.
#include <copyfile.h>
#include <dirent.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <limits.h>
#include <objc/message.h>
#include <objc/runtime.h>
#include <spawn.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/attr.h>
#include <sys/clonefile.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/xattr.h>
#include <unistd.h>
#include <utime.h>

struct place {
    const char *name, *setting;  // what scripts write; the variable with the real folder
    size_t name_len;
    char real[PATH_MAX];  // links resolved
    size_t len;           // 0 = change nothing
};
static struct place work = {.name = "/work", .setting = "BX_WORK", .name_len = 5};
static struct place temp = {.name = "/tmp", .setting = "BX_TMP", .name_len = 4};

static const char *skip_slashes(const char *p) {
    while (p[0] == '/' && p[1] == '/') p++;
    return p;
}

static int starts_with(const char *p, const char *folder, size_t len) {
    return !strncmp(p, folder, len) && (p[len] == '/' || !p[len]);
}

// The place a path leads to, or NULL. *rest is what follows its name, "" or "/x".
static const struct place *place_of(const char *p, const char **rest) {
    if (!p || *p != '/') return NULL;
    p = skip_slashes(p);
    if (temp.len && starts_with(p, "/private", 8)) {  // /tmp is a link to /private/tmp
        const char *q = skip_slashes(p + 8);
        if (starts_with(q, temp.name, temp.name_len)) p = q;
    }
    const struct place *all[] = {&work, &temp};
    for (int i = 0; i < 2; i++)
        if (all[i]->len && starts_with(p, all[i]->name, all[i]->name_len)) {
            *rest = p + all[i]->name_len;
            return all[i];
        }
    return NULL;
}

// /work/x -> $BX_WORK/x, written to buf. A result that does not fit is left as it
// was: cut short, it would name another file.
static const char *to_real(const char *p, char buf[PATH_MAX]) {
    const char *rest;
    const struct place *at = place_of(p, &rest);
    if (!at || at->len + strlen(rest) + 1 > PATH_MAX) return p;
    memcpy(buf, at->real, at->len);
    strcpy(buf + at->len, rest);
    return buf;
}

// $BX_WORK/x -> /work/x, in place. The bytes set free are cleared: Python's fcntl
// returns the whole buffer, and the real path would show behind the new one.
static char *to_scene(char *p) {
    const struct place *all[] = {&work, &temp};
    for (int i = 0; p && i < 2; i++) {
        const struct place *at = all[i];
        if (!at->len || !starts_with(p, at->real, at->len)) continue;
        size_t rest = strlen(p + at->len);
        memcpy(p, at->name, at->name_len);
        memmove(p + at->name_len, p + at->len, rest);
        memset(p + at->name_len + rest, 0, at->len - at->name_len);
        break;
    }
    return p;
}

// dyld sends calls of `theirs` from every other image to `mine`
#define REPLACE(mine, theirs)                                                         \
    __attribute__((used, section("__DATA,__interpose"))) static const struct {        \
        const void *to, *from;                                                        \
    } replace_##mine = {(const void *)mine, (const void *)theirs};

// a function whose paths only go in: P(p) and Q(q) are the real ones
#define P(p) to_real(p, b1)
#define Q(q) to_real(q, b2)
#define ONE_PATH(ret, name, params, call)                                             \
    static ret bx_##name params {                                                     \
        char b1[PATH_MAX];                                                            \
        return call;                                                                  \
    }                                                                                 \
    REPLACE(bx_##name, name)
#define TWO_PATHS(ret, name, params, call)                                            \
    static ret bx_##name params {                                                     \
        char b1[PATH_MAX], b2[PATH_MAX];                                              \
        return call;                                                                  \
    }                                                                                 \
    REPLACE(bx_##name, name)

// --- open

static int bx_open(const char *p, int flags, ...) {
    char b1[PATH_MAX];
    va_list a;
    va_start(a, flags);
    int mode = flags & O_CREAT ? va_arg(a, int) : 0;
    va_end(a);
    return open(P(p), flags, mode);
}
REPLACE(bx_open, open)

static int bx_openat(int dir, const char *p, int flags, ...) {
    char b1[PATH_MAX];
    va_list a;
    va_start(a, flags);
    int mode = flags & O_CREAT ? va_arg(a, int) : 0;
    va_end(a);
    return openat(dir, P(p), flags, mode);
}
REPLACE(bx_openat, openat)

// the SDK's headers pick one of two symbols for these; the bundle has callers of both
FILE *fopen_plain(const char *, const char *) __asm("_fopen");
FILE *fopen_extsn(const char *, const char *) __asm("_fopen$DARWIN_EXTSN");
char *realpath_plain(const char *, char *) __asm("_realpath");
char *realpath_extsn(const char *, char *) __asm("_realpath$DARWIN_EXTSN");

ONE_PATH(FILE *, fopen_plain, (const char *p, const char *mode), fopen_plain(P(p), mode))
ONE_PATH(FILE *, fopen_extsn, (const char *p, const char *mode), fopen_extsn(P(p), mode))
ONE_PATH(DIR *, opendir, (const char *p), opendir(P(p)))
ONE_PATH(int, scandir, (const char *p, struct dirent ***names, int (*pick)(const struct dirent *), int (*order)(const struct dirent **, const struct dirent **)), scandir(P(p), names, pick, order))
ONE_PATH(int, truncate, (const char *p, off_t size), truncate(P(p), size))

// the template is filled in place, so the new name goes back to the caller's string
static void give_name(char *t, const char *made) {
    const char *rest;
    const struct place *at = place_of(t, &rest);
    strcpy((char *)rest, made + at->len);
}

static int bx_mkstemp(char *t) {
    char b1[PATH_MAX];
    if (P(t) == t) return mkstemp(t);
    int fd = mkstemp(b1);
    give_name(t, b1);
    return fd;
}
REPLACE(bx_mkstemp, mkstemp)

static char *bx_mkdtemp(char *t) {
    char b1[PATH_MAX];
    if (P(t) == t) return mkdtemp(t);
    char *made = mkdtemp(b1);
    give_name(t, b1);
    return made ? t : NULL;
}
REPLACE(bx_mkdtemp, mkdtemp)

// --- look

ONE_PATH(int, stat, (const char *p, struct stat *s), stat(P(p), s))
ONE_PATH(int, lstat, (const char *p, struct stat *s), lstat(P(p), s))
ONE_PATH(int, fstatat, (int dir, const char *p, struct stat *s, int flags), fstatat(dir, P(p), s, flags))
ONE_PATH(int, statfs, (const char *p, struct statfs *s), statfs(P(p), s))
ONE_PATH(int, access, (const char *p, int mode), access(P(p), mode))
ONE_PATH(int, faccessat, (int dir, const char *p, int mode, int flags), faccessat(dir, P(p), mode, flags))
ONE_PATH(long, pathconf, (const char *p, int what), pathconf(P(p), what))
ONE_PATH(int, getattrlist, (const char *p, void *list, void *buf, size_t size, unsigned options), getattrlist(P(p), list, buf, size, options))
ONE_PATH(ssize_t, getxattr, (const char *p, const char *name, void *value, size_t size, uint32_t pos, int options), getxattr(P(p), name, value, size, pos, options))
ONE_PATH(ssize_t, listxattr, (const char *p, char *names, size_t size, int options), listxattr(P(p), names, size, options))

// --- make, move, remove

ONE_PATH(int, chdir, (const char *p), chdir(P(p)))
ONE_PATH(int, mkdir, (const char *p, mode_t mode), mkdir(P(p), mode))
ONE_PATH(int, mkdirat, (int dir, const char *p, mode_t mode), mkdirat(dir, P(p), mode))
ONE_PATH(int, mkfifo, (const char *p, mode_t mode), mkfifo(P(p), mode))
ONE_PATH(int, mknod, (const char *p, mode_t mode, dev_t dev), mknod(P(p), mode, dev))
ONE_PATH(int, rmdir, (const char *p), rmdir(P(p)))
ONE_PATH(int, unlink, (const char *p), unlink(P(p)))
ONE_PATH(int, unlinkat, (int dir, const char *p, int flags), unlinkat(dir, P(p), flags))
ONE_PATH(int, remove, (const char *p), remove(P(p)))
TWO_PATHS(int, rename, (const char *p, const char *q), rename(P(p), Q(q)))
TWO_PATHS(int, renameat, (int dir, const char *p, int to, const char *q), renameat(dir, P(p), to, Q(q)))
TWO_PATHS(int, renamex_np, (const char *p, const char *q, unsigned flags), renamex_np(P(p), Q(q), flags))
// the target of a link is stored as the real path: the kernel follows it by itself
TWO_PATHS(int, symlink, (const char *p, const char *q), symlink(P(p), Q(q)))
TWO_PATHS(int, symlinkat, (const char *p, int dir, const char *q), symlinkat(P(p), dir, Q(q)))
TWO_PATHS(int, link, (const char *p, const char *q), link(P(p), Q(q)))
TWO_PATHS(int, linkat, (int dir, const char *p, int to, const char *q, int flags), linkat(dir, P(p), to, Q(q), flags))
TWO_PATHS(int, copyfile, (const char *p, const char *q, copyfile_state_t state, copyfile_flags_t flags), copyfile(P(p), Q(q), state, flags))
TWO_PATHS(int, clonefile, (const char *p, const char *q, uint32_t flags), clonefile(P(p), Q(q), flags))

// --- mode, owner, flags, times (shutil.copy2 and copytree set them all)

ONE_PATH(int, chmod, (const char *p, mode_t mode), chmod(P(p), mode))
ONE_PATH(int, lchmod, (const char *p, mode_t mode), lchmod(P(p), mode))
ONE_PATH(int, fchmodat, (int dir, const char *p, mode_t mode, int flags), fchmodat(dir, P(p), mode, flags))
ONE_PATH(int, chown, (const char *p, uid_t user, gid_t group), chown(P(p), user, group))
ONE_PATH(int, lchown, (const char *p, uid_t user, gid_t group), lchown(P(p), user, group))
ONE_PATH(int, fchownat, (int dir, const char *p, uid_t user, gid_t group, int flags), fchownat(dir, P(p), user, group, flags))
ONE_PATH(int, chflags, (const char *p, unsigned flags), chflags(P(p), flags))
ONE_PATH(int, lchflags, (const char *p, unsigned flags), lchflags(P(p), flags))
ONE_PATH(int, utime, (const char *p, const struct utimbuf *t), utime(P(p), t))
ONE_PATH(int, utimes, (const char *p, const struct timeval *t), utimes(P(p), t))
ONE_PATH(int, lutimes, (const char *p, const struct timeval *t), lutimes(P(p), t))
ONE_PATH(int, utimensat, (int dir, const char *p, const struct timespec *t, int flags), utimensat(dir, P(p), t, flags))

// --- run (the program itself; its arguments are its own business)

ONE_PATH(int, execv, (const char *p, char *const *argv), execv(P(p), argv))
ONE_PATH(int, execve, (const char *p, char *const *argv, char *const *env), execve(P(p), argv, env))
ONE_PATH(int, posix_spawn, (pid_t *pid, const char *p, const posix_spawn_file_actions_t *fa, const posix_spawnattr_t *at, char *const *argv, char *const *env), posix_spawn(pid, P(p), fa, at, argv, env))
ONE_PATH(int, posix_spawnp, (pid_t *pid, const char *p, const posix_spawn_file_actions_t *fa, const posix_spawnattr_t *at, char *const *argv, char *const *env), posix_spawnp(pid, P(p), fa, at, argv, env))

static __attribute__((noinline)) void *dlopen_in_scene(const char *p, int mode) {
    char b1[PATH_MAX];
    return dlopen(P(p), mode);
}

// dlopen finds @rpath and @loader_path by its caller's address, so for any other
// path it must look as if the caller itself called it: a tail call, not a wrapper
static void *bx_dlopen(const char *p, int mode) {
    const char *rest;
    if (place_of(p, &rest)) return dlopen_in_scene(p, mode);
    __attribute__((musttail)) return dlopen(p, mode);
}
REPLACE(bx_dlopen, dlopen)

// --- paths that come back from the system: a script prints one, the agent asks for that file

static char *bx_getcwd(char *buf, size_t size) {
    return to_scene(getcwd(buf, size));
}
REPLACE(bx_getcwd, getcwd)

// on failure the caller's buffer holds the path that failed, or what was in it before
#define REALPATH(which)                                    \
    static char *bx_##which(const char *p, char *out) {    \
        char b1[PATH_MAX];                                 \
        const char *r = P(p);                              \
        if (r != p && out) *out = 0;                       \
        char *found = which(r, out);                       \
        if (!found && out) to_scene(out);                  \
        return to_scene(found);                            \
    }                                                      \
    REPLACE(bx_##which, which)
REALPATH(realpath_plain)
REALPATH(realpath_extsn)

// readlink does not end its answer with a zero and cuts it to the caller's size
static ssize_t give_link(char *link, ssize_t n, char *out, size_t size) {
    if (n < 0) return n;
    link[n] = 0;
    size_t len = strlen(to_scene(link));
    if (len > size) len = size;
    memcpy(out, link, len);
    return (ssize_t)len;
}

static ssize_t bx_readlink(const char *p, char *out, size_t size) {
    char b1[PATH_MAX], link[PATH_MAX];
    return give_link(link, readlink(P(p), link, sizeof link - 1), out, size);
}
REPLACE(bx_readlink, readlink)

static ssize_t bx_readlinkat(int dir, const char *p, char *out, size_t size) {
    char b1[PATH_MAX], link[PATH_MAX];
    return give_link(link, readlinkat(dir, P(p), link, sizeof link - 1), out, size);
}
REPLACE(bx_readlinkat, readlinkat)

static int bx_fcntl(int fd, int cmd, ...) {
    va_list a;
    va_start(a, cmd);
    void *arg = va_arg(a, void *);  // an int, a pointer or nothing: passed on as it came
    va_end(a);
    int r = fcntl(fd, cmd, arg);
    if (cmd == F_GETPATH && r != -1) to_scene(arg);
    return r;
}
REPLACE(bx_fcntl, fcntl)

// --- start

// Blender lists the mounted volumes for its file browser at start, even without a
// window, and hangs there when a network drive is dead. A scene needs none of them.
static id no_volumes(id self, SEL cmd, id keys, unsigned long options) {
    (void)self, (void)cmd, (void)keys, (void)options;
    return ((id(*)(Class, SEL))objc_msgSend)(objc_getClass("NSArray"), sel_registerName("array"));
}

static void find_place(struct place *at) {
    const char *folder = getenv(at->setting);
    if (!folder) return;
    // to_scene works in place, so the real path must not be shorter than the name
    if (realpath(folder, at->real) && strlen(at->real) >= at->name_len) at->len = strlen(at->real);
    else dprintf(2, "bxwork: %s is not redirected, %s=%s is not usable\n", at->name, at->setting, folder);
}

__attribute__((constructor)) static void start(void) {
    find_place(&work);
    find_place(&temp);

    // there only in a program that uses Foundation: Blender does, Python does not
    Class files = objc_getClass("NSFileManager");
    Method list = files ? class_getInstanceMethod(files, sel_registerName("mountedVolumeURLsIncludingResourceValuesForKeys:options:")) : NULL;
    if (list) method_setImplementation(list, (IMP)no_volumes);
}
