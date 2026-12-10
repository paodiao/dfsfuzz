// SPDX-License-Identifier: GPL-2.0
/*
 * nfs_trace.bpf.c - eBPF NFS client VFS function tracer.
 *
 * 22 entry kprobes + 21 return kretprobes (nfs_fsync_dir is entry-only: it
 * always returns 0, so it does not use entry_state).  All argument-derived
 * state is captured at FUNCTION ENTRY into the entry_state map; kretprobes use
 * only that state plus PT_REGS_RC.  The wire event is the HMDFS 108-byte
 * layout (the in-memory event struct is 112 bytes) so the fuzzer can keep
 * using parseHmdfsTraceEvents.
 *
 * NFS-specific deviations from HMDFS:
 *   - sb magic filter (0x6969) everywhere;
 *   - nfs_atomic_open / nfs4_file_open decide CREATE vs FILE_OPEN from
 *     FMODE_CREATED/OPENED and O_TRUNC;
 *   - nfs_lookup handles the NULL/alias dentry return and skips the
 *     LOOKUP_EXCL/LOOKUP_RENAME_TARGET early-return;
 *   - nfs_setattr drops the VFS handle_truncate() ATTR_OPEN call;
 *   - nfs_get_link drops -ECHILD;
 *   - xattr handlers are user.*-only and key is already the suffix.
 */

#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_core_read.h>
#include <bpf/bpf_tracing.h>

#ifndef TASK_COMM_LEN
#define TASK_COMM_LEN 16
#endif

/* Older libbpf versions (e.g. the Ubuntu build host) do not define
 * PT_REGS_PARM6.  On x86_64 the sixth argument is in r9. */
#ifndef NFS_PARM6
#define NFS_PARM6(ctx) (((struct pt_regs *)(ctx))->r9)
#endif

#define NFS_SUPER_MAGIC 0x6969

#ifndef ATTR_SIZE
#define ATTR_SIZE (1u << 3)
#endif
#ifndef ATTR_OPEN
#define ATTR_OPEN (1u << 15)
#endif

#ifndef O_CREAT
#define O_CREAT 0x40
#endif
#ifndef O_TRUNC
#define O_TRUNC 0x200
#endif
#ifndef O_APPEND
#define O_APPEND 0x400
#endif

#define FMODE_OPENED 0x80000
#define FMODE_CREATED 0x100000

#define LOOKUP_EXCL 0x0400
#define LOOKUP_RENAME_TARGET 0x0800

#define EOPENSTALE 518
#define ECHILD 10

#define S_IFLNK 0xa000

/* FuncID values must match prog.HmdfsFuncName / hmdfs_trace.bpf.c. */
#define FUNC_MKDIR 0
#define FUNC_CREATE 1
#define FUNC_RMDIR 2
#define FUNC_UNLINK 3
#define FUNC_RENAME 4
#define FUNC_WRITE 5
#define FUNC_READ 6
#define FUNC_FILE_OPEN 7
#define FUNC_DIR_OPEN 8
#define FUNC_GETATTR 9
#define FUNC_SETATTR 10
#define FUNC_FSYNC 11
#define FUNC_RELEASE 12
#define FUNC_LOOKUP 13
#define FUNC_ITERATE 14
#define FUNC_LINK 16
#define FUNC_SYMLINK 17
#define FUNC_READLINK 18
#define FUNC_GETXATTR 19
#define FUNC_SETXATTR 20

/* -- Event structure (112-byte in-memory ring record; 108-byte wire) -- */
struct nfs_trace_event {
	u64 timestamp;
	u32 func_id;
	s32 ret;
	u64 ino;
	u64 args[6];
	u64 off;
	u64 size;
	u64 entry_ino;
	u32 i_mode;
	u64 entry_ts;
};

_Static_assert(sizeof(struct nfs_trace_event) == 112,
	       "NFS trace event must stay 112 bytes");

/* -- Ring buffer (1 MB; ~8700 records with the 8-byte header) ----- */
struct {
	__uint(type, BPF_MAP_TYPE_RINGBUF);
	__uint(max_entries, 1024 * 1024);
} events SEC(".maps");

