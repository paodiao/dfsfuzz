// SPDX-License-Identifier: GPL-2.0
/*
 * orangefs_trace.h — OrangeFS pvfs2fuse uprobe trace wire events.
 *
 * The final wire event is a fixed 1228-byte record identical in binary layout
 * to glusterfs_trace_event so the Go IPC parser (parseGlusterfsTraceEvents)
 * and DAG pipeline consume both FUSE-uprobe DFSes through the same contract.
 *
 * This header is shared by the BPF program, horcrux-trace-ofs, and the
 * executor userspace code, so it uses plain C integer types and no libc
 * headers.
 */

#ifndef ORANGEFS_TRACE_H
#define ORANGEFS_TRACE_H

#define ORANGEFS_TRACE_PATH_MAX 512
#define ORANGEFS_TRACE_XATTR_MAX 128
#define MAX_ORANGEFS_TRACE_EVENTS 8192

#define ORANGEFS_TRACE_RAW_EVENT_SIZE 1096
#define ORANGEFS_TRACE_EVENT_SIZE 1228

/* func_id constants — keep in sync with dag.go Func* and dag_baseline. */
enum orangefs_func_id {
	OFS_FUNC_MKDIR = 0,
	OFS_FUNC_CREATE = 1,
	OFS_FUNC_RMDIR = 2,
	OFS_FUNC_UNLINK = 3,
	OFS_FUNC_RENAME = 4,
	OFS_FUNC_WRITE = 5,
	OFS_FUNC_READ = 6,
	OFS_FUNC_FILE_OPEN = 7,
	OFS_FUNC_DIR_OPEN = 8,
	OFS_FUNC_GETATTR = 9,
	OFS_FUNC_SETATTR = 10,
	OFS_FUNC_FSYNC = 11,
	OFS_FUNC_RELEASE = 12,
	OFS_FUNC_LOOKUP = 13,
	OFS_FUNC_ITERATE = 14,
	OFS_FUNC_LINK = 16,
	OFS_FUNC_SYMLINK = 17,
	OFS_FUNC_READLINK = 18,
	OFS_FUNC_GETXATTR = 19,
	OFS_FUNC_SETXATTR = 20,
	OFS_FUNC_COUNT = 21,
};

/* Raw event emitted by the single BPF ringbuf on pvfs_fuse_* return.
 * pvfs2fuse runs single-threaded (-s) with direct_io and synchronous
 * pvfs_fuse_* callbacks, so one entry->return map plus one ringbuf suffices. */
struct __attribute__((packed)) orangefs_raw_event {
	unsigned long long ts;        /* 0:   uretprobe ktime_ns */
	unsigned long long entry_ts;  /* 8:   uprobe entry ktime_ns */
	unsigned long long stbuf_ptr; /* 16:  internal scratch for getattr */
	unsigned long long off;       /* 24:  read/write/readdir off; truncate size */
	unsigned long long size;      /* 32:  read/write requested bytes */
	unsigned int func_id;         /* 40:  enum orangefs_func_id */
	int ret;                      /* 44:  pvfs_fuse_* return value */
	unsigned int mode;            /* 48:  S_IFMT (0 if unknown) */
	unsigned int pid;             /* 52:  caller PID from __ucov_start */
	unsigned int gpid;            /* 56:  pvfs2fuse daemon TGID */
	unsigned int path_len;        /* 60 */
	unsigned int path2_len;       /* 64 */
	unsigned int truncated;       /* 68:  bit0 path, bit1 path2 */
	char path[ORANGEFS_TRACE_PATH_MAX];  /* 72 */
	char path2[ORANGEFS_TRACE_PATH_MAX]; /* 584 */
};

/* Final 1228-byte wire event written to the executor output stream.
 * Binary-identical to glusterfs_trace_event. */
struct __attribute__((packed)) orangefs_trace_event {
	unsigned long long timestamp;      /* 0:  uretprobe global time */
	unsigned long long entry_ts;       /* 8:  uprobe entry global time */
	unsigned int func_id;              /* 16 */
	int ret;                           /* 20: 0/>0 success, <0 -errno */
	unsigned long long nodeid;         /* 24: 0 (pvfs2fuse uses paths) */
	unsigned long long unique;         /* 32: monotonic event seq */
	unsigned long long off;            /* 40: read/write/readdir off; truncate new size */
	unsigned long long size;           /* 48: read/write length; truncate 0 */
	unsigned int mode;                 /* 56: S_IFMT */
	unsigned int path_len;             /* 60 */
	unsigned int path2_len;            /* 64 */
	unsigned int xattr_name_len;       /* 68: 0 (pvfs2fuse has no xattr) */
	unsigned int truncated;            /* 72: bit0 path, bit1 path2 */
	char path[ORANGEFS_TRACE_PATH_MAX];         /* 76 */
	char path2[ORANGEFS_TRACE_PATH_MAX];        /* 588 */
	char xattr_name[ORANGEFS_TRACE_XATTR_MAX];  /* 1100 */
};

#ifdef __cplusplus
static_assert(sizeof(struct orangefs_raw_event) == ORANGEFS_TRACE_RAW_EVENT_SIZE,
              "orangefs_raw_event wire size must be 1096");
static_assert(sizeof(struct orangefs_trace_event) == ORANGEFS_TRACE_EVENT_SIZE,
              "orangefs_trace_event wire size must be 1228");
#else
_Static_assert(sizeof(struct orangefs_raw_event) == ORANGEFS_TRACE_RAW_EVENT_SIZE,
               "orangefs_raw_event wire size must be 1096");
_Static_assert(sizeof(struct orangefs_trace_event) == ORANGEFS_TRACE_EVENT_SIZE,
               "orangefs_trace_event wire size must be 1228");
#endif

/* attach=0 means "server executor": emit only the empty trace header.
 * Returns 0 when a client attach cannot be initialized. */
int init_orangefs_trace(const char *pvfs2fuse_bin, const char *ucov_so,
			const char *libfuse_so, const char *trace_root,
			int attach);
void start_orangefs_trace(void);
void stop_collect_orangefs_trace(void);

#endif /* ORANGEFS_TRACE_H */
