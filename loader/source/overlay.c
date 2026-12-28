#include <switch.h>
#include <switch/runtime/devices/romfs_dev.h>

#include <string.h>
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#include <stddef.h>
#include <stdarg.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/iosupport.h>

#include "overlay.h"

/* ------------------------------------------------------------------------- */
/* Layout / ABI checks (newlib + libnx devkitPro, same toolchain as targets) */
/* ------------------------------------------------------------------------- */

_Static_assert(offsetof(struct _reent, _errno) == 0, "unexpected _reent._errno offset");
_Static_assert(offsetof(struct _reent, deviceData) == 568, "unexpected _reent.deviceData offset");
_Static_assert(sizeof(devoptab_t) == 256, "unexpected devoptab_t size");

/* ------------------------------------------------------------------------- */
/* Constants                                                                 */
/* ------------------------------------------------------------------------- */

#define OVL_PATH_MAX 1024
#define OVL_NAME_MAX 255
#define OVL_ROMFS_ARENA_SIZE (2u * 1024u * 1024u)
#define ROMFS_NONE 0xFFFFFFFFu
#define OVL_ERR_NO_SD MAKERESULT(Module_Libnx, LibnxError_NotFound)

/* ThreadVars lives at armGetTls() + 0x1e0; tls_tp is at ThreadVars + 0x18.
 * __aarch64_read_tp() loads this slot from TPIDRRO_EL0 + 504. */
#define OVL_TLS_TP_OFFSET 0x1f8

/* ------------------------------------------------------------------------- */
/* Globals                                                                   */
/* ------------------------------------------------------------------------- */

static bool g_overlay_initialized = false;
static u64 g_loader_tls_tp = 0;
static char g_cwd[OVL_PATH_MAX] = "/";

static FsFileSystem g_sd_fs;
static bool g_sd_ok = false;
static FsFileSystem *g_target_sdmc_fs = NULL;

static u8 g_romfs_arena[OVL_ROMFS_ARENA_SIZE] __attribute__((aligned(8)));

typedef struct {
    bool storage_open;
    bool tables_loaded;
    bool has_payload;
    FsStorage storage;
    romfs_header hdr;
    u8 *dir_table;
    u32 dir_table_size;
    u8 *file_table;
    u32 file_table_size;
    u32 payload_off;
} ovl_romfs_t;

static ovl_romfs_t g_romfs;
static bool g_romfs_first = false; /* patch NSP: prefer RomFS payload over SD */

typedef enum {
    OVL_NONE = 0,
    OVL_FILE = 1,
    OVL_DIR = 2,
} ovl_kind_t;

typedef struct {
    u32 dir_off;
    u32 file_off;
    u64 data_off;
    u64 data_size;
} romfs_entry_t;

static size_t ovl_strnlen(const char *s, size_t max) {
    size_t n = 0;
    while (n < max && s[n] != '\0')
        n++;
    return n;
}

/* ------------------------------------------------------------------------- */
/* Loader TLS handling                                                       */
/*                                                                           */
/* Loader libnx code accesses its own TLS variables (g_fsPriority) through   */
/* ThreadVars.tls_tp.  After the target's newlibSetup() this slot points to  */
/* the target's TLS, so temporarily point it back at the loader's TLS block  */
/* around every libnx FS call.                                               */
/* ------------------------------------------------------------------------- */

static inline u64 *ovl_tls_tp_slot(void) {
    return (u64 *)((u8 *)armGetTls() + OVL_TLS_TP_OFFSET);
}

static inline u64 ovl_tls_enter(void) {
    u64 *slot = ovl_tls_tp_slot();
    u64 saved = *slot;
    *slot = g_loader_tls_tp;
    return saved;
}

static inline void ovl_tls_leave(u64 saved) {
    *ovl_tls_tp_slot() = saved;
}

/* ------------------------------------------------------------------------- */
/* SD debug log (sdmc:/nsp-nrobuilder-debug.log)                             */
/* ------------------------------------------------------------------------- */

#define OVL_LOG_PATH "/nsp-nrobuilder-debug.log"
#define OVL_LOG_MAX_LINES 800

static int g_log_started = 0;
static int g_log_lines = 0;
static int g_dbg_open_entries = 0;
static int g_dbg_open_this_logged = 0;
static int g_dbg_io_lines = 0;
static int g_dbg_meta_lines = 0;
static int g_dbg_stat_lines = 0;
static int g_dbg_fsentry_lines = 0;

static char *ovl_fmt_uint(char *p, char *end, unsigned long long v, int base) {
    char tmp[24];
    int n = 0;
    if (v == 0) {
        tmp[n++] = '0';
    } else {
        while (v > 0 && n < (int)sizeof(tmp)) {
            unsigned d = (unsigned)(v % (unsigned)base);
            tmp[n++] = (char)(d < 10 ? ('0' + d) : ('a' + d - 10));
            v /= (unsigned)base;
        }
    }
    while (n > 0 && p < end) {
        char c = tmp[--n];
        *p++ = c;
    }
    return p;
}

static int ovl_vformat(char *out, size_t cap, const char *fmt, va_list ap) {
    if (cap == 0)
        return 0;
    char *p = out;
    char *end = out + cap - 1;
    for (const char *f = fmt; *f && p < end; f++) {
        if (*f != '%') {
            *p++ = *f;
            continue;
        }
        f++;
        if (*f == '%') {
            *p++ = '%';
            continue;
        }
        int is_ll = 0, is_l = 0, is_z = 0;
        for (;;) {
            if (*f == 'l') {
                if (f[1] == 'l') {
                    is_ll = 1;
                    f += 2;
                } else {
                    is_l = 1;
                    f++;
                }
            } else if (*f == 'z') {
                is_z = 1;
                f++;
            } else {
                break;
            }
        }
        char spec = *f;
        if (spec == 'd') {
            int v = va_arg(ap, int);
            unsigned long long uv;
            if (v < 0) {
                if (p < end)
                    *p++ = '-';
                uv = (unsigned long long)(-(long long)v);
            } else {
                uv = (unsigned long long)v;
            }
            p = ovl_fmt_uint(p, end, uv, 10);
        } else if (spec == 'u' || spec == 'x') {
            unsigned long long v;
            if (is_ll)
                v = va_arg(ap, unsigned long long);
            else if (is_z)
                v = (unsigned long long)va_arg(ap, size_t);
            else if (is_l)
                v = (unsigned long long)va_arg(ap, unsigned long);
            else
                v = (unsigned long long)va_arg(ap, unsigned int);
            p = ovl_fmt_uint(p, end, v, spec == 'x' ? 16 : 10);
        } else if (spec == 'p') {
            void *vp = va_arg(ap, void *);
            if (p + 1 < end) {
                *p++ = '0';
                *p++ = 'x';
            }
            p = ovl_fmt_uint(p, end, (unsigned long long)(uintptr_t)vp, 16);
        } else if (spec == 's') {
            const char *s = va_arg(ap, const char *);
            if (!s)
                s = "(null)";
            while (*s && p < end)
                *p++ = *s++;
        } else if (spec == 'c') {
            char c = (char)va_arg(ap, int);
            if (p < end)
                *p++ = c;
        } else {
            if (p < end)
                *p++ = '%';
            if (p < end && spec)
                *p++ = spec;
        }
    }
    *p = '\0';
    return (int)(p - out);
}

void overlay_logf(const char *fmt, ...) {
    if (!g_sd_ok || g_log_lines >= OVL_LOG_MAX_LINES)
        return;

    char buf[384];
    va_list ap;
    va_start(ap, fmt);
    int n = ovl_vformat(buf, sizeof(buf) - 1, fmt, ap);
    va_end(ap);
    if (n < 0)
        return;
    if ((size_t)n > sizeof(buf) - 2)
        n = (int)(sizeof(buf) - 2);
    buf[n++] = '\n';
    buf[n] = '\0';

    u64 tp = ovl_tls_enter();
    if (!g_log_started) {
        (void)fsFsDeleteFile(&g_sd_fs, OVL_LOG_PATH);
        (void)fsFsCreateFile(&g_sd_fs, OVL_LOG_PATH, 0, 0);
        g_log_started = 1;
    }
    FsFile f;
    Result rc = fsFsOpenFile(&g_sd_fs, OVL_LOG_PATH,
                             FsOpenMode_Read | FsOpenMode_Write | FsOpenMode_Append, &f);
    if (R_SUCCEEDED(rc)) {
        s64 sz = 0;
        if (R_FAILED(fsFileGetSize(&f, &sz)))
            sz = 0;
        (void)fsFileWrite(&f, sz, buf, (u64)n, FsWriteOption_Flush);
        fsFileClose(&f);
        g_log_lines++;
    }
    ovl_tls_leave(tp);
}

/* ------------------------------------------------------------------------- */
/* SD filesystem wrappers (loader FsFileSystem)                              */
/* ------------------------------------------------------------------------- */

static Result sd_get_type(const char *path, FsDirEntryType *out) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsGetEntryType(&g_sd_fs, path, out);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_open_file(const char *path, u32 mode, FsFile *out) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsOpenFile(&g_sd_fs, path, mode, out);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_create_file(const char *path) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsCreateFile(&g_sd_fs, path, 0, 0);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_delete_file(const char *path) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsDeleteFile(&g_sd_fs, path);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_create_dir(const char *path) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsCreateDirectory(&g_sd_fs, path);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_delete_dir(const char *path) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsDeleteDirectory(&g_sd_fs, path);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_rename_file(const char *src, const char *dst) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsRenameFile(&g_sd_fs, src, dst);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_rename_dir(const char *src, const char *dst) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsRenameDirectory(&g_sd_fs, src, dst);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_open_dir(const char *path, FsDir *out) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsOpenDirectory(&g_sd_fs, path,
                                  FsDirOpenMode_ReadDirs | FsDirOpenMode_ReadFiles, out);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_dir_read(FsDir *dir, s64 *total, FsDirectoryEntry *ent) {
    u64 tp = ovl_tls_enter();
    Result rc = fsDirRead(dir, total, 1, ent);
    ovl_tls_leave(tp);
    return rc;
}

static void sd_dir_close(FsDir *dir) {
    u64 tp = ovl_tls_enter();
    fsDirClose(dir);
    ovl_tls_leave(tp);
}

static void sd_file_close(FsFile *f) {
    u64 tp = ovl_tls_enter();
    fsFileClose(f);
    ovl_tls_leave(tp);
}

static Result sd_file_get_size(FsFile *f, s64 *out) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFileGetSize(f, out);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_file_set_size(FsFile *f, s64 size) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFileSetSize(f, size);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_file_read(FsFile *f, s64 off, void *buf, u64 len, u64 *got) {
    *got = 0;
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFileRead(f, off, buf, len, FsReadOption_None, got);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_file_write(FsFile *f, s64 off, const void *buf, size_t len) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFileWrite(f, off, buf, (u64)len, FsWriteOption_None);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_file_flush(FsFile *f) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFileFlush(f);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_get_free_space(s64 *out) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsGetFreeSpace(&g_sd_fs, "/", out);
    ovl_tls_leave(tp);
    return rc;
}

static Result sd_get_total_space(s64 *out) {
    if (!g_sd_ok)
        return OVL_ERR_NO_SD;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsGetTotalSpace(&g_sd_fs, "/", out);
    ovl_tls_leave(tp);
    return rc;
}

static int ovl_errno(Result rc) {
    switch ((u32)rc) {
        case 0x202u: /* Path does not exist */
            return ENOENT;
        case 0x402u: /* Path already exists */
            return EEXIST;
        case 0x2EE202u:
            return EINVAL;
        case 0x2EE602u:
            return ENAMETOOLONG;
        default:
            return EIO;
    }
}

static ovl_kind_t sd_entry_type(const char *path) {
    FsDirEntryType t;
    Result rc = sd_get_type(path, &t);
    if (R_SUCCEEDED(rc)) {
        if (t == FsDirEntryType_Dir)
            return OVL_DIR;
        if (t == FsDirEntryType_File)
            return OVL_FILE;
    }
    return OVL_NONE;
}

/* ------------------------------------------------------------------------- */
/* RomFS reader (in-memory tables, direct FS storage reads)                  */
/* ------------------------------------------------------------------------- */