/* -- Entry-state map ---------------------------------------------- */
struct entry_key {
	u64 pid;
	u64 fid;
};

struct nfs_entry_val {
	u64 ino;
	u64 mode;
	u64 off;
	u64 size;
	u64 ptr;       /* dentry* for mkdir/symlink/lookup */
	u64 ptr2;      /* file* for atomic_open */
	u64 ts;
	u64 entry_ino; /* rename/link source captured at entry */
	u32 flags;     /* O_* or ATTR_* captured at entry */
	u32 pad;
};

struct {
	__uint(type, BPF_MAP_TYPE_HASH);
	__uint(max_entries, 8192);
	__type(key, struct entry_key);
	__type(value, struct nfs_entry_val);
} entry_state SEC(".maps");

struct {
	__uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
	__uint(max_entries, 1);
	__type(key, u32);
	__type(value, u64);
} nfs_drop_count SEC(".maps");

const volatile int nfs_filter_comm = 1;

/* -- Filters / field helpers -------------------------------------- */
static __always_inline int nfs_comm_ok(void)
{
	if (!nfs_filter_comm)
		return 1;
	char comm[TASK_COMM_LEN];

	bpf_get_current_comm(&comm, sizeof(comm));
	if (comm[0] != 'h' || comm[1] != 'o' || comm[2] != 'r' ||
	    comm[3] != 'c' || comm[4] != 'r' || comm[5] != 'u' ||
	    comm[6] != 'x' || comm[7] != '-' || comm[8] != 'c' ||
	    comm[9] != 'l' || comm[10] != 'i' || comm[11] != 0)
		return 0;
	return 1;
}

/* nfs_sillyrename() calls lookup_one_len(".nfs<fileid><counter>", ...).
 * That is a kernel-internal lookup with flags=0 and no child inode for the
 * first negative probe, so it would otherwise be emitted as a user LOOKUP and
 * misattributed to the enclosing unlink/rename. */
static __always_inline int nfs_lookup_is_silly(struct dentry *d)
{
	char name[4];
	const unsigned char *p;

	if (!d)
		return 0;
	p = BPF_CORE_READ(d, d_name.name);
	if (!p)
		return 0;
	if (bpf_probe_read(name, sizeof(name), p) != 0)
		return 0;
	return name[0] == '.' && name[1] == 'n' &&
	       name[2] == 'f' && name[3] == 's';
}

static __always_inline int nfs_inode_ok(struct inode *in)
{
	if (!in)
		return 0;
	return BPF_CORE_READ(in, i_sb, s_magic) == NFS_SUPER_MAGIC;
}

static __always_inline int nfs_dentry_ok(struct dentry *d)
{
	if (!d)
		return 0;
	return BPF_CORE_READ(d, d_sb, s_magic) == NFS_SUPER_MAGIC;
}

static __always_inline int nfs_file_ok(struct file *f)
{
	if (!f)
		return 0;
	return nfs_inode_ok(BPF_CORE_READ(f, f_inode));
}

static __always_inline int nfs_iocb_ok(struct kiocb *io)
{
	if (!io)
		return 0;
	return nfs_inode_ok(BPF_CORE_READ(io, ki_filp, f_inode));
}

static __always_inline int nfs_path_ok(struct path *p)
{
	if (!p)
		return 0;
	return nfs_inode_ok(BPF_CORE_READ(p, dentry, d_inode));
}

static __always_inline u64 nfs_ino_of(struct inode *in)
{
	if (!in)
		return 0;
	return BPF_CORE_READ(in, i_ino);
}

static __always_inline u32 nfs_mode_of(struct inode *in)
{
	if (!in)
		return 0;
	return BPF_CORE_READ(in, i_mode);
}

static __always_inline u64 nfs_isize_of(struct inode *in)
{
	if (!in)
		return 0;
	return BPF_CORE_READ(in, i_size);
}

static __always_inline struct inode *nfs_d_inode(struct dentry *d)
{
	if (!d)
		return 0;
	return BPF_CORE_READ(d, d_inode);
}

