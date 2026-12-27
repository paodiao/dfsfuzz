// SPDX-License-Identifier: GPL-2.0
/*
 * orangefs_trace.bpf.c — OrangeFS pvfs2fuse uprobe tracer.
 *
 * Primary uprobes attach to OrangeFS's own synchronous pvfs_fuse_* handlers
 * inside /opt/orangefs/bin/pvfs2fuse (19 callbacks + 1 shared uretprobe):
 *
 *   pvfs_fuse_getattr, pvfs_fuse_fgetattr, pvfs_fuse_readlink,
 *   pvfs_fuse_mkdir, pvfs_fuse_unlink, pvfs_fuse_rmdir, pvfs_fuse_symlink,
 *   pvfs_fuse_rename, pvfs_fuse_chmod, pvfs_fuse_chown, pvfs_fuse_truncate,
 *   pvfs_fuse_utime, pvfs_fuse_open, pvfs_fuse_create, pvfs_fuse_read,
 *   pvfs_fuse_write, pvfs_fuse_release, pvfs_fuse_fsync, pvfs_fuse_readdir.
 *
 * Lightweight thread-context helpers attach on the same FUSE worker thread:
 *   - __ucov_start / __ucov_stop (libucov.so): captures syscall caller PID
 *     (req->ctx.pid passed by libfuse) and defensively clears per-thread state
 *     on request exit.
 *   - fuse_lib_lookup entry/ret (libfuse.so.2, optional): distinguishes
 *     LOOKUP from GETATTR when pvfs_fuse_getattr executes.
 *
 * All large structs stay in BPF map memory (ofs_scratch / ofs_inflight /
 * ringbuf) so BPF stack usage stays well below the 512-byte verifier limit.
 */

#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>

#include "orangefs_trace.h"

#define OFS_S_IFREG 0x8000
#define OFS_S_IFDIR 0x4000
#define OFS_S_IFLNK 0xA000
#define OFS_S_IFMT  0xF000

/* x86_64 Linux glibc struct stat layout:
 * st_dev(0..7), st_ino(8..15), st_nlink(16..23), st_mode(24..27). */
#define OFS_X86_64_STAT_MODE_OFF 24

#define OFS_TRUNC_PATH  1
#define OFS_TRUNC_PATH2 2

/* Wrapper keeping nesting depth alongside the outer in-flight event so an
 * inner pvfs_fuse_* call cannot prematurely consume or clobber the outer op. */
struct ofs_inflight_val {
	u32 depth;
	u32 pad;
	struct orangefs_raw_event ev;
};

struct {
	__uint(type, BPF_MAP_TYPE_RINGBUF);
	__uint(max_entries, 4 * 1024 * 1024);
} ofs_events SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, 4096);
	__type(key, u64);
	__type(value, struct ofs_inflight_val);
} ofs_inflight SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__uint(max_entries, 1);
	__type(key, u32);
	__type(value, struct ofs_inflight_val);
} ofs_scratch SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, 4096);
	__type(key, u64);
	__type(value, u32);
} ofs_caller_pid SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, 4096);
	__type(key, u64);
	__type(value, u8);
} ofs_in_lookup SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__uint(max_entries, 1);
	__type(key, u32);
	__type(value, u64);
} ofs_drop_count SEC(".maps");

static __always_inline u32 ofs_copy_user_str(char *dst, u32 size, u64 src,
					     u32 *truncated, u32 bit)
{
	int n;

	if (!src) {
		dst[0] = 0;
		return 0;
	}
	n = bpf_probe_read_user_str(dst, size, (void *)src);
	if (n <= 0) {
		dst[0] = 0;
		return 0;
	}
	if ((u32)n >= size) {
		*truncated |= bit;
		return size - 1;
	}
	return (u32)n - 1;
}

static __always_inline int ofs_record_entry(u32 func_id, u64 path_ptr,
					    u64 path2_ptr, u64 off, u64 size,
					    u32 mode, u64 stbuf_ptr)
{
	u64 key = bpf_get_current_pid_tgid();
	u32 zero = 0;
	u32 truncated = 0;
	u32 *caller_pid;
	struct ofs_inflight_val *cur;
	struct ofs_inflight_val *slot;
	struct orangefs_raw_event *st;

	/* Track nesting depth so inner pvfs_fuse_* returns do not pop the
	 * outer operation prematurely. */
	cur = bpf_map_lookup_elem(&ofs_inflight, &key);
	if (cur) {
		cur->depth++;
		return 0;
	}

	slot = bpf_map_lookup_elem(&ofs_scratch, &zero);
	if (!slot)
		return 0;

	slot->depth = 0;
	slot->pad = 0;
	st = &slot->ev;
	st->ts = 0;
	st->entry_ts = bpf_ktime_get_ns();
	st->stbuf_ptr = stbuf_ptr;
	st->off = off;
	st->size = size;
	st->func_id = func_id;
	st->ret = 0;
	st->mode = mode;
	caller_pid = bpf_map_lookup_elem(&ofs_caller_pid, &key);
	st->pid = caller_pid ? *caller_pid : 0;
	st->gpid = (u32)(key >> 32);
	st->path_len = ofs_copy_user_str(st->path, ORANGEFS_TRACE_PATH_MAX,
					 path_ptr, &truncated,
					 OFS_TRUNC_PATH);
	st->path2_len = ofs_copy_user_str(st->path2, ORANGEFS_TRACE_PATH_MAX,
					  path2_ptr, &truncated,
					  OFS_TRUNC_PATH2);
	st->truncated = truncated;

	bpf_map_update_elem(&ofs_inflight, &key, slot, BPF_ANY);
	return 0;
}