static Result romfs_read_storage(u64 off, void *buf, size_t size) {
    if (!g_romfs.storage_open || size == 0)
        return 0;
    u8 *out = (u8 *)buf;
    size_t rem = size;
    u64 pos = off;
    u64 tp = ovl_tls_enter();
    Result rc = 0;
    while (rem > 0) {
        size_t chunk = rem > 0x100000 ? 0x100000 : rem;
        Result r = fsStorageRead(&g_romfs.storage, (s64)pos, out, (u64)chunk);
        if (R_VALUE(r) == 0xD401) {
            /* Certain memory ranges cannot be used directly for FS transfers:
             * fall back to a small bounce buffer like libnx's romfs_dev does. */
            u8 tmp[0x1000];
            size_t done = 0;
            while (done < chunk) {
                size_t sub = (chunk - done) > sizeof(tmp) ? sizeof(tmp) : (chunk - done);
                Result r2 = fsStorageRead(&g_romfs.storage, (s64)(pos + done), tmp, (u64)sub);
                if (R_FAILED(r2)) {
                    rc = r2;
                    break;
                }
                memcpy(out + done, tmp, sub);
                done += sub;
            }
            if (R_FAILED(rc))
                break;
        } else if (R_FAILED(r)) {
            rc = r;
            break;
        }
        out += chunk;
        pos += chunk;
        rem -= chunk;
    }
    ovl_tls_leave(tp);
    return rc;
}

static const romfs_dir *romfs_dir_ptr(u32 off) {
    if (off == ROMFS_NONE)
        return NULL;
    if ((u64)off + sizeof(romfs_dir) > (u64)g_romfs.dir_table_size)
        return NULL;
    const romfs_dir *d = (const romfs_dir *)(g_romfs.dir_table + off);
    if ((u64)off + sizeof(romfs_dir) + (u64)d->nameLen > (u64)g_romfs.dir_table_size)
        return NULL;
    return d;
}

static const romfs_file *romfs_file_ptr(u32 off) {
    if (off == ROMFS_NONE)
        return NULL;
    if ((u64)off + sizeof(romfs_file) > (u64)g_romfs.file_table_size)
        return NULL;
    const romfs_file *f = (const romfs_file *)(g_romfs.file_table + off);
    if ((u64)off + sizeof(romfs_file) + (u64)f->nameLen > (u64)g_romfs.file_table_size)
        return NULL;
    return f;
}

static bool romfs_find_child(u32 parent_off, const char *name, size_t len, bool want_dir,
                             u32 *out_off) {
    const romfs_dir *parent = romfs_dir_ptr(parent_off);
    if (!parent)
        return false;

    if (want_dir) {
        u32 guard = g_romfs.dir_table_size / 4u + 8u;
        u32 off = parent->childDir;
        while (off != ROMFS_NONE && guard-- > 0) {
            const romfs_dir *d = romfs_dir_ptr(off);
            if (!d)
                break;
            if ((size_t)d->nameLen == len && memcmp(d->name, name, len) == 0) {
                *out_off = off;
                return true;
            }
            off = d->sibling;
        }
        return false;
    }

    u32 guard = g_romfs.file_table_size / 4u + 8u;
    u32 off = parent->childFile;
    while (off != ROMFS_NONE && guard-- > 0) {
        const romfs_file *f = romfs_file_ptr(off);
        if (!f)
            break;
        if ((size_t)f->nameLen == len && memcmp(f->name, name, len) == 0) {
            *out_off = off;
            return true;
        }
        off = f->sibling;
    }
    return false;
}

/* Resolve an absolute virtual sdmc path ("/switch/port/file") in the RomFS
 * payload directory.  "/" maps to the payload directory itself. */
static ovl_kind_t romfs_resolve(const char *vpath, romfs_entry_t *out) {
    if (!g_romfs.has_payload || !g_romfs.tables_loaded)
        return OVL_NONE;
    if (out)
        memset(out, 0, sizeof(*out));
    if (vpath[0] != '/')
        return OVL_NONE;

    u32 cur = g_romfs.payload_off;
    const char *s = vpath + 1;
    if (*s == '\0') {
        if (out)
            out->dir_off = cur;
        return OVL_DIR;
    }

    for (;;) {
        const char *e = s;
        while (*e && *e != '/')
            e++;
        size_t len = (size_t)(e - s);
        bool last = (*e == '\0');
        u32 child_off = 0;

        if (romfs_find_child(cur, s, len, true, &child_off)) {
            if (last) {
                if (out)
                    out->dir_off = child_off;
                return OVL_DIR;
            }
            cur = child_off;
        } else if (last && romfs_find_child(cur, s, len, false, &child_off)) {
            const romfs_file *f = romfs_file_ptr(child_off);
            if (!f)
                return OVL_NONE;
            if (out) {
                out->file_off = child_off;
                out->data_off = g_romfs.hdr.fileDataOff + f->dataOff;
                out->data_size = f->dataSize;
            }
            return OVL_FILE;
        } else {
            return OVL_NONE;
        }

        s = e;
        if (*s == '/')
            s++;
    }
}

static bool romfs_mount_tables(void) {
    g_romfs.tables_loaded = false;
    g_romfs.has_payload = false;

    if (R_FAILED(romfs_read_storage(0, &g_romfs.hdr, sizeof(g_romfs.hdr))))
        return false;

    romfs_header *h = &g_romfs.hdr;
    if (h->dirTableSize == 0 || h->fileTableSize == 0)
        return false;
    if (h->dirTableSize > OVL_ROMFS_ARENA_SIZE || h->fileTableSize > OVL_ROMFS_ARENA_SIZE)
        return false;

    u64 file_off = ((u64)h->dirTableSize + 7ull) & ~7ull;
    if (file_off + h->fileTableSize > (u64)OVL_ROMFS_ARENA_SIZE)
        return false;

    s64 storage_size = 0;
    {
        u64 tp = ovl_tls_enter();
        Result rc = fsStorageGetSize(&g_romfs.storage, &storage_size);
        ovl_tls_leave(tp);
        if (R_FAILED(rc))
            storage_size = 0;
    }
    if (storage_size > 0) {
        if (h->dirTableOff + h->dirTableSize > (u64)storage_size ||
            h->fileTableOff + h->fileTableSize > (u64)storage_size)
            return false;
    }

    g_romfs.dir_table = g_romfs_arena;
    g_romfs.dir_table_size = (u32)h->dirTableSize;
    g_romfs.file_table = g_romfs_arena + file_off;
    g_romfs.file_table_size = (u32)h->fileTableSize;

    if (R_FAILED(romfs_read_storage(h->dirTableOff, g_romfs.dir_table, g_romfs.dir_table_size)))
        return false;
    if (R_FAILED(romfs_read_storage(h->fileTableOff, g_romfs.file_table, g_romfs.file_table_size)))
        return false;

    if (!romfs_dir_ptr(0))
        return false;

    u32 payload_off = 0;
    if (romfs_find_child(0, "payload", 7, true, &payload_off)) {
        g_romfs.payload_off = payload_off;
        g_romfs.has_payload = true;
    }
    g_romfs.tables_loaded = true;
    return true;
}

bool overlay_is_embed(void) {
    return g_romfs.has_payload;
}

static int ovl_ensure_parent_dirs(const char *vpath);

static int ovl_apply_patch_file(const char *vpath, const romfs_entry_t *rf) {
    int err = ovl_ensure_parent_dirs(vpath);
    if (err != 0)
        return err;

    /* Always overwrite target file on SD. */
    FsDirEntryType t;
    Result rc = sd_get_type(vpath, &t);
    if (R_SUCCEEDED(rc)) {
        if (t == FsDirEntryType_Dir) {
            /* Should not happen for file path; leave as error. */
            return -EISDIR;
        }
        rc = sd_delete_file(vpath);
        if (R_FAILED(rc))
            return -ovl_errno(rc);
    }

    rc = sd_create_file(vpath);
    if (R_FAILED(rc) && R_VALUE(rc) != 0x402)
        return -ovl_errno(rc);

    FsFile out;
    rc = sd_open_file(vpath, FsOpenMode_Write | FsOpenMode_Append, &out);
    if (R_FAILED(rc)) {
        (void)sd_delete_file(vpath);
        return -ovl_errno(rc);
    }

    u8 buf[0x1000];
    u64 pos = 0;
    while (pos < rf->data_size) {
        size_t chunk = (rf->data_size - pos) > sizeof(buf)
                           ? sizeof(buf)
                           : (size_t)(rf->data_size - pos);
        Result rr = romfs_read_storage(rf->data_off + pos, buf, chunk);
        if (R_FAILED(rr)) {
            sd_file_close(&out);
            (void)sd_delete_file(vpath);
            return -EIO;
        }
        Result wr = sd_file_write(&out, (s64)pos, buf, chunk);
        if (R_FAILED(wr)) {
            sd_file_close(&out);
            (void)sd_delete_file(vpath);
            return -ovl_errno(wr);
        }
        pos += chunk;
    }
    sd_file_close(&out);
    overlay_logf("patch: wrote '%s' (%llu bytes)", vpath, (unsigned long long)rf->data_size);
    return 0;
}

static int ovl_apply_patch_dir(u32 dir_off, const char *vpath);

static int ovl_apply_patch_dir(u32 dir_off, const char *vpath) {
    const romfs_dir *dir = romfs_dir_ptr(dir_off);
    if (!dir)
        return -EIO;

    /* Ensure directory exists on SD (root already exists as /). */
    if (!(vpath[0] == '/' && vpath[1] == '\0')) {
        FsDirEntryType t;
        Result rc = sd_get_type(vpath, &t);
        if (R_SUCCEEDED(rc)) {
            if (t != FsDirEntryType_Dir)
                return -ENOTDIR;
        } else {
            /* create */
            int err = ovl_ensure_parent_dirs(vpath);
            if (err != 0)
                return err;
            rc = sd_create_dir(vpath);
            if (R_FAILED(rc) && R_VALUE(rc) != 0x402)
                return -ovl_errno(rc);
        }
    }

    /* Files */
    u32 guard = g_romfs.file_table_size / 4u + 8u;
    u32 off = dir->childFile;
    while (off != ROMFS_NONE && guard-- > 0) {
        const romfs_file *f = romfs_file_ptr(off);
        if (!f)
            break;
        char child[OVL_PATH_MAX];
        size_t base = strlen(vpath);
        size_t name_len = (size_t)f->nameLen;
        bool need_slash = !(base == 1 && vpath[0] == '/');
        if (base + (need_slash ? 1 : 0) + name_len + 1 >= sizeof(child))
            return -ENAMETOOLONG;
        memcpy(child, vpath, base);
        size_t pos = base;
        if (need_slash)
            child[pos++] = '/';
        memcpy(child + pos, f->name, name_len);
        pos += name_len;
        child[pos] = '\0';

        romfs_entry_t rf;
        memset(&rf, 0, sizeof(rf));
        rf.file_off = off;
        rf.data_off = g_romfs.hdr.fileDataOff + f->dataOff;
        rf.data_size = f->dataSize;
        int err = ovl_apply_patch_file(child, &rf);
        if (err != 0) {
            overlay_logf("patch: FAILED file '%s' err=%d", child, err);
            return err;
        }
        off = f->sibling;
    }

    /* Dirs */
    guard = g_romfs.dir_table_size / 4u + 8u;
    off = dir->childDir;
    while (off != ROMFS_NONE && guard-- > 0) {
        const romfs_dir *d = romfs_dir_ptr(off);
        if (!d)
            break;
        char child[OVL_PATH_MAX];
        size_t base = strlen(vpath);
        size_t name_len = (size_t)d->nameLen;
        bool need_slash = !(base == 1 && vpath[0] == '/');
        if (base + (need_slash ? 1 : 0) + name_len + 1 >= sizeof(child))
            return -ENAMETOOLONG;
        memcpy(child, vpath, base);
        size_t pos = base;
        if (need_slash)
            child[pos++] = '/';
        memcpy(child + pos, d->name, name_len);
        pos += name_len;
        child[pos] = '\0';

        int err = ovl_apply_patch_dir(off, child);
        if (err != 0)
            return err;
        off = d->sibling;
    }
    return 0;
}

/* If romfs:/patchApply exists, copy all files from romfs:/payload to SD,
 * overwriting existing files. This allows a small "patch NSP" to update
 * files of an already-installed game on the SD card. */