/* -- Entry-state plumbing ----------------------------------------- */
static __always_inline void nfs_store(u32 fid, struct nfs_entry_val *v)
{
	struct entry_key k = {
		.pid = bpf_get_current_pid_tgid(),
		.fid = fid,
	};
	v->ts = bpf_ktime_get_ns();
	bpf_map_update_elem(&entry_state, &k, v, BPF_ANY);
}

static __always_inline int nfs_take(u32 fid, struct nfs_entry_val *out)
{
	struct entry_key k = {
		.pid = bpf_get_current_pid_tgid(),
		.fid = fid,
	};
	struct nfs_entry_val *v = bpf_map_lookup_elem(&entry_state, &k);
	if (!v)
		return 0;
	*out = *v;
	bpf_map_delete_elem(&entry_state, &k);
	return 1;
}

static __always_inline struct nfs_trace_event *nfs_reserve(u32 fid, int ret)
{
	struct nfs_trace_event *e;

	e = bpf_ringbuf_reserve(&events, sizeof(*e), 0);
	if (!e) {
		u32 zero = 0;
		u64 *drops = bpf_map_lookup_elem(&nfs_drop_count, &zero);
		if (drops)
			*drops += 1;
		return 0;
	}
	e->timestamp = bpf_ktime_get_ns();
	e->func_id = fid;
	e->ret = ret;
	e->ino = 0;
	e->args[0] = 0;
	e->args[1] = 0;
	e->args[2] = 0;
	e->args[3] = bpf_get_current_pid_tgid();
	e->args[4] = 0;
	e->args[5] = 0;
	e->off = 0;
	e->size = 0;
	e->entry_ino = 0;
	e->i_mode = 0;
	e->entry_ts = 0;
	return e;
}

static __always_inline void nfs_fill(struct nfs_trace_event *e,
				     const struct nfs_entry_val *v)
{
	e->ino = v->ino;
	e->off = v->off;
	e->size = v->size;
	e->entry_ino = v->entry_ino;
	e->i_mode = (u32)v->mode;
	e->entry_ts = v->ts;
}

static __always_inline int nfs_emit_int(u32 fid, int ret)
{
	struct nfs_entry_val v;
	struct nfs_trace_event *e;

	if (!nfs_take(fid, &v))
		return 0;
	e = nfs_reserve(fid, ret);
	if (!e)
		return 0;
	nfs_fill(e, &v);
	bpf_ringbuf_submit(e, 0);
	return 0;
}

static __always_inline int nfs_emit_dentry(u32 fid, int ret,
					   struct nfs_entry_val *v,
					   int symlink_fallback)
{
	struct nfs_trace_event *e = nfs_reserve(fid, ret);
	struct inode *in = 0;

	if (!e)
		return 0;
	nfs_fill(e, v);
	if (ret == 0) {
		in = nfs_d_inode((struct dentry *)v->ptr);
		if (in) {
			e->entry_ino = nfs_ino_of(in);
			e->i_mode = nfs_mode_of(in);
		} else if (symlink_fallback) {
			e->i_mode = S_IFLNK;
		}
	}
	bpf_ringbuf_submit(e, 0);
	return 0;
}

static __always_inline int nfs_emit_lookup(unsigned long fret,
					   struct nfs_entry_val *v)
{
	struct nfs_trace_event *e;
	struct dentry *d = 0;
	struct inode *in = 0;
	int ret;

	if (fret >= (unsigned long)-4095) {
		ret = (int)(long)fret;
	} else {
		ret = 0;
		d = (struct dentry *)fret;
		if (!d)
			d = (struct dentry *)v->ptr;
	}
	e = nfs_reserve(FUNC_LOOKUP, ret);
	if (!e)
		return 0;
	nfs_fill(e, v);
	if (ret == 0 && d) {
		in = nfs_d_inode(d);
		if (in) {
			e->entry_ino = nfs_ino_of(in);
			e->i_mode = nfs_mode_of(in);
		}
	}
	bpf_ringbuf_submit(e, 0);
	return 0;
}

static __always_inline int nfs_emit_getlink(unsigned long fret,
					    struct nfs_entry_val *v)
{
	struct nfs_trace_event *e;
	int ret;