/* ── Context helpers (libucov.so / libfuse.so.2) ─────────────── */

SEC("uprobe/ofs_ucov_start")
int ofs_ucov_start(struct pt_regs *ctx)
{
	u64 key = bpf_get_current_pid_tgid();
	u32 caller_pid = (u32)PT_REGS_PARM1(ctx);

	if (caller_pid)
		bpf_map_update_elem(&ofs_caller_pid, &key, &caller_pid, BPF_ANY);
	else
		bpf_map_delete_elem(&ofs_caller_pid, &key);
	return 0;
}

SEC("uprobe/ofs_ucov_stop")
int ofs_ucov_stop(struct pt_regs *ctx)
{
	u64 key = bpf_get_current_pid_tgid();

	/* __ucov_stop runs after libfuse finishes each request, outside all
	 * pvfs_fuse_* and fuse_lib_lookup frames; clear any stale per-thread
	 * state defensively so a missed uretprobe can never wedge tracing. */
	bpf_map_delete_elem(&ofs_caller_pid, &key);
	bpf_map_delete_elem(&ofs_inflight, &key);
	bpf_map_delete_elem(&ofs_in_lookup, &key);
	return 0;
}

SEC("uprobe/ofs_lookup_enter")
int ofs_lookup_enter(struct pt_regs *ctx)
{
	u64 key = bpf_get_current_pid_tgid();
	u8 one = 1;

	bpf_map_update_elem(&ofs_in_lookup, &key, &one, BPF_ANY);
	return 0;
}

SEC("uretprobe/ofs_lookup_exit")
int ofs_lookup_exit(struct pt_regs *ctx)
{
	u64 key = bpf_get_current_pid_tgid();

	bpf_map_delete_elem(&ofs_in_lookup, &key);
	return 0;
}

/* ── OrangeFS internal pvfs_fuse_* entry uprobes ─────────────── */

/* pvfs_fuse_getattr(const char *path, struct stat *stbuf) */
SEC("uprobe/ofs_getattr")
int ofs_getattr(struct pt_regs *ctx)
{
	u64 key = bpf_get_current_pid_tgid();
	u8 *in_lookup = bpf_map_lookup_elem(&ofs_in_lookup, &key);
	u32 fid = in_lookup ? OFS_FUNC_LOOKUP : OFS_FUNC_GETATTR;

	return ofs_record_entry(fid, (u64)PT_REGS_PARM1(ctx), 0, 0, 0, 0,
				(u64)PT_REGS_PARM2(ctx));
}

/* pvfs_fuse_fgetattr(const char *path, struct stat *stbuf, struct fuse_file_info *fi) */
SEC("uprobe/ofs_fgetattr")
int ofs_fgetattr(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_GETATTR, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, 0, (u64)PT_REGS_PARM2(ctx));
}

/* pvfs_fuse_readlink(const char *path, char *buf, size_t size) */
SEC("uprobe/ofs_readlink")
int ofs_readlink(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_READLINK, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, OFS_S_IFLNK, 0);
}

/* pvfs_fuse_mkdir(const char *path, mode_t mode) */
SEC("uprobe/ofs_mkdir")
int ofs_mkdir(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_MKDIR, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, OFS_S_IFDIR, 0);
}

/* pvfs_fuse_unlink(const char *path) */
SEC("uprobe/ofs_unlink")
int ofs_unlink(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_UNLINK, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, 0, 0);
}

/* pvfs_fuse_rmdir(const char *path) */
SEC("uprobe/ofs_rmdir")
int ofs_rmdir(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_RMDIR, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, OFS_S_IFDIR, 0);
}

/* pvfs_fuse_symlink(const char *from, const char *to):
 * in libfuse high-level API, `to` is the new linkpath and `from` is the
 * raw target payload. Match GlusterFS/DAG: path = linkpath, path2 = target. */
SEC("uprobe/ofs_symlink")
int ofs_symlink(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_SYMLINK, (u64)PT_REGS_PARM2(ctx),
				(u64)PT_REGS_PARM1(ctx), 0, 0, OFS_S_IFLNK, 0);
}