bool overlay_apply_patch_payload(void) {
    if (!g_romfs.has_payload || !g_romfs.tables_loaded)
        return false;
    u32 marker = 0;
    if (!romfs_find_child(0, "patchApply", 10, false, &marker))
        return false;
    overlay_logf("patch: patchApply marker found, applying payload to SD...");
    int err = ovl_apply_patch_dir(g_romfs.payload_off, "/");
    if (err != 0) {
        overlay_logf("patch: apply FAILED err=%d", err);
        return false;
    }
    overlay_logf("patch: apply complete");
    return true;
}

/* ------------------------------------------------------------------------- */
/* Init / NRO loading helpers                                                */
/* ------------------------------------------------------------------------- */

bool overlay_init(void) {
    if (g_overlay_initialized)
        return g_romfs.has_payload;
    g_overlay_initialized = true;
    g_loader_tls_tp = *ovl_tls_tp_slot();
    g_cwd[0] = '/';
    g_cwd[1] = '\0';

    Result rc;
    {
        u64 tp = ovl_tls_enter();
        rc = fsOpenSdCardFileSystem(&g_sd_fs);
        ovl_tls_leave(tp);
    }
    if (R_SUCCEEDED(rc)) {
        g_sd_ok = true;
    } else {
        memset(&g_sd_fs, 0, sizeof(g_sd_fs));
        g_sd_ok = false;
    }
    overlay_logf("overlay_init: sd=%d rc=0x%lx", g_sd_ok ? 1 : 0, (unsigned long)(u32)rc);

    {
        u64 tp = ovl_tls_enter();
        rc = fsOpenDataStorageByCurrentProcess(&g_romfs.storage);
        ovl_tls_leave(tp);
    }
    if (R_SUCCEEDED(rc)) {
        g_romfs.storage_open = true;
        overlay_logf("overlay_init: storage open ok");
        bool ok = romfs_mount_tables();
        overlay_logf("overlay_init: romfs ok=%d tables=%d payload=%d dir=%lu file=%lu",
                     ok ? 1 : 0, g_romfs.tables_loaded ? 1 : 0, g_romfs.has_payload ? 1 : 0,
                     (unsigned long)g_romfs.dir_table_size, (unsigned long)g_romfs.file_table_size);
        /* Patch NSPs can include /overlayFirst to prefer RomFS payload over SD.
         * Default remains SD-first for normal embed builds. */
        if (g_romfs.tables_loaded) {
            u32 marker_off = 0;
            if (romfs_find_child(0, "overlayFirst", 12, false, &marker_off)) {
                g_romfs_first = true;
                overlay_logf("overlay_init: overlayFirst marker -> romfs-first");
            }
        }

        /* Patch NSP mode: copy payload files to SD, overwriting old versions.
         * This is used for small "update/patch" NSPs that carry only changed files. */
        if (g_romfs.has_payload && g_romfs.tables_loaded && g_sd_ok) {
            overlay_apply_patch_payload();
        }
    } else {
        overlay_logf("overlay_init: storage open FAILED rc=0x%lx", (unsigned long)(u32)rc);
    }

    return g_romfs.has_payload;
}

int overlay_romfs_read_root_file(const char *name, char *buf, size_t buf_size) {
    if (!g_romfs.tables_loaded || !buf || buf_size == 0)
        return -1;
    if (buf_size > 0x7FFFFFFFu)
        buf_size = 0x7FFFFFFFu;

    u32 off = 0;
    if (!romfs_find_child(0, name, strlen(name), false, &off))
        return -1;
    const romfs_file *f = romfs_file_ptr(off);
    if (!f)
        return -1;
    if (f->dataSize >= (u64)buf_size)
        return -1;
    if (f->dataSize > 0) {
        if (R_FAILED(romfs_read_storage(g_romfs.hdr.fileDataOff + f->dataOff, buf,
                                        (size_t)f->dataSize)))
            return -1;
    }
    buf[f->dataSize] = '\0';
    return (int)f->dataSize;
}

/* ------------------------------------------------------------------------- */
/* Path handling                                                             */
/* ------------------------------------------------------------------------- */

static int ovl_normalize(const char *in, char *out) {
    if (!in || !in[0])
        return -ENOENT;

    const char *p = in;
    for (const char *q = in; *q; q++) {
        if (*q == ':') {
            p = q + 1;
            break;
        }
        if (*q == '/')
            break;
    }
    if (*p == '\0')
        return -ENOENT;

    char combined[OVL_PATH_MAX];
    if (*p == '/') {
        size_t len = strlen(p);
        if (len >= sizeof(combined))
            return -ENAMETOOLONG;
        memcpy(combined, p, len + 1);
    } else {
        const char *cwd = g_cwd[0] ? g_cwd : "/";
        size_t cl = strlen(cwd);
        size_t pl = strlen(p);
        if (cl + 1 + pl + 1 > sizeof(combined))
            return -ENAMETOOLONG;
        memcpy(combined, cwd, cl);
        if (cl == 0 || combined[cl - 1] != '/')
            combined[cl++] = '/';
        memcpy(combined + cl, p, pl + 1);
    }

    size_t out_len = 0;
    out[out_len++] = '/';
    const char *s = combined;
    while (*s) {
        while (*s == '/')
            s++;
        if (!*s)
            break;
        const char *e = s;
        while (*e && *e != '/')
            e++;
        size_t clen = (size_t)(e - s);
        if (clen == 1 && s[0] == '.') {
            /* skip */
        } else if (clen == 2 && s[0] == '.' && s[1] == '.') {
            while (out_len > 1 && out[out_len - 1] != '/')
                out_len--;
            if (out_len > 1)
                out_len--;
        } else {
            size_t need = clen + (out_len > 1 ? 1 : 0);
            if (out_len + need >= OVL_PATH_MAX)
                return -ENAMETOOLONG;
            if (out_len > 1)
                out[out_len++] = '/';
            memcpy(out + out_len, s, clen);
            out_len += clen;
        }
        s = e;
        while (*s == '/')
            s++;
    }
    out[out_len] = '\0';
    return 0;
}

void overlay_set_default_cwd(const char *nro_path) {
    char tmp[OVL_PATH_MAX];
    if (ovl_normalize(nro_path, tmp) != 0) {
        g_cwd[0] = '/';
        g_cwd[1] = '\0';
        return;
    }
    char *slash = strrchr(tmp, '/');
    if (!slash || slash == tmp) {
        g_cwd[0] = '/';
        g_cwd[1] = '\0';
        return;
    }
    *slash = '\0';
    size_t len = strlen(tmp);
    if (len >= sizeof(g_cwd)) {
        g_cwd[0] = '/';
        g_cwd[1] = '\0';
        return;
    }
    memcpy(g_cwd, tmp, len + 1);
}

static ovl_kind_t ovl_resolve(const char *vpath, romfs_entry_t *rf) {
    if (vpath[0] == '/' && vpath[1] == '\0')
        return OVL_DIR;
    ovl_kind_t k = sd_entry_type(vpath);
    if (k != OVL_NONE)
        return k;
    if (g_romfs.has_payload)
        return romfs_resolve(vpath, rf);
    return OVL_NONE;
}

/* Replacement for the target's fsFsGetEntryType().  Some runtime code
 * (Max Payne's NtQueryFullAttributesFile / FillNetworkInfo path) bypasses
 * newlib/devoptab and asks libnx's FS service wrapper directly whether a
 * path below sdmc: exists.  Calls to fsFsGetEntryType in the target NRO are
 * redirected here by overlay_patch_nro(), so the direct check sees the same
 * SD-first / RomFS-fallback view as the patched devoptab.
 *
 * The target passes the device-relative path produced by
 * fsdevTranslatePath() (e.g. "/switch/MPayne-nx/game").  Only the target's
 * embedded sdmc device is handled here; all other devices return to the
 * normal libnx implementation. */
Result overlay_fs_entry_type_hook(FsFileSystem *fs, const char *path,
                                  FsDirEntryType *out) {
    if (fs && path && out && g_target_sdmc_fs && fs == g_target_sdmc_fs) {
        char vpath[OVL_PATH_MAX];
        int err;
        if (path[0] == '/') {
            err = ovl_normalize(path, vpath);
        } else {
            char inbuf[OVL_PATH_MAX];
            size_t plen = strlen(path);
            if (plen + 7 < sizeof(inbuf)) {
                memcpy(inbuf, "sdmc:/", 6);
                memcpy(inbuf + 6, path, plen + 1);
                err = ovl_normalize(inbuf, vpath);
            } else {
                err = -ENAMETOOLONG;
            }
        }

        ovl_kind_t k = OVL_NONE;
        if (err == 0) {
            romfs_entry_t rf;
            memset(&rf, 0, sizeof(rf));
            k = ovl_resolve(vpath, &rf);
        }
        if (k == OVL_DIR || k == OVL_FILE) {
            if (out)
                *out = (k == OVL_DIR) ? FsDirEntryType_Dir : FsDirEntryType_File;
            if (g_dbg_fsentry_lines < 80) {
                g_dbg_fsentry_lines++;
                overlay_logf("fsentry '%s' -> %s", path,
                             k == OVL_DIR ? "dir" : "file");
            }
            return 0;
        }
        if (g_dbg_fsentry_lines < 80) {
            g_dbg_fsentry_lines++;
            overlay_logf("fsentry '%s' -> not found", path);
        }
        return (Result)0x202; /* FsError_PathNotFound */
    }

    if (!fs || !path || !out)
        return (Result)0x202;
    u64 tp = ovl_tls_enter();
    Result rc = fsFsGetEntryType(fs, path, out);
    ovl_tls_leave(tp);
    return rc;
}

/* Ensure all parent directories of vpath exist on the SD card.  Directories
 * that exist only virtually in RomFS are materialised on SD; a parent that
 * does not exist even virtually is an error (ENOENT). */
static int ovl_ensure_parent_dirs(const char *vpath) {
    const char *last = strrchr(vpath, '/');
    if (!last)
        return -EINVAL;
    if (last == vpath)
        return g_sd_ok ? 0 : -EIO;
    if (!g_sd_ok)
        return -EIO;

    size_t plen = (size_t)(last - vpath);
    if (plen >= OVL_PATH_MAX)
        return -ENAMETOOLONG;
    char parent[OVL_PATH_MAX];
    memcpy(parent, vpath, plen);
    parent[plen] = '\0';

    char cur[OVL_PATH_MAX];
    size_t cur_len = 0;
    cur[cur_len++] = '/';
    cur[cur_len] = '\0';
    const char *s = parent + 1;
    while (*s) {
        const char *e = s;
        while (*e && *e != '/')
            e++;
        size_t clen = (size_t)(e - s);
        if (cur_len > 1) {
            if (cur_len + 1 >= OVL_PATH_MAX)
                return -ENAMETOOLONG;
            cur[cur_len++] = '/';
        }
        if (cur_len + clen >= OVL_PATH_MAX)
            return -ENAMETOOLONG;
        memcpy(cur + cur_len, s, clen);
        cur_len += clen;
        cur[cur_len] = '\0';

        ovl_kind_t sk = sd_entry_type(cur);
        if (sk == OVL_FILE)
            return -ENOTDIR;
        if (sk != OVL_DIR) {
            romfs_entry_t rf;
            ovl_kind_t rk = g_romfs.has_payload ? romfs_resolve(cur, &rf) : OVL_NONE;
            if (rk == OVL_NONE)
                return -ENOENT;
            if (rk == OVL_FILE)
                return -ENOTDIR;
            Result rc = sd_create_dir(cur);
            if (R_FAILED(rc) && sd_entry_type(cur) != OVL_DIR)
                return -ovl_errno(rc);
        }
        s = e;
        while (*s == '/')
            s++;
    }
    return 0;
}

/* ------------------------------------------------------------------------- */
/* File I/O helpers                                                          */
/* ------------------------------------------------------------------------- */

/* Read exactly size bytes from an SD FsFile, handling 0xD401 with a bounce
 * buffer. */