	if ((long)fret == -ECHILD)
		return 0;
	ret = (fret >= (unsigned long)-4095) ? (int)(long)fret : 0;
	e = nfs_reserve(FUNC_READLINK, ret);
	if (!e)
		return 0;
	nfs_fill(e, v);
	bpf_ringbuf_submit(e, 0);
	return 0;
}

static __always_inline int nfs_emit_atomic_open(int ret,
						struct nfs_entry_val *v)
{
	struct nfs_trace_event *e;
	struct file *f = (struct file *)v->ptr2;
	struct dentry *d = (struct dentry *)v->ptr;
	struct inode *in = 0;
	u32 fmode = 0;
	u64 ino = 0;
	u64 entry_ino = 0;
	u32 mode = 0;
	u32 fid;

	if (ret == -EOPENSTALE)
		return 0;
	if (f)
		fmode = BPF_CORE_READ(f, f_mode);

	if (ret == 0) {
		if (!(fmode & FMODE_OPENED))
			return 0; /* finish_no_open / O_DIRECTORY */
		in = 0;
		if (f)
			in = BPF_CORE_READ(f, f_inode);
		if (!in)
			in = nfs_d_inode(d);
		ino = nfs_ino_of(in);
		mode = nfs_mode_of(in);
		if (fmode & FMODE_CREATED) {
			fid = FUNC_CREATE;
			entry_ino = ino;
			ino = v->ino;
		} else if (v->flags & O_TRUNC) {
			fid = FUNC_CREATE;
			entry_ino = ino;
		} else {
			fid = FUNC_FILE_OPEN;
			entry_ino = 0;
		}
	} else if (v->flags & O_CREAT) {
		fid = FUNC_CREATE;
		ino = v->ino;
		in = nfs_d_inode(d);
		entry_ino = nfs_ino_of(in);
		mode = nfs_mode_of(in);
	} else {
		fid = FUNC_FILE_OPEN;
		ino = v->ino;
		entry_ino = 0;
		mode = 0;
	}

	e = nfs_reserve(fid, ret);
	if (!e)
		return 0;
	nfs_fill(e, v);
	e->ino = ino;
	e->entry_ino = entry_ino;
	e->i_mode = mode;
	bpf_ringbuf_submit(e, 0);
	return 0;
}

static __always_inline int nfs_emit_file_open(int ret,
					      struct nfs_entry_val *v)
{
	struct nfs_trace_event *e;
	u32 fid = FUNC_FILE_OPEN;
	u64 entry_ino = 0;

	if (ret == -EOPENSTALE)
		return 0;
	if (ret == 0 && (v->flags & O_TRUNC)) {
		fid = FUNC_CREATE;
		entry_ino = v->ino;
	}
	e = nfs_reserve(fid, ret);
	if (!e)
		return 0;
	nfs_fill(e, v);
	e->entry_ino = entry_ino;
	bpf_ringbuf_submit(e, 0);
	return 0;
}

