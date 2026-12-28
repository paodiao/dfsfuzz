// SPDX-License-Identifier: GPL-2.0
/*
 * dfs_runtime.cc — per-DFS executor hook tables (B2: trace hooks only).
 */

#include "dfs_runtime.h"

#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

#include "glusterfs_trace.h"
#include "hmdfs_trace.h"
#include "nfs_trace.h"
#include "orangefs_trace.h"

#define GLUSTERFS_FUSE_SO \
	"/usr/local/lib/glusterfs/11dev/xlator/mount/fuse.so"
#define GLUSTERFS_CLIENT_ROOT "/root/glusterfs-client/eifuzz_root"
#define GLUSTERFS_SERVER_ROOT "/root"
#define GLUSTERFS_RESTORE_BASELINE "/home/baseline/glusterfs/"
#define GLUSTERFS_RESTORE_TARGET GLUSTERFS_CLIENT_ROOT "/"

#define ORANGEFS_PVFS2FUSE_BIN "/opt/orangefs/bin/pvfs2fuse"
#define ORANGEFS_UCOV_SO "/usr/local/lib/libucov.so"
#define ORANGEFS_LIBFUSE_SO "/lib/x86_64-linux-gnu/libfuse.so.2"
#define ORANGEFS_MOUNT_ROOT "/root/orangefs-client"
#define ORANGEFS_CLIENT_ROOT ORANGEFS_MOUNT_ROOT "/eifuzz_root"
#define ORANGEFS_SERVER_ROOT "/root"
#define ORANGEFS_STORAGE_DIR "/opt/orangefs/storage"
#define ORANGEFS_STORAGE_BASELINE "/var/lib/orangefs-storage-baseline"

/* Shared runtime command runner: executor.cc's run_restore_cmd() is
 * file-static and must not leak into this table. */
static int run_runtime_cmd(const char *tag, const char *cmd)
{
	FILE *f = popen(cmd, "r");
	if (!f) {
		fprintf(stderr, "%s: popen failed: %s\n", tag, cmd);
		return -1;
	}
	char buf[1024];
	while (fgets(buf, sizeof(buf), f))
		fputs(buf, stderr);
	int status = pclose(f);
	if (status == -1 || !WIFEXITED(status)) {
		fprintf(stderr, "%s: command failed: %s\n", tag, cmd);
		return -1;
	}
	return WEXITSTATUS(status);
}

/* ── HMDFS ─────────────────────────────────────────────────────── */

static bool hmdfs_trace_enabled(bool is_client)
{
	(void)is_client;
	return true;
}

static bool hmdfs_init_trace(bool is_client, const char *trace_root)
{
	(void)is_client;
	(void)trace_root;
	init_hmdfs_trace();
	return true;
}

static void hmdfs_start_trace(void)
{
	start_hmdfs_trace();
}

static void hmdfs_stop_trace(void)
{
	stop_collect_hmdfs_trace();
}

/* ── GlusterFS ─────────────────────────────────────────────────── */

static bool glusterfs_trace_enabled(bool is_client)
{
	/* Both roles emit output: client events, or a count=0 server header. */
	(void)is_client;
	return true;
}

static bool glusterfs_init_trace(bool is_client, const char *trace_root)
{
	return init_glusterfs_trace(GLUSTERFS_FUSE_SO, trace_root,
				    is_client ? 1 : 0) != 0;
}

static void glusterfs_start_trace(void)
{
	start_glusterfs_trace();
}

static void glusterfs_stop_trace(void)
{
	stop_collect_glusterfs_trace();
}

static const char *glusterfs_client_cwd(void)
{
	return GLUSTERFS_CLIENT_ROOT;
}

static const char *glusterfs_server_cwd(void)
{
	return GLUSTERFS_SERVER_ROOT;
}

static const char *glusterfs_metadata_root(bool is_client)
{
	return is_client ? GLUSTERFS_CLIENT_ROOT : GLUSTERFS_SERVER_ROOT;
}

static bool glusterfs_needs_restore_barrier(void)
{
	return true;
}

/* The reset client rebuilds the fixed test root from the baseline; every
 * other client only participates in the barrier.  Clients leave the test
 * root first so the reset client can unlink it even if another client still
 * had it as its cwd. */