static Result file_read_full_safe(FsFile *f, s64 off, u8 *buf, size_t size) {
    u8 tmp[0x1000];
    u64 pos = (u64)off;
    size_t rem = size;
    while (rem > 0) {
        size_t chunk = rem > sizeof(tmp) ? sizeof(tmp) : rem;
        u64 got = 0;
        Result rc = sd_file_read(f, (s64)pos, tmp, chunk, &got);
        if (R_FAILED(rc))
            return rc;
        if (got > chunk)
            got = chunk;
        memcpy(buf, tmp, (size_t)got);
        buf += got;
        pos += got;
        rem -= (size_t)got;
        if (got == 0)
            return MAKERESULT(Module_Libnx, LibnxError_IoError);
    }
    return 0;
}

static Result file_read_full(FsFile *f, s64 off, void *buf, size_t size) {
    u8 *p = (u8 *)buf;
    size_t rem = size;
    s64 pos = off;
    while (rem > 0) {
        size_t chunk = rem > 0x100000 ? 0x100000 : rem;
        u64 got = 0;
        Result rc = sd_file_read(f, pos, p, chunk, &got);
        if (R_VALUE(rc) == 0xD401) {
            rc = file_read_full_safe(f, pos, p, chunk);
            if (R_FAILED(rc))
                return rc;
            got = chunk;
        } else if (R_FAILED(rc)) {
            return rc;
        }
        if (got == 0)
            return MAKERESULT(Module_Libnx, LibnxError_IoError);
        if (got > chunk)
            got = chunk;
        p += got;
        pos += (s64)got;
        rem -= (size_t)got;
    }
    return 0;
}

typedef struct {
    FsFile fd;
    u32 flags;
    u32 source; /* 0 = SD, 1 = RomFS */
    s64 offset;
    u64 rom_data_off;
    u64 rom_size;
    char dpath[128];
} ovl_file_t;

typedef struct {
    FsDir sd_dir;
    u32 rom_dir_off;
    u32 rom_cur_dir;
    u32 rom_cur_file;
    u8 sd_open;
    u8 sd_eof;
    u8 phase; /* 0 = SD entries, 1 = RomFS dirs, 2 = RomFS files, 3 = done */
    u8 pad;
    char path[OVL_PATH_MAX];
} ovl_dir_t;

static int ovl_materialize_romfs_file(const char *vpath, const romfs_entry_t *rf, bool empty) {
    int err = ovl_ensure_parent_dirs(vpath);
    if (err != 0)
        return err;

    Result rc = sd_create_file(vpath);
    if (R_FAILED(rc) && R_VALUE(rc) != 0x402)
        return -ovl_errno(rc);

    if (empty)
        return 0;

    FsFile out;
    rc = sd_open_file(vpath, FsOpenMode_Write | FsOpenMode_Append, &out);
    if (R_FAILED(rc)) {
        (void)sd_delete_file(vpath);
        return -ovl_errno(rc);
    }

    u8 buf[0x1000];
    u64 pos = 0;
    while (pos < rf->data_size) {
        size_t chunk = (rf->data_size - pos) > sizeof(buf)
                           ? sizeof(buf)
                           : (size_t)(rf->data_size - pos);
        Result rr = romfs_read_storage(rf->data_off + pos, buf, chunk);
        if (R_FAILED(rr)) {
            sd_file_close(&out);
            (void)sd_delete_file(vpath);
            return -EIO;
        }
        Result wr = sd_file_write(&out, (s64)pos, buf, chunk);
        if (R_FAILED(wr)) {
            sd_file_close(&out);
            (void)sd_delete_file(vpath);
            return -ovl_errno(wr);
        }
        pos += chunk;
    }
    sd_file_close(&out);
    return 0;
}

/* ------------------------------------------------------------------------- */
/* Target NRO patching / hook                                                */
/* ------------------------------------------------------------------------- */

static void overlay_install_target_fs(u64 map_addr, const NroHeader *hdr);

#define OVL_MAX_NRO_PATCHES 8
static u64 g_nro_patch_off[OVL_MAX_NRO_PATCHES];
static size_t g_nro_patch_count = 0;

/* Locate libnx's fsFsGetEntryType in the target NRO.  The function is
 * statically linked from devkitPro's libnx.a; its opening instructions are
 * stable for the ports built with this toolchain.  (The ADRP at word 6 is
 * relocated for the target's BSS and therefore skipped.) */
static u64 ovl_find_fs_get_entry_type(const u8 *d, size_t size) {
    static const u32 sig[] = {
        0xa9bc7bfdu, /* stp x29, x30, [sp, #-0x40]! */
        0x910003fdu, /* mov x29, sp */
        0xaa0003e3u, /* mov x3, x0 */
        0xaa0103e4u, /* mov x4, x1 */
        0xa90153f3u, /* stp x19, x20, [sp, #0x10] */
        0xb9400007u, /* ldr w7, [x0] */
    };
    static const u32 sig2[] = {
        0xf90013f5u, /* str x21, [sp, #0x20] */
        0xaa0203f5u, /* mov x21, x2 */
    };
    if (size < 0x80)
        return 0;
    for (u64 off = 0; off + 0x40 <= size; off += 4) {
        if (*(const u32 *)(d + off) != sig[0])
            continue;
        if (memcmp(d + off, sig, sizeof(sig)) != 0)
            continue;
        if (memcmp(d + off + 28, sig2, sizeof(sig2)) != 0)
            continue;
        return off;
    }
    return 0;
}

static void ovl_patch_fs_entry_type_calls(u8 *d, size_t size) {
    u64 fn_off = ovl_find_fs_get_entry_type(d, size);
    if (!fn_off) {
        overlay_logf("patch_nro: fsFsGetEntryType NOT FOUND");
        return;
    }
    const NroHeader *hdr = (const NroHeader *)(d + sizeof(NroStart));
    u64 tstart = (u64)hdr->segments[0].file_off;
    u64 tend = tstart + (u64)hdr->segments[0].size;
    if (tend > (u64)size)
        tend = (u64)size;
    int count = 0;
    for (u64 off = (tstart + 3ull) & ~3ull; off + 4ull <= tend; off += 4ull) {
        u32 ins = *(u32 *)(d + off);
        u32 op = ins >> 26;
        if (op != 0x25u && op != 0x05u) /* BL / B */
            continue;
        s64 imm = (s64)(ins & 0x03FFFFFFu);
        if (imm & 0x02000000ll)
            imm -= 0x04000000ll;
        u64 target = (u64)((s64)off + (imm << 2));
        if (target != fn_off)
            continue;
        s64 delta = (s64)0x70 - (s64)off;
        s64 new_imm = delta >> 2;
        if (new_imm < -(1ll << 25) || new_imm >= (1ll << 25))
            continue;
        *(u32 *)(d + off) = (op << 26) | ((u32)new_imm & 0x03FFFFFFu);
        armDCacheClean(d + off, 4);
        if (g_nro_patch_count < OVL_MAX_NRO_PATCHES)
            g_nro_patch_off[g_nro_patch_count++] = off;
        count++;
    }
    overlay_logf("patch_nro: fsFsGetEntryType=0x%llx calls=%d",
                 (unsigned long long)fn_off, count);
}

bool overlay_patch_nro(void *nrobuf, size_t nro_size, u64 *out_orig_offset,
                       u64 *out_init_array_offset) {
    if (out_init_array_offset)
        *out_init_array_offset = 0;
    g_nro_patch_count = 0;
    if (!g_romfs.has_payload || !nrobuf || nro_size < 0x100)
        return false;

    u32 *w = (u32 *)nrobuf;
    size_t limit = nro_size / 4;
    if (limit > 0x200 / 4)
        limit = 0x200 / 4;

    for (size_t i = 0x80 / 4; i + 3 < limit; i++) {
        if (w[i] != 0xaa1903e0u || w[i + 1] != 0xaa1a03e1u || w[i + 2] != 0xaa1b03e2u)
            continue;
        u32 bl = w[i + 3];
        if ((bl & 0xFC000000u) != 0x94000000u)
            continue;

        s64 imm26 = (s64)(bl & 0x03FFFFFFu);
        if (imm26 & 0x02000000ll)
            imm26 -= 0x04000000ll;
        s64 orig_off = (s64)((i + 3) * 4) + imm26 * 4;
        if (orig_off <= 0 || (u64)orig_off + 4ull > (u64)nro_size)
            continue;

        /* libnx's __libnx_init performs env/services setup and then tail-calls
         * __libc_init_array (static constructors) with:
         *
         *     ldp x29, x30, [sp], #16   ; epilogue
         *     b   __libc_init_array
         *
         * Turn that tail branch into RET so our hook regains control after
         * __appInit() and before any constructor runs.  The hook installs the
         * overlay FS and then invokes the recorded __libc_init_array itself. */
        u64 init_array_off = 0;
        if ((u64)orig_off + 0x40ull <= (u64)nro_size) {
            size_t base_idx = (size_t)orig_off / 4;
            for (size_t j = 0; j + 1 < 0x40 / 4; j++) {
                if (w[base_idx + j] != 0xA8C17BFDu) /* ldp x29, x30, [sp], #16 */
                    continue;
                u32 br = w[base_idx + j + 1];
                if ((br & 0xFC000000u) != 0x14000000u)
                    continue;
                s64 bimm = (s64)(br & 0x03FFFFFFu);
                if (bimm & 0x02000000ll)
                    bimm -= 0x04000000ll;
                s64 btarget = orig_off + (s64)(j + 1) * 4 + bimm * 4;
                if (btarget <= 0 || (u64)btarget + 4ull > (u64)nro_size)
                    continue;
                w[base_idx + j + 1] = 0xD65F03C0u; /* ret */
                init_array_off = (u64)btarget;
                break;
            }
        }
        if (init_array_off) {
            size_t cl = (size_t)orig_off & ~63ull;
            armDCacheClean((u8 *)nrobuf + cl, (size_t)orig_off + 0x40 - cl);
        }

        /* Stubs in the NroHeader reserved area (file offset 0x60..0x80):
         *   0x60: ldr x16, [pc, #8]   -> loads the quad at 0x68
         *   0x64: br  x16             -> overlay_init_hook
         *   0x68: .quad overlay_init_hook
         *   0x70: ldr x16, [pc, #8]   -> loads the quad at 0x78
         *   0x74: br  x16             -> overlay_fs_entry_type_hook
         *   0x78: .quad overlay_fs_entry_type_hook
         *
         * Calls to libnx fsFsGetEntryType in the target are redirected to
         * the second stub before the NRO is mapped as code memory. */
        u32 *stub = (u32 *)((u8 *)nrobuf + 0x60);
        stub[0] = 0x58000050u;
        stub[1] = 0xD61F0200u;
        *(u64 *)((u8 *)nrobuf + 0x68) = (u64)(uintptr_t)&overlay_init_hook;
        stub[4] = 0x58000050u;
        stub[5] = 0xD61F0200u;
        *(u64 *)((u8 *)nrobuf + 0x78) = (u64)(uintptr_t)&overlay_fs_entry_type_hook;

        /* Redirect the BL to __libnx_init to the stub at +0x60. */
        s64 delta = (s64)0x60 - (s64)((i + 3) * 4);
        s64 new_imm26 = delta >> 2;
        w[i + 3] = 0x94000000u | ((u32)new_imm26 & 0x03FFFFFFu);

        armDCacheClean(nrobuf, 0x100);
        ovl_patch_fs_entry_type_calls((u8 *)nrobuf, nro_size);
        if (out_orig_offset)
            *out_orig_offset = (u64)orig_off;
        if (out_init_array_offset)
            *out_init_array_offset = init_array_off;
        return true;
    }
    return false;
}

typedef void (*orig_init_fn)(void *, Handle, void *);
typedef void (*init_array_fn)(void);
static orig_init_fn g_orig_init = NULL;
static u64 g_target_map_addr = 0;
static NroHeader g_target_hdr;
static u64 g_target_init_array_off = 0;
static bool g_target_armed = false;

void overlay_arm_target(u64 map_addr, const NroHeader *hdr, u64 orig_init_addr,
                        u64 init_array_off) {
    g_target_map_addr = map_addr;
    if (hdr)
        g_target_hdr = *hdr;
    g_orig_init = (orig_init_fn)(uintptr_t)orig_init_addr;
    g_target_init_array_off = init_array_off;
    g_target_armed = (g_orig_init != NULL);
    /* Flush instruction cache for the redirected fsFsGetEntryType calls. */
    for (size_t i = 0; i < g_nro_patch_count; i++)
        armICacheInvalidate((void *)(uintptr_t)(map_addr + g_nro_patch_off[i]), 4);
}