/* -- Entry kprobe macro ------------------------------------------- */
#define DEFINE_NFS_ENTRY(name, fid, ok_expr, skip_expr, ino_expr, mode_expr, \
			 off_expr, size_expr, ptr_expr, ptr2_expr, flags_expr, \
			 entry_ino_expr)                                      \
	SEC("kprobe/nfs_" #name)                                             \
	int BPF_KPROBE(nfs_##name##_entry)                                   \
	{                                                                    \
		u64 a1 = PT_REGS_PARM1(ctx);                                 \
		u64 a2 = PT_REGS_PARM2(ctx);                                 \
		u64 a3 = PT_REGS_PARM3(ctx);                                 \
		u64 a4 = PT_REGS_PARM4(ctx);                                 \
		if (!nfs_comm_ok())                                          \
			return 0;                                            \
		if (skip_expr)                                               \
			return 0;                                            \
		if (!(ok_expr))                                              \
			return 0;                                            \
		struct nfs_entry_val v = {                                   \
			.ino = (ino_expr),                                   \
			.mode = (mode_expr),                                 \
			.off = (off_expr),                                   \
			.size = (size_expr),                                 \
			.ptr = (ptr_expr),                                   \
			.ptr2 = (ptr2_expr),                                 \
			.flags = (flags_expr),                               \
			.entry_ino = (entry_ino_expr),                       \
		};                                                           \
		nfs_store((fid), &v);                                        \
		return 0;                                                    \
	}

/* Same as DEFINE_NFS_ENTRY, but the probe symbol is given explicitly.  The
 * nfs4_* symbols cannot be produced by the "nfs_" prefix helper above. */
#define DEFINE_NFS_ENTRY_SYM(sym, name, fid, ok_expr, skip_expr, ino_expr,      \
			     mode_expr, off_expr, size_expr, ptr_expr,          \
			     ptr2_expr, flags_expr, entry_ino_expr)             \
	SEC("kprobe/" #sym)                                                 \
	int BPF_KPROBE(nfs_##name##_entry)                                  \
	{                                                                   \
		u64 a1 = PT_REGS_PARM1(ctx);                                \
		u64 a2 = PT_REGS_PARM2(ctx);                                \
		u64 a3 = PT_REGS_PARM3(ctx);                                \
		u64 a4 = PT_REGS_PARM4(ctx);                                \
		u64 a6 = NFS_PARM6(ctx);                                    \
		if (!nfs_comm_ok())                                         \
			return 0;                                           \
		if (skip_expr)                                              \
			return 0;                                           \
		if (!(ok_expr))                                             \
			return 0;                                           \
		struct nfs_entry_val v = {                                  \
			.ino = (ino_expr),                                  \
			.mode = (mode_expr),                                \
			.off = (off_expr),                                  \
			.size = (size_expr),                                \
			.ptr = (ptr_expr),                                  \
			.ptr2 = (ptr2_expr),                                \
			.flags = (flags_expr),                              \
			.entry_ino = (entry_ino_expr),                      \
		};                                                          \
		nfs_store((fid), &v);                                       \
		return 0;                                                   \
	}

/* -- Return kretprobe macros -------------------------------------- */
#define DEFINE_NFS_KRET_INT(name, fid)                                       \
	SEC("kretprobe/nfs_" #name)                                          \
	int BPF_KRETPROBE(nfs_##name##_ret, int ret)                         \
	{                                                                    \
		if (!nfs_comm_ok())                                          \
			return 0;                                            \
		return nfs_emit_int((fid), ret);                             \
	}

#define DEFINE_NFS_KRET_INT_SYM(sym, name, fid)                              \
	SEC("kretprobe/" #sym)                                               \
	int BPF_KRETPROBE(nfs_##name##_ret, int ret)                         \
	{                                                                    \
		if (!nfs_comm_ok())                                          \
			return 0;                                            \
		return nfs_emit_int((fid), ret);                             \
	}

#define DEFINE_NFS_KRET_DENTRY(name, fid, fallback)                          \
	SEC("kretprobe/nfs_" #name)                                          \
	int BPF_KRETPROBE(nfs_##name##_ret, int ret)                         \
	{                                                                    \
		struct nfs_entry_val v;                                      \
		if (!nfs_comm_ok() || !nfs_take((fid), &v))                  \
			return 0;                                            \
		return nfs_emit_dentry((fid), ret, &v, (fallback));          \
	}

/* -- 22 entry probes ---------------------------------------------- */

/* mkdir: dir is PARM2 (PARM1 is mnt_userns); child inode appears in the
 * dentry during the call, so read it at return. */
DEFINE_NFS_ENTRY(mkdir, FUNC_MKDIR,
	nfs_inode_ok((struct inode *)a2), 0,
	nfs_ino_of((struct inode *)a2), 0, 0, 0,
	(u64)(struct dentry *)a3, 0, 0, 0)
DEFINE_NFS_KRET_DENTRY(mkdir, FUNC_MKDIR, 0)

/* rmdir/unlink: target inode lives at entry; after success the dentry may be
 * negative/sillyrenamed, so never read it at return. */
DEFINE_NFS_ENTRY(rmdir, FUNC_RMDIR,
	nfs_dentry_ok((struct dentry *)a2), 0,
	nfs_ino_of(nfs_d_inode((struct dentry *)a2)),
	nfs_mode_of(nfs_d_inode((struct dentry *)a2)),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT(rmdir, FUNC_RMDIR)

DEFINE_NFS_ENTRY(unlink, FUNC_UNLINK,
	nfs_dentry_ok((struct dentry *)a2), 0,
	nfs_ino_of(nfs_d_inode((struct dentry *)a2)),
	nfs_mode_of(nfs_d_inode((struct dentry *)a2)),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT(unlink, FUNC_UNLINK)

/* rename: Ino = old parent, EntryIno = source inode, both stable at entry. */
DEFINE_NFS_ENTRY(rename, FUNC_RENAME,
	nfs_inode_ok((struct inode *)a2), 0,
	nfs_ino_of((struct inode *)a2),
	nfs_mode_of(nfs_d_inode((struct dentry *)a3)),
	0, 0, 0, 0, 0,
	nfs_ino_of(nfs_d_inode((struct dentry *)a3)))
DEFINE_NFS_KRET_INT(rename, FUNC_RENAME)

/* write/read: position/size are START-time values. */
DEFINE_NFS_ENTRY(file_write, FUNC_WRITE,
	nfs_iocb_ok((struct kiocb *)a1), 0,
	nfs_ino_of(BPF_CORE_READ((struct kiocb *)a1,
				 ki_filp, f_inode)),
	nfs_mode_of(BPF_CORE_READ((struct kiocb *)a1,
				  ki_filp, f_inode)),
	({ struct kiocb *io = (struct kiocb *)a1;
	   u64 pos = BPF_CORE_READ(io, ki_pos);
	   u64 sz = BPF_CORE_READ(io, ki_filp, f_inode, i_size);
	   if (BPF_CORE_READ(io, ki_filp, f_flags) & O_APPEND)
		   pos = sz;
	   pos; }),
	BPF_CORE_READ((struct kiocb *)a1,
		      ki_filp, f_inode, i_size),
	0, 0, 0, 0)
DEFINE_NFS_KRET_INT(file_write, FUNC_WRITE)

DEFINE_NFS_ENTRY(file_read, FUNC_READ,
	nfs_iocb_ok((struct kiocb *)a1), 0,
	nfs_ino_of(BPF_CORE_READ((struct kiocb *)a1,
				 ki_filp, f_inode)),
	nfs_mode_of(BPF_CORE_READ((struct kiocb *)a1,
				  ki_filp, f_inode)),
	BPF_CORE_READ((struct kiocb *)a1, ki_pos),
	BPF_CORE_READ((struct kiocb *)a1,
		      ki_filp, f_inode, i_size),
	0, 0, 0, 0)
DEFINE_NFS_KRET_INT(file_read, FUNC_READ)

/* positive-dentry open; O_TRUNC is still in filp->f_flags at entry. */
DEFINE_NFS_ENTRY_SYM(nfs4_file_open, file_open, FUNC_FILE_OPEN,
	nfs_inode_ok((struct inode *)a1), 0,
	nfs_ino_of((struct inode *)a1),
	nfs_mode_of((struct inode *)a1),
	0, 0, 0, 0,
	BPF_CORE_READ((struct file *)a2, f_flags), 0)
SEC("kretprobe/nfs4_file_open")
int BPF_KRETPROBE(nfs_file_open_ret, int ret)
{
	struct nfs_entry_val v;

	if (!nfs_comm_ok() || !nfs_take(FUNC_FILE_OPEN, &v))
		return 0;
	return nfs_emit_file_open(ret, &v);
}

DEFINE_NFS_ENTRY(opendir, FUNC_DIR_OPEN,
	nfs_inode_ok((struct inode *)a1), 0,
	nfs_ino_of((struct inode *)a1),
	nfs_mode_of((struct inode *)a1),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT(opendir, FUNC_DIR_OPEN)

/* getattr: path is PARM2 (PARM1 is mnt_userns). */
DEFINE_NFS_ENTRY(getattr, FUNC_GETATTR,
	nfs_path_ok((struct path *)a2), 0,
	nfs_ino_of(BPF_CORE_READ((struct path *)a2,
				 dentry, d_inode)),
	nfs_mode_of(BPF_CORE_READ((struct path *)a2,
				  dentry, d_inode)),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT(getattr, FUNC_GETATTR)

/* setattr: skip the VFS handle_truncate(ATTR_OPEN) duplicate. */
#define NFS_IA_OPEN(arg3)                                                    \
	(BPF_CORE_READ((struct iattr *)(arg3), ia_valid) &                    \
	 ATTR_OPEN)
DEFINE_NFS_ENTRY(setattr, FUNC_SETATTR,
	nfs_dentry_ok((struct dentry *)a2), NFS_IA_OPEN(a3),
	nfs_ino_of(nfs_d_inode((struct dentry *)a2)),
	nfs_mode_of(nfs_d_inode((struct dentry *)a2)),
	({ struct iattr *ia = (struct iattr *)a3;
	   u64 off = 0;
	   if (BPF_CORE_READ(ia, ia_valid) & ATTR_SIZE)
		   off = BPF_CORE_READ(ia, ia_size);
	   off; }),
	nfs_isize_of(nfs_d_inode((struct dentry *)a2)),
	0, 0,
	BPF_CORE_READ((struct iattr *)a3, ia_valid), 0)
DEFINE_NFS_KRET_INT(setattr, FUNC_SETATTR)

/* file fsync / release. */
DEFINE_NFS_ENTRY(file_fsync, FUNC_FSYNC,
	nfs_file_ok((struct file *)a1), 0,
	nfs_ino_of(BPF_CORE_READ((struct file *)a1,
				 f_inode)),
	nfs_mode_of(BPF_CORE_READ((struct file *)a1,
				  f_inode)),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT(file_fsync, FUNC_FSYNC)

DEFINE_NFS_ENTRY(file_release, FUNC_RELEASE,
	nfs_inode_ok((struct inode *)a1), 0,
	nfs_ino_of((struct inode *)a1),
	nfs_mode_of((struct inode *)a1),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT(file_release, FUNC_RELEASE)

/* lookup: skip the no-RPC early return; child inode is read at return from
 * the alias return value or the entry dentry. */
DEFINE_NFS_ENTRY(lookup, FUNC_LOOKUP,
	nfs_inode_ok((struct inode *)a1),
	((u64)a3 & (LOOKUP_EXCL | LOOKUP_RENAME_TARGET)) ||
		nfs_lookup_is_silly((struct dentry *)a2),
	nfs_ino_of((struct inode *)a1), 0, 0, 0,
	(u64)(struct dentry *)a2, 0, 0, 0)
SEC("kretprobe/nfs_lookup")
int BPF_KRETPROBE(nfs_lookup_ret, unsigned long fret)
{
	struct nfs_entry_val v;

	if (!nfs_comm_ok() || !nfs_take(FUNC_LOOKUP, &v))
		return 0;
	return nfs_emit_lookup(fret, &v);
}

/* readdir. */
DEFINE_NFS_ENTRY(readdir, FUNC_ITERATE,
	nfs_file_ok((struct file *)a1), 0,
	nfs_ino_of(BPF_CORE_READ((struct file *)a1,
				 f_inode)),
	nfs_mode_of(BPF_CORE_READ((struct file *)a1,
				  f_inode)),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT(readdir, FUNC_ITERATE)

/* link: source is PARM1; Ino=source, no entry inode. */
DEFINE_NFS_ENTRY(link, FUNC_LINK,
	nfs_dentry_ok((struct dentry *)a1), 0,
	nfs_ino_of(nfs_d_inode((struct dentry *)a1)),
	nfs_mode_of(nfs_d_inode((struct dentry *)a1)),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT(link, FUNC_LINK)

/* symlink: dir is PARM2; new symlink inode appears in the dentry at return. */
DEFINE_NFS_ENTRY(symlink, FUNC_SYMLINK,
	nfs_inode_ok((struct inode *)a2), 0,
	nfs_ino_of((struct inode *)a2), 0, 0, 0,
	(u64)(struct dentry *)a3, 0, 0, 0)
DEFINE_NFS_KRET_DENTRY(symlink, FUNC_SYMLINK, 1)

/* get_link: inode is PARM2; return is a kernel pointer. */
DEFINE_NFS_ENTRY(get_link, FUNC_READLINK,
	nfs_inode_ok((struct inode *)a2), 0,
	nfs_ino_of((struct inode *)a2),
	nfs_mode_of((struct inode *)a2),
	0, 0, 0, 0, 0, 0)
SEC("kretprobe/nfs_get_link")
int BPF_KRETPROBE(nfs_get_link_ret, unsigned long fret)
{
	struct nfs_entry_val v;

	if (!nfs_comm_ok() || !nfs_take(FUNC_READLINK, &v))
		return 0;
	return nfs_emit_getlink(fret, &v);
}

/* xattr get: inode is PARM3; key is already the user.* suffix. */
DEFINE_NFS_ENTRY_SYM(nfs4_xattr_get_nfs4_user, xattr_get_nfs4_user,
	FUNC_GETXATTR,
	nfs_inode_ok((struct inode *)a3), 0,
	nfs_ino_of((struct inode *)a3),
	nfs_mode_of((struct inode *)a3),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT_SYM(nfs4_xattr_get_nfs4_user, xattr_get_nfs4_user,
	FUNC_GETXATTR)

/* xattr set: inode is PARM4; buf==NULL is removexattr (not in the 22 calls). */
DEFINE_NFS_ENTRY_SYM(nfs4_xattr_set_nfs4_user, xattr_set_nfs4_user,
	FUNC_SETXATTR,
	nfs_inode_ok((struct inode *)a4),
	a6 == 0,
	nfs_ino_of((struct inode *)a4),
	nfs_mode_of((struct inode *)a4),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT_SYM(nfs4_xattr_set_nfs4_user, xattr_set_nfs4_user,
	FUNC_SETXATTR)

/* atomic_open: dir PARM1, dentry PARM2, file PARM3, flags PARM4. */
DEFINE_NFS_ENTRY(atomic_open, FUNC_CREATE,
	nfs_inode_ok((struct inode *)a1), 0,
	nfs_ino_of((struct inode *)a1), 0, 0, 0,
	(u64)(struct dentry *)a2,
	(u64)(struct file *)a3,
	a4, 0)
SEC("kretprobe/nfs_atomic_open")
int BPF_KRETPROBE(nfs_atomic_open_ret, int ret)
{
	struct nfs_entry_val v;

	if (!nfs_comm_ok() || !nfs_take(FUNC_CREATE, &v))
		return 0;
	return nfs_emit_atomic_open(ret, &v);
}

/* Directory fsync.  nfs_fsync_dir is a dummy (always returns 0), so emit at
 * entry without touching entry_state.  This avoids taking the hash-map
 * bucket lock from vfs_fsync_range's IRQ-disabled context, which trips
 * lockdep's htab lock-class check. */
SEC("kprobe/nfs_fsync_dir")
int BPF_KPROBE(nfs_fsync_dir_entry)
{
	u64 a1 = PT_REGS_PARM1(ctx);
	struct file *file;
	struct inode *inode;
	struct nfs_trace_event *e;

	if (!nfs_comm_ok())
		return 0;
	file = (struct file *)a1;
	if (!nfs_file_ok(file))
		return 0;

	inode = BPF_CORE_READ(file, f_inode);
	e = nfs_reserve(FUNC_FSYNC, 0);
	if (!e)
		return 0;
	e->ino = nfs_ino_of(inode);
	e->i_mode = nfs_mode_of(inode);
	e->entry_ts = e->timestamp;
	bpf_ringbuf_submit(e, 0);
	return 0;
}

DEFINE_NFS_ENTRY(closedir, FUNC_RELEASE,
	nfs_inode_ok((struct inode *)a1), 0,
	nfs_ino_of((struct inode *)a1),
	nfs_mode_of((struct inode *)a1),
	0, 0, 0, 0, 0, 0)
DEFINE_NFS_KRET_INT(closedir, FUNC_RELEASE)

char LICENSE[] SEC("license") = "GPL";