static bool glusterfs_restore_initial(const DfsRestoreContext *ctx)
{
	if (!ctx || ctx->is_restarting || !ctx->is_client)
		return true;
	if (chdir(GLUSTERFS_SERVER_ROOT) != 0) {
		fprintf(stderr,
			"glusterfs restore: chdir %s failed: %s\n",
			GLUSTERFS_SERVER_ROOT, strerror(errno));
		return false;
	}
	if (!ctx->is_reset_client)
		return true;

	fprintf(stderr, "glusterfs restore: rebuild %s\n",
		GLUSTERFS_CLIENT_ROOT);
	sync();
	char cmd[1024];
	snprintf(cmd, sizeof(cmd), "rm -rf %s", GLUSTERFS_CLIENT_ROOT);
	if (system(cmd) != 0) {
		fprintf(stderr, "glusterfs restore: rm failed: %s\n", cmd);
		return false;
	}
	snprintf(cmd, sizeof(cmd),
		 "timeout 75s rsync -a --numeric-ids --delete "
		 "--one-file-system --checksum %s %s",
		 GLUSTERFS_RESTORE_BASELINE, GLUSTERFS_RESTORE_TARGET);
	if (system(cmd) != 0) {
		fprintf(stderr, "glusterfs restore: rsync failed: %s\n", cmd);
		return false;
	}
	sync();
	return true;
}

/* ── NFS ───────────────────────────────────────────────────────── */

#define NFS_SERVER_ROOT "/root/nfs-server"
#define NFS_SERVER_TEST_ROOT NFS_SERVER_ROOT "/eifuzz_root"
#define NFS_CLIENT_ROOT "/root/nfs-client"
#define NFS_CLIENT_TEST_ROOT NFS_CLIENT_ROOT "/eifuzz_root"
#define NFS_RESTORE_BASELINE "/home/baseline/nfs/"

static int nfs_run_cmd(const char *cmd)
{
	return run_runtime_cmd("nfs runtime", cmd);
}

static bool nfs_trace_enabled(bool is_client)
{
	/* Clients emit events; the server writes an empty trace header only. */
	(void)is_client;
	return true;
}

static bool nfs_init_trace(bool is_client, const char *trace_root)
{
	return init_nfs_trace(is_client ? 1 : 0, trace_root) != 0;
}

static void nfs_start_trace(void)
{
	start_nfs_trace();
}

static void nfs_stop_trace(void)
{
	stop_collect_nfs_trace();
}

static const char *nfs_client_cwd(void)
{
	return NFS_CLIENT_TEST_ROOT;
}

static const char *nfs_server_cwd(void)
{
	return "/root";
}

static const char *nfs_metadata_root(bool is_client)
{
	return is_client ? NFS_CLIENT_TEST_ROOT : NFS_SERVER_TEST_ROOT;
}

static bool nfs_needs_restore_barrier(void)
{
	return true;
}

/* The server is the only restorer: it owns the export root and writes the
 * baseline locally, so no client mount health or NFS round-trip is involved.
 * Clients only leave the mount (chdir /root) before the start barrier. */
static bool nfs_restore_initial(const DfsRestoreContext *ctx)
{
	if (!ctx || ctx->is_restarting)
		return true;
	if (chdir("/root") != 0) {
		fprintf(stderr, "nfs restore: chdir /root failed: %s\n",
			strerror(errno));
		return false;
	}
	if (ctx->is_client)
		return true;

	sync();
	char cmd[1024];
	snprintf(cmd, sizeof(cmd), "rm -rf %s", NFS_SERVER_TEST_ROOT);
	if (nfs_run_cmd(cmd) != 0)
		return false;
	snprintf(cmd, sizeof(cmd), "mkdir -p %s", NFS_SERVER_TEST_ROOT);
	if (nfs_run_cmd(cmd) != 0)
		return false;
	snprintf(cmd, sizeof(cmd),
		 "timeout 60s rsync -a --numeric-ids --delete "
		 "--one-file-system --checksum %s %s/",
		 NFS_RESTORE_BASELINE, NFS_SERVER_TEST_ROOT);
	if (nfs_run_cmd(cmd) != 0)
		return false;
	sync();
	return true;
}

/* Called after restore_finish_barrier(), before the per-round chdir into the
 * client test root.  Re-mounting clears the client d/cache and attribute cache
 * so the next round observes the server's freshly rebuilt tree. */