void overlay_init_hook(void *ctx, Handle main_thread, void *saved_lr) {
    orig_init_fn orig = g_orig_init;
    g_target_sdmc_fs = NULL;
    overlay_logf("hook: enter orig=%p main_thread=0x%lx", (void *)orig, (unsigned long)main_thread);
    if (orig)
        orig(ctx, main_thread, saved_lr);
    overlay_logf("hook: orig __libnx_init returned");
    if (g_target_armed) {
        g_target_armed = false;
        overlay_install_target_fs(g_target_map_addr, &g_target_hdr);
        overlay_logf("hook: target fs installed");
    }
    if (g_target_init_array_off) {
        init_array_fn init_array = (init_array_fn)(uintptr_t)(g_target_map_addr + g_target_init_array_off);
        g_target_init_array_off = 0;
        overlay_logf("hook: calling __libc_init_array at %p", (void *)init_array);
        init_array();
        overlay_logf("hook: __libc_init_array returned");
    }
    overlay_logf("hook: returning to target");
}

/* ------------------------------------------------------------------------- */
/* devoptab callbacks                                                        */
/* ------------------------------------------------------------------------- */

static int ovl_open_r(struct _reent *r, void *fileStruct, const char *path, int flags, int mode);
static int ovl_close_r(struct _reent *r, void *fd);
static ssize_t ovl_write_r(struct _reent *r, void *fd, const char *ptr, size_t len);
static ssize_t ovl_read_r(struct _reent *r, void *fd, char *ptr, size_t len);
static off_t ovl_seek_r(struct _reent *r, void *fd, off_t pos, int dir);
static int ovl_fstat_r(struct _reent *r, void *fd, struct stat *st);
static int ovl_stat_r(struct _reent *r, const char *file, struct stat *st);
static int ovl_link_r(struct _reent *r, const char *existing, const char *newLink);
static int ovl_unlink_r(struct _reent *r, const char *name);
static int ovl_chdir_r(struct _reent *r, const char *name);
static int ovl_rename_r(struct _reent *r, const char *oldName, const char *newName);
static int ovl_mkdir_r(struct _reent *r, const char *path, int mode);
static DIR_ITER *ovl_diropen_r(struct _reent *r, DIR_ITER *dirState, const char *path);
static int ovl_dirreset_r(struct _reent *r, DIR_ITER *dirState);
static int ovl_dirnext_r(struct _reent *r, DIR_ITER *dirState, char *filename, struct stat *filestat);
static int ovl_dirclose_r(struct _reent *r, DIR_ITER *dirState);
static int ovl_statvfs_r(struct _reent *r, const char *path, struct statvfs *buf);
static int ovl_ftruncate_r(struct _reent *r, void *fd, off_t len);
static int ovl_fsync_r(struct _reent *r, void *fd);
static int ovl_chmod_r(struct _reent *r, const char *path, mode_t mode);
static int ovl_fchmod_r(struct _reent *r, void *fd, mode_t mode);
static int ovl_rmdir_r(struct _reent *r, const char *name);

static void fill_stat_file(struct stat *st, s64 size) {
    memset(st, 0, sizeof(*st));
    st->st_size = (off_t)size;
    st->st_nlink = 1;
    st->st_mode = S_IFREG | 0666;
}

static void fill_stat_dir(struct stat *st) {
    memset(st, 0, sizeof(*st));
    st->st_nlink = 1;
    st->st_mode = S_IFDIR | 0777;
}

static int ovl_open_sd_locked(struct _reent *r, ovl_file_t *f, const char *vpath, int flags) {
    int acc = flags & O_ACCMODE;
    u32 fsflags;
    if (acc == O_RDONLY)
        fsflags = FsOpenMode_Read;
    else if (acc == O_WRONLY)
        fsflags = FsOpenMode_Write | FsOpenMode_Append;
    else
        fsflags = FsOpenMode_Read | FsOpenMode_Write | FsOpenMode_Append;

    FsFile fd;
    Result rc = sd_open_file(vpath, fsflags, &fd);
    if (R_FAILED(rc)) {
        r->_errno = ovl_errno(rc);
        return -1;
    }
    if (acc != O_RDONLY && (flags & O_TRUNC)) {
        rc = sd_file_set_size(&fd, 0);
        if (R_FAILED(rc)) {
            sd_file_close(&fd);
            r->_errno = ovl_errno(rc);
            return -1;
        }
    }
    memset(f, 0, sizeof(*f));
    f->fd = fd;
    f->source = 0;
    f->flags = (u32)(flags & (O_ACCMODE | O_APPEND | O_SYNC));
    f->offset = 0;
    return 0;
}

static int ovl_open_impl(struct _reent *r, void *fileStruct, const char *path, int flags, int mode) {
    (void)mode;
    char vpath[OVL_PATH_MAX];
    int err = ovl_normalize(path, vpath);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }
    if (g_dbg_open_entries < 80) {
        g_dbg_open_entries++;
        g_dbg_open_this_logged = 1;
        overlay_logf("open: '%s' flags=0x%x", vpath, flags);
    }

    int acc = flags & O_ACCMODE;
    if (acc == O_RDONLY) {
        if (flags & O_APPEND) {
            r->_errno = EINVAL;
            return -1;
        }
    } else if (acc != O_WRONLY && acc != O_RDWR) {
        r->_errno = EINVAL;
        return -1;
    }

    if (vpath[0] == '/' && vpath[1] == '\0') {
        r->_errno = EISDIR;
        return -1;
    }

    ovl_file_t *f = (ovl_file_t *)fileStruct;
    memset(f, 0, sizeof(*f));

    romfs_entry_t rf;
    memset(&rf, 0, sizeof(rf));
    ovl_kind_t sk = sd_entry_type(vpath);
    ovl_kind_t rk = g_romfs.has_payload ? romfs_resolve(vpath, &rf) : OVL_NONE;

    if (sk == OVL_DIR || (sk == OVL_NONE && rk == OVL_DIR)) {
        r->_errno = EISDIR;
        return -1;
    }
    bool exists = (sk != OVL_NONE) || (rk != OVL_NONE);
    if ((flags & O_CREAT) && (flags & O_EXCL) && exists) {
        r->_errno = EEXIST;
        return -1;
    }
    if (!exists && !(flags & O_CREAT)) {
        r->_errno = ENOENT;
        return -1;
    }

    if (!exists) {
        if (!g_sd_ok) {
            r->_errno = EIO;
            return -1;
        }
        err = ovl_ensure_parent_dirs(vpath);
        if (err != 0) {
            r->_errno = -err;
            return -1;
        }
        Result rc = sd_create_file(vpath);
        if (R_FAILED(rc)) {
            if ((flags & O_EXCL) || R_VALUE(rc) != 0x402) {
                r->_errno = ovl_errno(rc);
                return -1;
            }
        }
        return ovl_open_sd_locked(r, f, vpath, flags);
    }

    if (acc == O_RDONLY) {
        /* Patch NSPs can request RomFS-first priority so updated payload files
         * override stale copies that may already exist on SD. Default remains
         * SD-first for normal embed/forwarder builds. */
        if (g_romfs_first && rk == OVL_FILE) {
            f->source = 1;
            f->flags = (u32)(flags & (O_ACCMODE | O_APPEND | O_SYNC));
            f->offset = 0;
            f->rom_data_off = rf.data_off;
            f->rom_size = rf.data_size;
            return 0;
        }
        if (sk == OVL_FILE)
            return ovl_open_sd_locked(r, f, vpath, flags);
        /* present only in RomFS */
        if (rk == OVL_FILE) {
            f->source = 1;
            f->flags = (u32)(flags & (O_ACCMODE | O_APPEND | O_SYNC));
            f->offset = 0;
            f->rom_data_off = rf.data_off;
            f->rom_size = rf.data_size;
            return 0;
        }
        r->_errno = ENOENT;
        return -1;
    }

    /* Writable open of an existing file. */
    if (!g_sd_ok) {
        r->_errno = EIO;
        return -1;
    }
    if (sk != OVL_FILE) {
        /* exists only in RomFS: copy up to SD first */
        err = ovl_materialize_romfs_file(vpath, &rf, (flags & O_TRUNC) != 0);
        if (err != 0) {
            r->_errno = -err;
            return -1;
        }
    }
    return ovl_open_sd_locked(r, f, vpath, flags);
}

static int ovl_open_r(struct _reent *r, void *fileStruct, const char *path, int flags, int mode) {
    g_dbg_open_this_logged = 0;
    int ret = ovl_open_impl(r, fileStruct, path, flags, mode);
    if (ret == 0 && fileStruct) {
        ovl_file_t *f = (ovl_file_t *)fileStruct;
        size_t i = 0;
        const char *p = path ? path : "";
        if (p[0] == 's' && p[1] == 'd' && p[2] == 'm' && p[3] == 'c' && p[4] == ':')
            p += 5;
        while (p[i] && i + 1 < sizeof(f->dpath)) {
            f->dpath[i] = p[i];
            i++;
        }
        f->dpath[i] = '\0';
    }
    if (g_dbg_open_this_logged) {
        int src = -1;
        if (ret == 0 && fileStruct)
            src = (int)((ovl_file_t *)fileStruct)->source;
        overlay_logf("open ret '%s' -> %d errno=%d src=%d",
                     path ? path : "?", ret, ret < 0 ? r->_errno : 0, src);
    }
    return ret;
}

static int ovl_close_impl(struct _reent *r, void *fd) {
    (void)r;
    ovl_file_t *f = (ovl_file_t *)fd;
    if (f->source == 0 && g_sd_ok)
        sd_file_close(&f->fd);
    return 0;
}

static int ovl_close_r(struct _reent *r, void *fd) {
    int ret = ovl_close_impl(r, fd);
    if (g_dbg_io_lines < 120) {
        g_dbg_io_lines++;
        overlay_logf("close '%s' -> %d", ((ovl_file_t *)fd)->dpath, ret);
    }
    return ret;
}

static ssize_t ovl_read_impl(struct _reent *r, void *fd, char *ptr, size_t len) {
    ovl_file_t *f = (ovl_file_t *)fd;
    if ((f->flags & O_ACCMODE) == O_WRONLY) {
        r->_errno = EBADF;
        return -1;
    }
    if (len == 0)
        return 0;

    if (f->source == 1) {
        if (f->offset < 0) {
            r->_errno = EINVAL;
            return -1;
        }
        u64 pos = (u64)f->offset;
        if (pos >= f->rom_size)
            return 0;
        u64 avail = f->rom_size - pos;
        size_t n = (u64)len > avail ? (size_t)avail : len;
        if (R_FAILED(romfs_read_storage(f->rom_data_off + pos, ptr, n))) {
            r->_errno = EIO;
            return -1;
        }
        f->offset += (s64)n;
        return (ssize_t)n;
    }

    if (!g_sd_ok) {
        r->_errno = EIO;
        return -1;
    }

    size_t total = 0;
    while (total < len) {
        size_t chunk = (len - total) > 0x100000 ? 0x100000 : (len - total);
        u64 got = 0;
        Result rc = sd_file_read(&f->fd, f->offset + (s64)total, ptr + total, chunk, &got);
        if (R_VALUE(rc) == 0xD401) {
            u8 tmp[0x1000];
            size_t done = 0;
            while (done < chunk) {
                size_t sub = (chunk - done) > sizeof(tmp) ? sizeof(tmp) : (chunk - done);
                u64 b = 0;
                Result r2 = sd_file_read(&f->fd, f->offset + (s64)total + (s64)done,
                                         tmp, sub, &b);
                if (R_FAILED(r2)) {
                    if (total > 0 || done > 0) {
                        f->offset += (s64)(total + done);
                        return (ssize_t)(total + done);
                    }
                    r->_errno = ovl_errno(r2);
                    return -1;
                }
                if (b > sub)
                    b = sub;
                memcpy(ptr + total + done, tmp, (size_t)b);
                done += (size_t)b;
                if (b < sub)
                    break;
            }
            total += done;
            if (done < chunk)
                break;
            continue;
        }
        if (R_FAILED(rc)) {
            if (total > 0) {
                f->offset += (s64)total;
                return (ssize_t)total;
            }
            r->_errno = ovl_errno(rc);
            return -1;
        }
        if (got > (u64)chunk)
            got = (u64)chunk;
        total += (size_t)got;
        if (got == 0)
            break;
    }
    f->offset += (s64)total;
    return (ssize_t)total;
}