/* pvfs_fuse_rename(const char *from, const char *to) */
SEC("uprobe/ofs_rename")
int ofs_rename(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_RENAME, (u64)PT_REGS_PARM1(ctx),
				(u64)PT_REGS_PARM2(ctx), 0, 0, 0, 0);
}

/* pvfs_fuse_chmod(const char *path, mode_t mode) */
SEC("uprobe/ofs_chmod")
int ofs_chmod(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_SETATTR, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, 0, 0);
}

/* pvfs_fuse_chown(const char *path, uid_t uid, gid_t gid) */
SEC("uprobe/ofs_chown")
int ofs_chown(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_SETATTR, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, 0, 0);
}

/* pvfs_fuse_utime(const char *path, struct utimbuf *timbuf) */
SEC("uprobe/ofs_utime")
int ofs_utime(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_SETATTR, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, 0, 0);
}

/* pvfs_fuse_truncate(const char *path, off_t size):
 * Match GlusterFS SETATTR truncate encoding: off = new size, size = 0. */
SEC("uprobe/ofs_truncate")
int ofs_truncate(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_SETATTR, (u64)PT_REGS_PARM1(ctx), 0,
				(u64)PT_REGS_PARM2(ctx), 0, OFS_S_IFREG, 0);
}

/* pvfs_fuse_open(const char *path, struct fuse_file_info *fi) */
SEC("uprobe/ofs_open")
int ofs_open(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_FILE_OPEN, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, OFS_S_IFREG, 0);
}

/* pvfs_fuse_create(const char *path, mode_t mode, struct fuse_file_info *fi) */
SEC("uprobe/ofs_create")
int ofs_create(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_CREATE, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, OFS_S_IFREG, 0);
}

/* pvfs_fuse_read(const char *path, char *buf, size_t size, off_t offset, fi) */
SEC("uprobe/ofs_read")
int ofs_read(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_READ, (u64)PT_REGS_PARM1(ctx), 0,
				(u64)PT_REGS_PARM4(ctx),
				(u64)PT_REGS_PARM3(ctx), OFS_S_IFREG, 0);
}

/* pvfs_fuse_write(const char *path, const char *buf, size_t size, off_t offset, fi) */
SEC("uprobe/ofs_write")
int ofs_write(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_WRITE, (u64)PT_REGS_PARM1(ctx), 0,
				(u64)PT_REGS_PARM4(ctx),
				(u64)PT_REGS_PARM3(ctx), OFS_S_IFREG, 0);
}

/* pvfs_fuse_release(const char *path, struct fuse_file_info *fi) */
SEC("uprobe/ofs_release")
int ofs_release(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_RELEASE, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, OFS_S_IFREG, 0);
}

/* pvfs_fuse_fsync(const char *path, int isdatasync, struct fuse_file_info *fi) */
SEC("uprobe/ofs_fsync")
int ofs_fsync(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_FSYNC, (u64)PT_REGS_PARM1(ctx), 0,
				0, 0, OFS_S_IFREG, 0);
}

/* pvfs_fuse_readdir(const char *path, void *buf, fuse_fill_dir_t filler, off_t offset, fi) */
SEC("uprobe/ofs_readdir")
int ofs_readdir(struct pt_regs *ctx)
{
	return ofs_record_entry(OFS_FUNC_ITERATE, (u64)PT_REGS_PARM1(ctx), 0,
				(u64)PT_REGS_PARM4(ctx), 0, OFS_S_IFDIR, 0);
}

/* ── Shared uretprobe for all 19 pvfs_fuse_* callbacks ───────── */

SEC("uretprobe/ofs_common_ret")
int ofs_common_ret(struct pt_regs *ctx)
{
	u64 key = bpf_get_current_pid_tgid();
	struct ofs_inflight_val *slot;
	struct orangefs_raw_event *st;
	s32 ret;
	u32 mode;

	slot = bpf_map_lookup_elem(&ofs_inflight, &key);
	if (!slot)
		return 0;
	if (slot->depth > 0) {
		slot->depth--;
		return 0;
	}

	st = &slot->ev;
	ret = (s32)PT_REGS_RC(ctx);
	mode = st->mode;
	if (st->stbuf_ptr && ret == 0) {
		u32 st_mode = 0;

		if (!bpf_probe_read_user(&st_mode, sizeof(st_mode),
					 (void *)(st->stbuf_ptr +
						  OFS_X86_64_STAT_MODE_OFF)))
			mode = st_mode & OFS_S_IFMT;
	}

	st->ts = bpf_ktime_get_ns();
	st->ret = ret;
	st->mode = mode;
	st->stbuf_ptr = 0;

	if (bpf_ringbuf_output(&ofs_events, st, sizeof(*st), 0) < 0) {
		u32 zero = 0;
		u64 *drops = bpf_map_lookup_elem(&ofs_drop_count, &zero);

		if (drops)
			(*drops)++;
	}

	bpf_map_delete_elem(&ofs_inflight, &key);
	return 0;
}

char LICENSE[] SEC("license") = "GPL";