static bool nfs_post_restore(const DfsRestoreContext *ctx)
{
	if (!ctx || !ctx->is_client)
		return true;
	char cmd[4096];
	snprintf(cmd, sizeof(cmd),
		 "timeout 30s bash /root/nfs-remount.sh %s %s %llu",
		 ctx->init_ip, ctx->setup_params,
		 (unsigned long long)ctx->index);
	return nfs_run_cmd(cmd) == 0;
}

/* ── OrangeFS ──────────────────────────────────────────────────── */

static bool orangefs_trace_enabled(bool is_client)
{
	/* Both roles emit output: client events, or a count=0 server header. */
	(void)is_client;
	return true;
}

static bool orangefs_init_trace(bool is_client, const char *trace_root)
{
	return init_orangefs_trace(ORANGEFS_PVFS2FUSE_BIN, ORANGEFS_UCOV_SO,
				   ORANGEFS_LIBFUSE_SO, trace_root,
				   is_client ? 1 : 0) != 0;
}

static void orangefs_start_trace(void)
{
	start_orangefs_trace();
}

static void orangefs_stop_trace(void)
{
	stop_collect_orangefs_trace();
}

static const char *orangefs_client_cwd(void)
{
	return ORANGEFS_CLIENT_ROOT;
}

static const char *orangefs_server_cwd(void)
{
	return ORANGEFS_SERVER_ROOT;
}

static const char *orangefs_metadata_root(bool is_client)
{
	return is_client ? ORANGEFS_CLIENT_ROOT : ORANGEFS_SERVER_ROOT;
}

static bool orangefs_needs_restore_barrier(void)
{
	return true;
}

/* Phase 1 (before mid-restore barrier): clients leave the mount, unmount
 * /root/orangefs-client, and stop pvfs2fuse so servers can restore Trove
 * storage offline without open client connections. */
static bool orangefs_prepare_restore(const DfsRestoreContext *ctx)
{
	if (!ctx || ctx->is_restarting || !ctx->is_client)
		return true;
	if (chdir(ORANGEFS_SERVER_ROOT) != 0) {
		fprintf(stderr,
			"orangefs prepare restore: chdir %s failed: %s\n",
			ORANGEFS_SERVER_ROOT, strerror(errno));
		return false;
	}
	char cmd[1024];
	snprintf(cmd, sizeof(cmd),
		 "timeout 5s umount %s 2>/dev/null "
		 "|| timeout 5s umount -f %s 2>/dev/null "
		 "|| umount -l %s 2>/dev/null || true; "
		 "pkill -x pvfs2fuse 2>/dev/null || true; "
		 "for _w in $(seq 1 25); do pgrep -x pvfs2fuse >/dev/null 2>&1 || break; sleep 0.2; done; "
		 "pkill -9 -x pvfs2fuse 2>/dev/null || true; "
		 "for _w in $(seq 1 10); do pgrep -x pvfs2fuse >/dev/null 2>&1 || break; sleep 0.1; done; "
		 "umount -l %s 2>/dev/null || true; "
		 "! mountpoint -q %s && ! pgrep -x pvfs2fuse >/dev/null 2>&1",
		 ORANGEFS_MOUNT_ROOT, ORANGEFS_MOUNT_ROOT, ORANGEFS_MOUNT_ROOT,
		 ORANGEFS_MOUNT_ROOT, ORANGEFS_MOUNT_ROOT);
	if (run_runtime_cmd("orangefs prepare", cmd) != 0) {
		fprintf(stderr,
			"orangefs prepare restore: failed to unmount/stop pvfs2fuse\n");
		return false;
	}
	return true;
}

/* Phase 2 (after all clients unmounted, before finish barrier): each server
 * stops its local pvfs2-server, restores /opt/orangefs/storage locally from
 * /var/lib/orangefs-storage-baseline, resets server ucov shmid pool, and
 * restarts pvfs2-server. */