static ssize_t ovl_read_r(struct _reent *r, void *fd, char *ptr, size_t len) {
    ovl_file_t *f = (ovl_file_t *)fd;
    s64 before = f->offset;
    ssize_t ret = ovl_read_impl(r, fd, ptr, len);
    if (g_dbg_io_lines < 120) {
        g_dbg_io_lines++;
        overlay_logf("read '%s' off=%lld len=%llu -> %lld errno=%d",
                     f->dpath, (long long)before, (unsigned long long)len,
                     (long long)ret, ret < 0 ? r->_errno : 0);
    }
    return ret;
}

static ssize_t ovl_write_impl(struct _reent *r, void *fd, const char *ptr, size_t len) {
    ovl_file_t *f = (ovl_file_t *)fd;
    if (f->source != 0 || (f->flags & O_ACCMODE) == O_RDONLY) {
        r->_errno = EBADF;
        return -1;
    }
    if (!g_sd_ok) {
        r->_errno = EIO;
        return -1;
    }

    if (f->flags & O_APPEND) {
        s64 sz = 0;
        Result rc = sd_file_get_size(&f->fd, &sz);
        if (R_FAILED(rc)) {
            r->_errno = ovl_errno(rc);
            return -1;
        }
        f->offset = sz;
    }

    size_t total = 0;
    while (total < len) {
        size_t chunk = (len - total) > 0x100000 ? 0x100000 : (len - total);
        Result rc = sd_file_write(&f->fd, f->offset + (s64)total, ptr + total, chunk);
        if (R_VALUE(rc) == 0xD401) {
            u8 tmp[0x1000];
            size_t done = 0;
            while (done < chunk) {
                size_t sub = (chunk - done) > sizeof(tmp) ? sizeof(tmp) : (chunk - done);
                memcpy(tmp, ptr + total + done, sub);
                Result r2 = sd_file_write(&f->fd, f->offset + (s64)total + (s64)done,
                                          tmp, sub);
                if (R_FAILED(r2)) {
                    if (total > 0 || done > 0) {
                        total += done;
                        f->offset += (s64)total;
                        if (f->flags & O_SYNC)
                            (void)sd_file_flush(&f->fd);
                        return (ssize_t)total;
                    }
                    r->_errno = ovl_errno(r2);
                    return -1;
                }
                done += sub;
            }
            total += done;
            continue;
        }
        if (R_FAILED(rc)) {
            if (total > 0) {
                f->offset += (s64)total;
                if (f->flags & O_SYNC)
                    (void)sd_file_flush(&f->fd);
                return (ssize_t)total;
            }
            r->_errno = ovl_errno(rc);
            return -1;
        }
        total += chunk;
    }
    f->offset += (s64)total;
    if ((f->flags & O_SYNC) && total > 0)
        (void)sd_file_flush(&f->fd);
    return (ssize_t)total;
}

static ssize_t ovl_write_r(struct _reent *r, void *fd, const char *ptr, size_t len) {
    ovl_file_t *f = (ovl_file_t *)fd;
    s64 before = f->offset;
    ssize_t ret = ovl_write_impl(r, fd, ptr, len);
    if (g_dbg_io_lines < 120) {
        g_dbg_io_lines++;
        overlay_logf("write '%s' off=%lld len=%llu -> %lld errno=%d",
                     f->dpath, (long long)before, (unsigned long long)len,
                     (long long)ret, ret < 0 ? r->_errno : 0);
    }
    return ret;
}

static off_t ovl_seek_r(struct _reent *r, void *fd, off_t pos, int dir) {
    ovl_file_t *f = (ovl_file_t *)fd;
    s64 offset;
    switch (dir) {
        case SEEK_SET:
            offset = 0;
            break;
        case SEEK_CUR:
            offset = f->offset;
            break;
        case SEEK_END:
            if (f->source == 1) {
                offset = (s64)f->rom_size;
            } else {
                if (!g_sd_ok) {
                    r->_errno = EIO;
                    return -1;
                }
                Result rc = sd_file_get_size(&f->fd, &offset);
                if (R_FAILED(rc)) {
                    r->_errno = ovl_errno(rc);
                    return -1;
                }
            }
            break;
        default:
            r->_errno = EINVAL;
            return -1;
    }
    if (pos < 0 && offset < -pos) {
        r->_errno = EINVAL;
        return -1;
    }
    f->offset = offset + pos;
    return (off_t)f->offset;
}

static int ovl_fstat_r(struct _reent *r, void *fd, struct stat *st) {
    ovl_file_t *f = (ovl_file_t *)fd;
    s64 size;
    if (f->source == 1) {
        size = (s64)f->rom_size;
    } else {
        if (!g_sd_ok) {
            r->_errno = EIO;
            return -1;
        }
        Result rc = sd_file_get_size(&f->fd, &size);
        if (R_FAILED(rc)) {
            r->_errno = ovl_errno(rc);
            return -1;
        }
    }
    fill_stat_file(st, size);
    return 0;
}

static int ovl_stat_impl(struct _reent *r, const char *file, struct stat *st) {
    char vpath[OVL_PATH_MAX];
    int err = ovl_normalize(file, vpath);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }
    if (vpath[0] == '/' && vpath[1] == '\0') {
        fill_stat_dir(st);
        return 0;
    }

    FsDirEntryType t;
    Result rc = sd_get_type(vpath, &t);
    if (R_SUCCEEDED(rc)) {
        if (t == FsDirEntryType_Dir) {
            fill_stat_dir(st);
            return 0;
        }
        if (t == FsDirEntryType_File) {
            FsFile fd;
            rc = sd_open_file(vpath, FsOpenMode_Read, &fd);
            if (R_SUCCEEDED(rc)) {
                s64 sz = 0;
                Result r2 = sd_file_get_size(&fd, &sz);
                sd_file_close(&fd);
                if (R_FAILED(r2)) {
                    r->_errno = ovl_errno(r2);
                    return -1;
                }
                fill_stat_file(st, sz);
                return 0;
            }
            r->_errno = ovl_errno(rc);
            return -1;
        }
    }

    if (g_romfs.has_payload) {
        romfs_entry_t rf;
        ovl_kind_t rk = romfs_resolve(vpath, &rf);
        if (rk == OVL_DIR) {
            fill_stat_dir(st);
            return 0;
        }
        if (rk == OVL_FILE) {
            fill_stat_file(st, (s64)rf.data_size);
            return 0;
        }
    }
    if (R_FAILED(rc) && g_sd_ok && R_VALUE(rc) != 0x202) {
        r->_errno = ovl_errno(rc);
        return -1;
    }
    r->_errno = ENOENT;
    return -1;
}

static int ovl_stat_r(struct _reent *r, const char *file, struct stat *st) {
    int ret = ovl_stat_impl(r, file, st);
    if (g_dbg_stat_lines < 80) {
        g_dbg_stat_lines++;
        overlay_logf("stat '%s' -> %d errno=%d mode=0%o size=%lld",
                     file ? file : "?", ret, ret < 0 ? r->_errno : 0,
                     ret == 0 ? (unsigned)(st->st_mode & S_IFMT) : 0u,
                     ret == 0 ? (long long)st->st_size : 0ll);
    }
    return ret;
}

static int ovl_link_r(struct _reent *r, const char *existing, const char *newLink) {
    (void)existing;
    (void)newLink;
    r->_errno = ENOSYS;
    return -1;
}

static int ovl_unlink_r(struct _reent *r, const char *name) {
    char vpath[OVL_PATH_MAX];
    int err = ovl_normalize(name, vpath);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }
    if (vpath[0] == '/' && vpath[1] == '\0') {
        r->_errno = EISDIR;
        return -1;
    }
    FsDirEntryType t;
    Result rc = sd_get_type(vpath, &t);
    if (R_SUCCEEDED(rc)) {
        if (t == FsDirEntryType_Dir) {
            r->_errno = EPERM;
            return -1;
        }
        rc = sd_delete_file(vpath);
        if (R_SUCCEEDED(rc))
            return 0;
        r->_errno = ovl_errno(rc);
        return -1;
    }
    if (g_sd_ok && R_VALUE(rc) != 0x202) {
        r->_errno = ovl_errno(rc);
        return -1;
    }
    if (g_romfs.has_payload) {
        romfs_entry_t rf;
        ovl_kind_t rk = romfs_resolve(vpath, &rf);
        if (rk == OVL_DIR) {
            r->_errno = EPERM;
            return -1;
        }
        if (rk == OVL_FILE) {
            r->_errno = EROFS;
            return -1;
        }
    }
    r->_errno = ENOENT;
    return -1;
}

static void ovl_chdir_sync_caller(const char *name, const char *vpath) {
    /* libsysbase's chdir() passes its writable temp_cwd buffer as `name` and
     * afterwards copies it into _current_working_directory.  If we resolved
     * the path via the overlay fallback, rewrite the buffer so newlib's cwd
     * matches our g_cwd (otherwise later relative chdir() calls would be
     * concatenated with a wrong directory). */
    char *dst = (char *)(uintptr_t)name;
    if (!dst || !vpath || vpath[0] != '/')
        return;
    size_t vl = strlen(vpath);
    if (vl + 6 > OVL_PATH_MAX)
        return;
    if (dst[0] == 's' && dst[1] == 'd' && dst[2] == 'm' && dst[3] == 'c' &&
        dst[4] == ':' && strcmp(dst + 5, vpath) == 0)
        return;
    memcpy(dst, "sdmc:", 5);
    memcpy(dst + 5, vpath, vl + 1);
}

static int ovl_chdir_impl(struct _reent *r, const char *name) {
    char vpath[OVL_PATH_MAX];
    int err = ovl_normalize(name, vpath);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }
    romfs_entry_t rf;
    ovl_kind_t k = ovl_resolve(vpath, &rf);

    if (k != OVL_DIR && vpath[0] == '/' && vpath[1] != '\0' &&
        g_cwd[0] == '/' && !(g_cwd[1] == '\0')) {
        /* newlib may have resolved a relative chdir() against its own "/"
         * cwd because __libnx_init_cwd() ran before the overlay was installed.
         * Try the path relative to the overlay cwd as a fallback. */
        char alt[OVL_PATH_MAX];
        size_t cl = strlen(g_cwd);
        size_t vl = strlen(vpath);
        if (cl + vl < sizeof(alt)) {
            memcpy(alt, g_cwd, cl);
            memcpy(alt + cl, vpath, vl + 1);
            romfs_entry_t arf;
            ovl_kind_t ak = ovl_resolve(alt, &arf);
            if (ak == OVL_DIR) {
                k = ak;
                memcpy(vpath, alt, cl + vl + 1);
            }
        }
    }

    if (k == OVL_FILE) {
        r->_errno = ENOTDIR;
        return -1;
    }
    if (k != OVL_DIR) {
        r->_errno = ENOENT;
        return -1;
    }
    size_t len = strlen(vpath);
    if (len >= sizeof(g_cwd)) {
        r->_errno = ENAMETOOLONG;
        return -1;
    }
    memcpy(g_cwd, vpath, len + 1);
    ovl_chdir_sync_caller(name, vpath);
    return 0;
}

static int ovl_chdir_r(struct _reent *r, const char *name) {
    int ret = ovl_chdir_impl(r, name);
    if (g_dbg_stat_lines < 80) {
        g_dbg_stat_lines++;
        overlay_logf("chdir '%s' -> %d errno=%d", name ? name : "?", ret,
                     ret < 0 ? r->_errno : 0);
    }
    return ret;
}

