#pragma once

#include <switch.h>
#include <stdbool.h>
#include <stddef.h>

/*
 * nsp-nrobuilder overlay filesystem support.
 *
 * In embedded mode the NSP's RomFS contains:
 *
 *     /nextNroPath
 *     /nextArgv
 *     /payload/switch/<Port>/...
 *
 * The loader keeps the port data inside the NSP (so HacBrewPackLZ can compress
 * it) and exposes the NSP payload as a read-only lower layer below the real SD
 * card (sdmc:).  Writes always go to the SD card; a file that exists only in
 * RomFS is copied up to the SD card before it is opened for writing.
 */

/* Write a diagnostic line to sdmc:/nsp-nrobuilder-debug.log (once the SD
 * filesystem has been opened by overlay_init). */
void overlay_logf(const char *fmt, ...);

/* Initialise the RomFS reader (current process storage) and the SD
 * filesystem.  Idempotent.  Returns true when a payload directory exists in
 * the NSP RomFS (embedded mode). */
bool overlay_init(void);

/* True when the current RomFS contains a payload directory. */
bool overlay_is_embed(void);

/* Read a file from the RomFS root (e.g. "nextNroPath") into buf and NUL
 * terminate it.  Returns the number of bytes read or -1 on failure. */
int overlay_romfs_read_root_file(const char *name, char *buf, size_t buf_size);

/* Set the overlay working directory to the directory containing the main NRO
 * (virtual path such as "sdmc:/switch/port/game.nro"). */
void overlay_set_default_cwd(const char *nro_path);

/* Read a whole NRO image.  Tries the SD card first and then the RomFS payload
 * overlay.  Returns 0 if read from SD, 1 if read from RomFS, -1 if not found
 * and -2 on error.  On success *out_size receives the NRO header size. */
int overlay_read_nro(const char *virtual_path, void *dst, size_t capacity, size_t *out_size);

/* Patch an NRO buffer (before mapping) so that the call to __libnx_init is
 * redirected through overlay_init_hook.  *out_orig_offset receives the offset
 * of the original __libnx_init from the NRO base.  When __libnx_init ends with
 * a tail branch to __libc_init_array, that branch is turned into RET and
 * *out_init_array_offset receives the offset of __libc_init_array (the hook
 * calls it after installing the overlay filesystem, so static constructors
 * already see the embedded payload). */
bool overlay_patch_nro(void *nrobuf, size_t nro_size, u64 *out_orig_offset,
                       u64 *out_init_array_offset);

/* Arm the hook for the NRO that is about to be started. */
void overlay_arm_target(u64 map_addr, const NroHeader *hdr, u64 orig_init_addr,
                        u64 init_array_off);

/* Hook replacing the target's __libnx_init. */
void overlay_init_hook(void *ctx, Handle main_thread, void *saved_lr);