static bool orangefs_restore_initial(const DfsRestoreContext *ctx)
{
	if (!ctx || ctx->is_restarting || ctx->is_client)
		return true;
	if (chdir(ORANGEFS_SERVER_ROOT) != 0) {
		fprintf(stderr,
			"orangefs restore: chdir %s failed: %s\n",
			ORANGEFS_SERVER_ROOT, strerror(errno));
		return false;
	}

	fprintf(stderr, "orangefs restore: server %llu restoring Trove storage\n",
		(unsigned long long)ctx->index);
	char cmd[4096];
	snprintf(cmd, sizeof(cmd),
		 "pkill -x pvfs2-server 2>/dev/null || true; "
		 "for _w in $(seq 1 25); do pgrep -x pvfs2-server >/dev/null 2>&1 || break; sleep 0.2; done; "
		 "pkill -9 -x pvfs2-server 2>/dev/null || true; "
		 "for _w in $(seq 1 10); do pgrep -x pvfs2-server >/dev/null 2>&1 || break; sleep 0.1; done; "
		 "! pgrep -x pvfs2-server >/dev/null 2>&1");
	if (run_runtime_cmd("orangefs restore", cmd) != 0) {
		fprintf(stderr, "orangefs restore: failed to stop pvfs2-server\n");
		return false;
	}

	/* Restore Trove storage with cp --sparse=always rather than rsync -a:
	 * OrangeFS compiled with --with-db-backend=lmdb creates 512 MiB sparse
	 * data.mdb files; rsync -a without --sparse materializes multi-GiB
	 * zero blocks and can skip same-second in-place DB edits. */
	snprintf(cmd, sizeof(cmd),
		 "test -d %s/meta && test -d %s/data "
		 "&& mkdir -p %s && find %s -mindepth 1 -delete "
		 "&& timeout 60s cp -a --sparse=always %s/. %s/ && sync",
		 ORANGEFS_STORAGE_BASELINE, ORANGEFS_STORAGE_BASELINE,
		 ORANGEFS_STORAGE_DIR, ORANGEFS_STORAGE_DIR,
		 ORANGEFS_STORAGE_BASELINE, ORANGEFS_STORAGE_DIR);
	if (run_runtime_cmd("orangefs restore", cmd) != 0) {
		fprintf(stderr,
			"orangefs restore: local storage copy failed: %s\n",
			cmd);
		return false;
	}

	if (ctx->reinit_srv_cov)
		ctx->reinit_srv_cov();

	snprintf(cmd, sizeof(cmd),
		 "timeout 30s bash /root/orangefs-node-up.sh %s %s %llu",
		 ctx->init_ip, ctx->setup_params,
		 (unsigned long long)ctx->index);
	if (run_runtime_cmd("orangefs restore", cmd) != 0) {
		fprintf(stderr,
			"orangefs restore: server restart failed: %s\n", cmd);
		return false;
	}
	return true;
}

/* Phase 3 (after finish barrier confirmed all servers are listening): clients
 * refill FIFONAME3 with their saved shmids, remount pvfs2fuse with zero-cache
 * options, and verify the seeded test root is visible. */
static bool orangefs_post_restore(const DfsRestoreContext *ctx)
{
	if (!ctx || ctx->is_restarting || !ctx->is_client)
		return true;
	if (ctx->reinit_clt_cov && !ctx->reinit_clt_cov()) {
		fprintf(stderr,
			"orangefs post-restore: client ucov FIFO reinit failed\n");
		return false;
	}

	char cmd[4096];
	snprintf(cmd, sizeof(cmd),
		 "timeout 30s bash /root/orangefs-node-up.sh %s %s %llu",
		 ctx->init_ip, ctx->setup_params,
		 (unsigned long long)ctx->index);
	if (run_runtime_cmd("orangefs post-restore", cmd) != 0) {
		fprintf(stderr,
			"orangefs post-restore: client remount failed: %s\n",
			cmd);
		return false;
	}
	struct stat st;
	if (stat(ORANGEFS_CLIENT_ROOT, &st) != 0 || !S_ISDIR(st.st_mode)) {
		fprintf(stderr,
			"orangefs post-restore: %s missing after remount: %s\n",
			ORANGEFS_CLIENT_ROOT, strerror(errno));
		return false;
	}
	return true;
}

/* Field order mirrors struct DfsRuntimeOps.  HMDFS keeps the legacy
 * executor paths; GlusterFS fills the D-phase runtime hooks. */