static int ovl_rename_r(struct _reent *r, const char *oldName, const char *newName) {
    char oldp[OVL_PATH_MAX];
    char newp[OVL_PATH_MAX];
    int err = ovl_normalize(oldName, oldp);
    if (err == 0)
        err = ovl_normalize(newName, newp);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }
    if (newp[0] == '/' && newp[1] == '\0') {
        r->_errno = EBUSY;
        return -1;
    }

    FsDirEntryType t;
    Result rc = sd_get_type(oldp, &t);
    if (R_FAILED(rc)) {
        if (g_sd_ok && R_VALUE(rc) != 0x202) {
            r->_errno = ovl_errno(rc);
            return -1;
        }
        if (g_romfs.has_payload) {
            romfs_entry_t rf;
            if (romfs_resolve(oldp, &rf) != OVL_NONE) {
                r->_errno = EROFS;
                return -1;
            }
        }
        r->_errno = ENOENT;
        return -1;
    }

    err = ovl_ensure_parent_dirs(newp);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }

    if (g_romfs.has_payload) {
        romfs_entry_t rf;
        ovl_kind_t nk = romfs_resolve(newp, &rf);
        if (nk != OVL_NONE && sd_entry_type(newp) == OVL_NONE) {
            if (t == FsDirEntryType_File && nk == OVL_DIR) {
                r->_errno = EISDIR;
                return -1;
            }
            if (t == FsDirEntryType_Dir && nk == OVL_FILE) {
                r->_errno = ENOTDIR;
                return -1;
            }
        }
    }

    if (t == FsDirEntryType_Dir)
        rc = sd_rename_dir(oldp, newp);
    else if (t == FsDirEntryType_File)
        rc = sd_rename_file(oldp, newp);
    else {
        r->_errno = EINVAL;
        return -1;
    }
    if (R_SUCCEEDED(rc))
        return 0;
    r->_errno = ovl_errno(rc);
    return -1;
}

static int ovl_mkdir_impl(struct _reent *r, const char *path, int mode) {
    (void)mode;
    char vpath[OVL_PATH_MAX];
    int err = ovl_normalize(path, vpath);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }
    if (vpath[0] == '/' && vpath[1] == '\0') {
        r->_errno = EEXIST;
        return -1;
    }
    romfs_entry_t rf;
    if (ovl_resolve(vpath, &rf) != OVL_NONE) {
        r->_errno = EEXIST;
        return -1;
    }
    if (!g_sd_ok) {
        r->_errno = EIO;
        return -1;
    }
    err = ovl_ensure_parent_dirs(vpath);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }
    Result rc = sd_create_dir(vpath);
    if (R_SUCCEEDED(rc))
        return 0;
    r->_errno = ovl_errno(rc);
    return -1;
}

static int ovl_mkdir_r(struct _reent *r, const char *path, int mode) {
    int ret = ovl_mkdir_impl(r, path, mode);
    if (g_dbg_meta_lines < 40) {
        g_dbg_meta_lines++;
        overlay_logf("mkdir '%s' -> %d errno=%d", path ? path : "?", ret,
                     ret < 0 ? r->_errno : 0);
    }
    return ret;
}

static DIR_ITER *ovl_diropen_impl(struct _reent *r, DIR_ITER *dirState, const char *path) {
    char vpath[OVL_PATH_MAX];
    int err = ovl_normalize(path, vpath);
    if (err != 0) {
        r->_errno = -err;
        return NULL;
    }
    bool is_root = (vpath[0] == '/' && vpath[1] == '\0');
    romfs_entry_t rf;
    memset(&rf, 0, sizeof(rf));

    ovl_kind_t sk = is_root ? OVL_DIR : sd_entry_type(vpath);
    if (sk == OVL_FILE) {
        r->_errno = ENOTDIR;
        return NULL;
    }
    ovl_kind_t rk = g_romfs.has_payload ? romfs_resolve(vpath, &rf) : OVL_NONE;
    if (rk == OVL_FILE && sk == OVL_NONE) {
        r->_errno = ENOTDIR;
        return NULL;
    }
    if (!is_root && sk != OVL_DIR && rk != OVL_DIR) {
        r->_errno = ENOENT;
        return NULL;
    }

    ovl_dir_t *d = (ovl_dir_t *)dirState->dirStruct;
    memset(d, 0, sizeof(*d));
    size_t plen = strlen(vpath);
    if (plen >= sizeof(d->path)) {
        r->_errno = ENAMETOOLONG;
        return NULL;
    }
    memcpy(d->path, vpath, plen + 1);
    d->rom_dir_off = ROMFS_NONE;
    d->rom_cur_dir = ROMFS_NONE;
    d->rom_cur_file = ROMFS_NONE;
    if (rk == OVL_DIR) {
        const romfs_dir *rd = romfs_dir_ptr(rf.dir_off);
        if (rd) {
            d->rom_dir_off = rf.dir_off;
            d->rom_cur_dir = rd->childDir;
            d->rom_cur_file = rd->childFile;
        }
    }
    if (sk == OVL_DIR) {
        if (!g_sd_ok) {
            if (!is_root) {
                r->_errno = EIO;
                return NULL;
            }
            d->sd_open = 0;
            d->sd_eof = 1;
        } else {
            Result rc = sd_open_dir(vpath, &d->sd_dir);
            if (R_FAILED(rc)) {
                if (!is_root) {
                    r->_errno = ovl_errno(rc);
                    return NULL;
                }
                d->sd_open = 0;
                d->sd_eof = 1;
            } else {
                d->sd_open = 1;
                d->sd_eof = 0;
            }
        }
    } else {
        d->sd_open = 0;
        d->sd_eof = 1;
    }
    d->phase = 0;
    return dirState;
}

static DIR_ITER *ovl_diropen_r(struct _reent *r, DIR_ITER *dirState, const char *path) {
    DIR_ITER *ret = ovl_diropen_impl(r, dirState, path);
    if (g_dbg_meta_lines < 40) {
        g_dbg_meta_lines++;
        overlay_logf("diropen '%s' -> %s errno=%d", path ? path : "?",
                     ret ? "ok" : "fail", ret ? 0 : r->_errno);
    }
    return ret;
}

static int ovl_dirreset_r(struct _reent *r, DIR_ITER *dirState) {
    (void)dirState;
    r->_errno = ENOSYS;
    return -1;
}

static int ovl_dirnext_r(struct _reent *r, DIR_ITER *dirState, char *filename, struct stat *filestat) {
    ovl_dir_t *d = (ovl_dir_t *)dirState->dirStruct;

    for (;;) {
        if (d->phase == 0) {
            if (!d->sd_open || d->sd_eof) {
                d->phase = 1;
                continue;
            }
            FsDirectoryEntry ent;
            memset(&ent, 0, sizeof(ent));
            s64 total = 0;
            Result rc = sd_dir_read(&d->sd_dir, &total, &ent);
            if (R_FAILED(rc)) {
                r->_errno = ovl_errno(rc);
                return -1;
            }
            if (total <= 0) {
                d->sd_eof = 1;
                d->phase = 1;
                continue;
            }
            size_t nl = ovl_strnlen(ent.name, FS_MAX_PATH);
            if (nl == 0)
                continue;
            if ((nl == 1 && ent.name[0] == '.') ||
                (nl == 2 && ent.name[0] == '.' && ent.name[1] == '.'))
                continue;
            if (nl >= OVL_NAME_MAX) {
                r->_errno = ENAMETOOLONG;
                return -1;
            }
            if (ent.type != FsDirEntryType_Dir && ent.type != FsDirEntryType_File) {
                r->_errno = EINVAL;
                return -1;
            }
            memset(filename, 0, 256);
            memcpy(filename, ent.name, nl);
            filename[nl] = '\0';
            memset(filestat, 0, sizeof(*filestat));
            filestat->st_ino = 0;
            if (ent.type == FsDirEntryType_Dir) {
                filestat->st_mode = S_IFDIR;
            } else {
                filestat->st_mode = S_IFREG;
                filestat->st_size = (off_t)ent.file_size;
            }
            return 0;
        }

        if (d->phase == 1 || d->phase == 2) {
            bool is_dir = (d->phase == 1);
            u32 off = is_dir ? d->rom_cur_dir : d->rom_cur_file;
            if (off == ROMFS_NONE) {
                d->phase++;
                continue;
            }
            const char *name;
            u32 namelen;
            u32 sibling;
            u64 fsize = 0;
            if (is_dir) {
                const romfs_dir *rd = romfs_dir_ptr(off);
                if (!rd) {
                    d->phase = 3;
                    continue;
                }
                name = (const char *)rd->name;
                namelen = rd->nameLen;
                sibling = rd->sibling;
                d->rom_cur_dir = sibling;
            } else {
                const romfs_file *rf2 = romfs_file_ptr(off);
                if (!rf2) {
                    d->phase = 3;
                    continue;
                }
                name = (const char *)rf2->name;
                namelen = rf2->nameLen;
                sibling = rf2->sibling;
                fsize = rf2->dataSize;
                d->rom_cur_file = sibling;
            }
            if (namelen == 0 || namelen >= OVL_NAME_MAX)
                continue;
            if ((namelen == 1 && name[0] == '.') ||
                (namelen == 2 && name[0] == '.' && name[1] == '.'))
                continue;

            char child[OVL_PATH_MAX];
            size_t dl = strlen(d->path);
            if (dl + 1 + namelen >= sizeof(child))
                continue;
            if (d->path[0] == '/' && d->path[1] == '\0') {
                child[0] = '/';
                memcpy(child + 1, name, namelen);
                child[1 + namelen] = '\0';
            } else {
                memcpy(child, d->path, dl);
                child[dl] = '/';
                memcpy(child + dl + 1, name, namelen);
                child[dl + 1 + namelen] = '\0';
            }
            if (g_sd_ok) {
                FsDirEntryType st;
                if (R_SUCCEEDED(sd_get_type(child, &st)))
                    continue;
            }

            memset(filename, 0, 256);
            memcpy(filename, name, namelen);
            filename[namelen] = '\0';
            memset(filestat, 0, sizeof(*filestat));
            filestat->st_ino = 0;
            if (is_dir) {
                filestat->st_mode = S_IFDIR;
            } else {
                filestat->st_mode = S_IFREG;
                filestat->st_size = (off_t)fsize;
            }
            return 0;
        }

        r->_errno = ENOENT;
        return -1;
    }
}

static int ovl_dirclose_r(struct _reent *r, DIR_ITER *dirState) {
    (void)r;
    ovl_dir_t *d = (ovl_dir_t *)dirState->dirStruct;
    if (d->sd_open) {
        sd_dir_close(&d->sd_dir);
        d->sd_open = 0;
    }
    return 0;
}

static int ovl_statvfs_impl(struct _reent *r, const char *path, struct statvfs *buf) {
    char vpath[OVL_PATH_MAX];
    int err = ovl_normalize(path, vpath);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }
    if (!g_sd_ok) {
        r->_errno = EIO;
        return -1;
    }
    s64 freespace = 0, total_space = 0;
    Result rc = sd_get_free_space(&freespace);
    if (R_SUCCEEDED(rc))
        rc = sd_get_total_space(&total_space);
    if (R_FAILED(rc)) {
        r->_errno = ovl_errno(rc);
        return -1;
    }
    memset(buf, 0, sizeof(*buf));
    buf->f_bsize = 1;
    buf->f_frsize = 1;
    buf->f_blocks = (fsblkcnt_t)total_space;
    buf->f_bfree = (fsblkcnt_t)freespace;
    buf->f_bavail = (fsblkcnt_t)freespace;
    buf->f_files = 0;
    buf->f_ffree = 0;
    buf->f_favail = 0;
    buf->f_fsid = 0;
    buf->f_flag = ST_NOSUID;
    buf->f_namemax = 0;
    return 0;
}

static int ovl_statvfs_r(struct _reent *r, const char *path, struct statvfs *buf) {
    int ret = ovl_statvfs_impl(r, path, buf);
    if (g_dbg_stat_lines < 80) {
        g_dbg_stat_lines++;
        overlay_logf("statvfs '%s' -> %d errno=%d", path ? path : "?", ret,
                     ret < 0 ? r->_errno : 0);
    }
    return ret;
}

static int ovl_ftruncate_r(struct _reent *r, void *fd, off_t len) {
    ovl_file_t *f = (ovl_file_t *)fd;
    if (len < 0) {
        r->_errno = EINVAL;
        return -1;
    }
    if (f->source != 0 || !g_sd_ok) {
        r->_errno = (f->source != 0) ? EROFS : EIO;
        return -1;
    }
    Result rc = sd_file_set_size(&f->fd, (s64)len);
    if (R_SUCCEEDED(rc))
        return 0;
    r->_errno = ovl_errno(rc);
    return -1;
}