static const DfsRuntimeOps hmdfs_runtime = {
	"hmdfs",                    /* name */
	hmdfs_trace_enabled,        /* trace_enabled_for */
	hmdfs_init_trace,           /* init_trace */
	hmdfs_start_trace,          /* start_trace */
	hmdfs_stop_trace,           /* stop_trace */
	nullptr,                    /* prepare_restore */
	nullptr,                    /* restore_initial */
	nullptr,                    /* needs_startup_barrier */
	nullptr,                    /* needs_restore_barrier */
	nullptr,                    /* post_restore */
	nullptr,                    /* client_cwd */
	nullptr,                    /* server_cwd */
	nullptr,                    /* metadata_root */
	nullptr,                    /* client_metadata_enabled */
	nullptr,                    /* server_metadata_enabled */
	nullptr,                    /* config_command */
	nullptr,                    /* node_up_command */
	nullptr,                    /* node_down_command */
};

static const DfsRuntimeOps glusterfs_runtime = {
	"glusterfs",                /* name */
	glusterfs_trace_enabled,    /* trace_enabled_for */
	glusterfs_init_trace,       /* init_trace */
	glusterfs_start_trace,      /* start_trace */
	glusterfs_stop_trace,       /* stop_trace */
	nullptr,                    /* prepare_restore */
	glusterfs_restore_initial,  /* restore_initial */
	nullptr,                    /* needs_startup_barrier */
	glusterfs_needs_restore_barrier, /* needs_restore_barrier */
	nullptr,                    /* post_restore */
	glusterfs_client_cwd,       /* client_cwd */
	glusterfs_server_cwd,       /* server_cwd */
	glusterfs_metadata_root,    /* metadata_root */
	nullptr,                    /* client_metadata_enabled */
	nullptr,                    /* server_metadata_enabled */
	nullptr,                    /* config_command */
	nullptr,                    /* node_up_command */
	nullptr,                    /* node_down_command */
};

static const DfsRuntimeOps nfs_runtime = {
	"nfs",                      /* name */
	nfs_trace_enabled,          /* trace_enabled_for */
	nfs_init_trace,             /* init_trace */
	nfs_start_trace,            /* start_trace */
	nfs_stop_trace,             /* stop_trace */
	nullptr,                    /* prepare_restore */
	nfs_restore_initial,        /* restore_initial */
	nullptr,                    /* needs_startup_barrier */
	nfs_needs_restore_barrier,  /* needs_restore_barrier */
	nfs_post_restore,           /* post_restore */
	nfs_client_cwd,             /* client_cwd */
	nfs_server_cwd,             /* server_cwd */
	nfs_metadata_root,          /* metadata_root */
	nullptr,                    /* client_metadata_enabled */
	nullptr,                    /* server_metadata_enabled */
	nullptr,                    /* config_command */
	nullptr,                    /* node_up_command */
	nullptr,                    /* node_down_command */
};

static const DfsRuntimeOps orangefs_runtime = {
	"orangefs",                 /* name */
	orangefs_trace_enabled,     /* trace_enabled_for */
	orangefs_init_trace,        /* init_trace */
	orangefs_start_trace,       /* start_trace */
	orangefs_stop_trace,        /* stop_trace */
	orangefs_prepare_restore,   /* prepare_restore */
	orangefs_restore_initial,   /* restore_initial */
	nullptr,                    /* needs_startup_barrier */
	orangefs_needs_restore_barrier, /* needs_restore_barrier */
	orangefs_post_restore,      /* post_restore */
	orangefs_client_cwd,        /* client_cwd */
	orangefs_server_cwd,        /* server_cwd */
	orangefs_metadata_root,     /* metadata_root */
	nullptr,                    /* client_metadata_enabled */
	nullptr,                    /* server_metadata_enabled */
	nullptr,                    /* config_command */
	nullptr,                    /* node_up_command */
	nullptr,                    /* node_down_command */
};

static const DfsRuntimeOps *const runtime_ops[] = {
	&hmdfs_runtime,
	&glusterfs_runtime,
	&nfs_runtime,
	&orangefs_runtime,
};

const DfsRuntimeOps *dfs_runtime_ops(const char *dfs_name)
{
	if (!dfs_name)
		return nullptr;
	for (const DfsRuntimeOps *rt : runtime_ops) {
		if (!strcmp(rt->name, dfs_name))
			return rt;
	}
	return nullptr;
}