static int ovl_fsync_r(struct _reent *r, void *fd) {
    ovl_file_t *f = (ovl_file_t *)fd;
    if (f->source != 0)
        return 0;
    if (!g_sd_ok) {
        r->_errno = EIO;
        return -1;
    }
    Result rc = sd_file_flush(&f->fd);
    if (R_SUCCEEDED(rc))
        return 0;
    r->_errno = ovl_errno(rc);
    return -1;
}

static int ovl_chmod_r(struct _reent *r, const char *path, mode_t mode) {
    (void)path;
    (void)mode;
    r->_errno = ENOSYS;
    return -1;
}

static int ovl_fchmod_r(struct _reent *r, void *fd, mode_t mode) {
    (void)fd;
    (void)mode;
    r->_errno = ENOSYS;
    return -1;
}

static int ovl_rmdir_r(struct _reent *r, const char *name) {
    char vpath[OVL_PATH_MAX];
    int err = ovl_normalize(name, vpath);
    if (err != 0) {
        r->_errno = -err;
        return -1;
    }
    if (vpath[0] == '/' && vpath[1] == '\0') {
        r->_errno = EBUSY;
        return -1;
    }
    FsDirEntryType t;
    Result rc = sd_get_type(vpath, &t);
    if (R_SUCCEEDED(rc)) {
        if (t == FsDirEntryType_File) {
            r->_errno = ENOTDIR;
            return -1;
        }
        rc = sd_delete_dir(vpath);
        if (R_SUCCEEDED(rc))
            return 0;
        r->_errno = ovl_errno(rc);
        return -1;
    }
    if (g_sd_ok && R_VALUE(rc) != 0x202) {
        r->_errno = ovl_errno(rc);
        return -1;
    }
    if (g_romfs.has_payload) {
        romfs_entry_t rf;
        ovl_kind_t rk = romfs_resolve(vpath, &rf);
        if (rk == OVL_FILE) {
            r->_errno = ENOTDIR;
            return -1;
        }
        if (rk == OVL_DIR) {
            r->_errno = EROFS;
            return -1;
        }
    }
    r->_errno = ENOENT;
    return -1;
}

/* ------------------------------------------------------------------------- */
/* Target devoptab installation                                              */
/* ------------------------------------------------------------------------- */

static bool in_range(u64 p, u64 start, u64 end) {
    return p >= start && p < end;
}

static void overlay_install_target_fs(u64 map_addr, const NroHeader *hdr) {
    if (!g_romfs.has_payload || !hdr) {
        overlay_logf("install_fs: skipped payload=%d hdr=%d",
                     g_romfs.has_payload ? 1 : 0, hdr ? 1 : 0);
        return;
    }

    u64 text_start = map_addr + (u64)hdr->segments[0].file_off;
    u64 text_end = text_start + (u64)hdr->segments[0].size;
    u64 rw_start = map_addr + (u64)hdr->segments[2].file_off;
    u64 rw_end = rw_start + (u64)hdr->segments[2].size + (u64)hdr->bss_size;
    rw_start = (rw_start + 7ull) & ~7ull;
    overlay_logf("install_fs: range text=%llx-%llx rw=%llx-%llx",
                 (unsigned long long)text_start, (unsigned long long)text_end,
                 (unsigned long long)rw_start, (unsigned long long)rw_end);
    if (rw_end < rw_start + 0x140ull) {
        overlay_logf("install_fs: rw range too small");
        return;
    }

    /* libnx stores the device name in fsdev_fsdevice.name[] (32 bytes),
     * located 0x120 bytes after the start of its fsdev_fsdevice entry.  The
     * embedded devoptab_t starts 8 bytes after the entry start, so the tab is
     * found at (name - 0x118).  Search for the literal bytes instead of
     * chasing arbitrary pointers from the target's data: reading target bytes
     * is safe across the whole mapped rw range, and the structural checks
     * below reject any false match. */
    u64 next_prog = rw_start + 0x100000ull;
    int rejected = 0;
    for (u64 a = rw_start; a + 5ull <= rw_end; a++) {
        if (a >= next_prog) {
            overlay_logf("install_fs: scan at 0x%llx", (unsigned long long)a);
            next_prog += 0x100000ull;
        }
        const volatile u8 *s = (const volatile u8 *)(uintptr_t)a;
        if (s[0] != 's' || s[1] != 'd' || s[2] != 'm' || s[3] != 'c' || s[4] != '\0')
            continue;

        u64 match = a;
        if (match < rw_start + 0x118ull)
            continue;
        u64 tab_addr = match - 0x118ull;
        if (tab_addr + sizeof(devoptab_t) > rw_end)
            continue;

        devoptab_t *tab = (devoptab_t *)(uintptr_t)tab_addr;
        u64 ssz = (u64)(uintptr_t)tab->structSize;
        u64 open_r = (u64)(uintptr_t)tab->open_r;
        u64 read_r = (u64)(uintptr_t)tab->read_r;
        u64 stat_r = (u64)(uintptr_t)tab->stat_r;
        u64 dsz = (u64)(uintptr_t)tab->dirStateSize;
        u64 diropen_r = (u64)(uintptr_t)tab->diropen_r;
        u64 dirnext_r = (u64)(uintptr_t)tab->dirnext_r;
        u64 dd = (u64)(uintptr_t)tab->deviceData;

        bool ok = tab->name == (const char *)(uintptr_t)match &&
                  ssz >= 0x20 && ssz <= 0x300 &&
                  in_range(open_r, text_start, text_end) &&
                  in_range(read_r, text_start, text_end) &&
                  in_range(stat_r, text_start, text_end) &&
                  dsz >= 0x10 && dsz <= 0x20000 &&
                  in_range(diropen_r, text_start, text_end) &&
                  in_range(dirnext_r, text_start, text_end) &&
                  in_range(dd, rw_start, rw_end);
        if (!ok) {
            if (rejected < 4) {
                rejected++;
                overlay_logf("install_fs: pattern 0x%llx rejected (tab=0x%llx ssz=0x%llx)",
                             (unsigned long long)match, (unsigned long long)tab_addr,
                             (unsigned long long)ssz);
            }
            continue;
        }

        overlay_logf("install_fs: found devoptab at 0x%llx (ssz=0x%llx dsz=0x%llx devdata=0x%llx)",
                     (unsigned long long)tab_addr, (unsigned long long)ssz,
                     (unsigned long long)dsz, (unsigned long long)dd);
        overlay_logf("install_fs: patching");
        tab->structSize = sizeof(ovl_file_t);
        tab->open_r = ovl_open_r;
        tab->close_r = ovl_close_r;
        tab->write_r = ovl_write_r;
        tab->read_r = ovl_read_r;
        tab->seek_r = ovl_seek_r;
        tab->fstat_r = ovl_fstat_r;
        tab->stat_r = ovl_stat_r;
        tab->link_r = ovl_link_r;
        tab->unlink_r = ovl_unlink_r;
        tab->chdir_r = ovl_chdir_r;
        tab->rename_r = ovl_rename_r;
        tab->mkdir_r = ovl_mkdir_r;
        tab->dirStateSize = sizeof(ovl_dir_t);
        tab->diropen_r = ovl_diropen_r;
        tab->dirreset_r = ovl_dirreset_r;
        tab->dirnext_r = ovl_dirnext_r;
        tab->dirclose_r = ovl_dirclose_r;
        tab->statvfs_r = ovl_statvfs_r;
        tab->ftruncate_r = ovl_ftruncate_r;
        tab->fsync_r = ovl_fsync_r;
        tab->chmod_r = ovl_chmod_r;
        tab->fchmod_r = ovl_fchmod_r;
        tab->rmdir_r = ovl_rmdir_r;
        tab->lstat_r = ovl_stat_r;
        overlay_logf("install_fs: patched");
        g_target_sdmc_fs = (FsFileSystem *)((u8 *)dd + 0x108);
        overlay_logf("install_fs: target sdmc fs=%p", (void *)g_target_sdmc_fs);
        return;
    }
    overlay_logf("install_fs: scan done");
    overlay_logf("install_fs: sdmc devoptab NOT FOUND");
}

/* ------------------------------------------------------------------------- */
/* NRO reading                                                               */
/* ------------------------------------------------------------------------- */

static int overlay_read_nro_from_romfs(const char *vpath, void *dst, size_t capacity, size_t *out_size) {
    if (!g_romfs.has_payload)
        return -1;
    romfs_entry_t rf;
    ovl_kind_t rk = romfs_resolve(vpath, &rf);
    if (rk == OVL_DIR)
        return -2;
    if (rk != OVL_FILE)
        return -1;
    if (rf.data_size < sizeof(NroStart) + sizeof(NroHeader) ||
        rf.data_size > (u64)capacity)
        return -2;
    u8 hbuf[sizeof(NroStart) + sizeof(NroHeader)];
    if (R_FAILED(romfs_read_storage(rf.data_off, hbuf, sizeof(hbuf))))
        return -2;
    const NroHeader *h = (const NroHeader *)(hbuf + sizeof(NroStart));
    if (h->magic != NROHEADER_MAGIC || h->size < sizeof(hbuf) ||
        (u64)h->size > rf.data_size || (u64)h->size > (u64)capacity)
        return -2;
    memcpy(dst, hbuf, sizeof(hbuf));
    if (h->size > sizeof(hbuf)) {
        if (R_FAILED(romfs_read_storage(rf.data_off + sizeof(hbuf),
                                        (u8 *)dst + sizeof(hbuf),
                                        (size_t)h->size - sizeof(hbuf))))
            return -2;
    }
    *out_size = (size_t)h->size;
    return 1;
}

static int overlay_read_nro_from_sd(const char *vpath, void *dst, size_t capacity, size_t *out_size) {
    FsDirEntryType t;
    Result sdrc = sd_get_type(vpath, &t);
    if (R_FAILED(sdrc) || t != FsDirEntryType_File)
        return (R_SUCCEEDED(sdrc) && t == FsDirEntryType_Dir) ? -2 : -1;
    FsFile fd;
    Result rc = sd_open_file(vpath, FsOpenMode_Read, &fd);
    if (R_FAILED(rc))
        return -2;
    s64 fsize = 0;
    rc = sd_file_get_size(&fd, &fsize);
    if (R_FAILED(rc) || fsize < (s64)(sizeof(NroStart) + sizeof(NroHeader))) {
        sd_file_close(&fd);
        return -2;
    }
    u8 hbuf[sizeof(NroStart) + sizeof(NroHeader)];
    rc = file_read_full(&fd, 0, hbuf, sizeof(hbuf));
    if (R_FAILED(rc)) {
        sd_file_close(&fd);
        return -2;
    }
    const NroHeader *h = (const NroHeader *)(hbuf + sizeof(NroStart));
    if (h->magic != NROHEADER_MAGIC || h->size < sizeof(hbuf) ||
        (u64)h->size > (u64)capacity || (s64)h->size > fsize) {
        sd_file_close(&fd);
        return -2;
    }
    memcpy(dst, hbuf, sizeof(hbuf));
    if (h->size > sizeof(hbuf)) {
        rc = file_read_full(&fd, (s64)sizeof(hbuf), (u8 *)dst + sizeof(hbuf),
                            (size_t)h->size - sizeof(hbuf));
        if (R_FAILED(rc)) {
            sd_file_close(&fd);
            return -2;
        }
    }
    sd_file_close(&fd);
    *out_size = (size_t)h->size;
    return 0;
}

int overlay_read_nro(const char *virtual_path, void *dst, size_t capacity, size_t *out_size) {
    char vpath[OVL_PATH_MAX];
    if (ovl_normalize(virtual_path, vpath) != 0)
        return -1;
    if (!out_size)
        return -2;
    *out_size = 0;

    /* In romfs-first mode (patch NSPs), prefer payload over SD. */
    if (g_romfs_first) {
        int rr = overlay_read_nro_from_romfs(vpath, dst, capacity, out_size);
        if (rr >= 0)
            return rr;
        if (rr == -2)
            return -2;
        return overlay_read_nro_from_sd(vpath, dst, capacity, out_size);
    }

    int sr = overlay_read_nro_from_sd(vpath, dst, capacity, out_size);
    if (sr >= 0)
        return sr;
    if (sr == -2)
        return -2;
    return overlay_read_nro_from_romfs(vpath, dst, capacity, out_size);
}
