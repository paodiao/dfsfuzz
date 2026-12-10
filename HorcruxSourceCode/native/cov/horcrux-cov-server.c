// SPDX-License-Identifier: GPL-2.0
/*
 * horcrux-cov-server — NFS server remote KCOV collector.
 *
 * The nfsd kernel hooks (nfssvc.c) call kcov_remote_start_common(0x30 + i)
 * around svc_process().  This process owns the matching remote KCOV fds,
 * enables them for one fuzzing round, and dumps the per-handle PCs as JSONL.
 */

#include <errno.h>
#include <fcntl.h>
#include <linux/ioctl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#define KCOV_PATH "/sys/kernel/debug/kcov"
#define KCOV_INIT_TRACE _IOR('c', 1, unsigned long)
#define KCOV_DISABLE _IO('c', 101)
#define KCOV_REMOTE_ENABLE _IOW('c', 102, struct kcov_remote_arg)
#define KCOV_TRACE_PC 0
#define KCOV_SUBSYSTEM_COMMON (0x00ull << 56)
#define KCOV_HANDLE_BASE 0x30
#define KCOV_HANDLES 100
#define KCOV_AREA_SIZE (256 << 10)

struct kcov_remote_arg {
	uint32_t trace_mode;
	uint32_t area_size;
	uint32_t num_handles;
	uint32_t pad;
	uint64_t common_handle;
	uint64_t handles[0];
};

_Static_assert(sizeof(struct kcov_remote_arg) == 24,
	       "kcov_remote_arg must match kernel UAPI");
_Static_assert(KCOV_REMOTE_ENABLE == 0x40186366,
	       "KCOV_REMOTE_ENABLE size mismatch");

struct remote_fd {
	int fd;
	uint64_t *area;
};

static volatile sig_atomic_t stopping;

static void on_signal(int sig)
{
	(void)sig;
	stopping = 1;
}

static int enable_one(struct remote_fd *rf, int idx)
{
	int fd = open(KCOV_PATH, O_RDWR | O_CLOEXEC);
	if (fd < 0)
		return -1;
	if (ioctl(fd, KCOV_INIT_TRACE, (unsigned long)KCOV_AREA_SIZE) < 0) {
		close(fd);
		return -1;
	}
	uint64_t *area = mmap(NULL,
			      (size_t)KCOV_AREA_SIZE * sizeof(uint64_t),
			      PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (area == MAP_FAILED) {
		close(fd);
		return -1;
	}
	struct kcov_remote_arg arg;
	memset(&arg, 0, sizeof(arg));
	arg.trace_mode = KCOV_TRACE_PC;
	arg.area_size = KCOV_AREA_SIZE;
	arg.num_handles = 0;
	arg.common_handle = KCOV_SUBSYSTEM_COMMON | (KCOV_HANDLE_BASE + idx);
	if (ioctl(fd, KCOV_REMOTE_ENABLE, &arg) < 0) {
		munmap(area, (size_t)KCOV_AREA_SIZE * sizeof(uint64_t));
		close(fd);
		return -1;
	}
	rf->fd = fd;
	rf->area = area;
	rf->area[0] = 0;
	return 0;
}

static void dump_one(FILE *out, struct remote_fd *rf, int idx)
{
	const uint64_t max_pcs = KCOV_AREA_SIZE - 1;
	uint64_t count = rf->area ? rf->area[0] : 0;
	int truncated = count >= max_pcs;
	if (count > max_pcs)
		count = max_pcs;
	fprintf(out, "{\"round_id\":0,\"client\":-1,\"source\":\"kcov-server\","
		"\"handle\":%d,\"truncated\":%s,\"pcs\":[",
		KCOV_HANDLE_BASE + idx, truncated ? "true" : "false");
	for (uint64_t i = 0; i < count; i++)
		fprintf(out, "%s%llu", i ? "," : "",
			(unsigned long long)rf->area[i + 1]);
	fprintf(out, "]}\n");
}

static int write_ready_status(const char *path, int ready, int enabled)
{
	char tmp[4096];
	if (!path || !*path)
		return 0;
	if (snprintf(tmp, sizeof(tmp), "%s.tmp", path) >= (int)sizeof(tmp))
		return -1;
	FILE *f = fopen(tmp, "w");
	if (!f)
		return -1;
	int ok = fprintf(f,
		"{\"ready\":%s,\"enabled_handles\":%d}\n",
		ready ? "true" : "false", enabled) > 0;
	if (fclose(f) != 0)
		ok = 0;
	if (!ok) {
		unlink(tmp);
		return -1;
	}
	if (rename(tmp, path) != 0) {
		unlink(tmp);
		return -1;
	}
	return 0;
}

int main(int argc, char **argv)
{
	const char *out_path = NULL;
	const char *ready_path = NULL;
	for (int i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "--out") && i + 1 < argc)
			out_path = argv[++i];
		else if (!strcmp(argv[i], "--ready") && i + 1 < argc)
			ready_path = argv[++i];
	}
	if (!out_path) {
		fprintf(stderr,
			"usage: horcrux-cov-server --out <server.kcov.jsonl> "
			"[--ready <path>]\n");
		return 2;
	}
	FILE *out = fopen(out_path, "w");
	if (!out) {
		fprintf(stderr, "horcrux-cov-server: %s: %s\n", out_path,
			strerror(errno));
		return 1;
	}
	struct remote_fd fds[KCOV_HANDLES];
	memset(fds, 0, sizeof(fds));
	int enabled = 0;
	for (int i = 0; i < KCOV_HANDLES; i++) {
		if (enable_one(&fds[i], i) < 0) {
			fprintf(stderr, "horcrux-cov-server: enable %d failed: %s\n",
				i, strerror(errno));
			break;
		}
		enabled++;
	}
	if (!enabled) {
		fprintf(stderr, "horcrux-cov-server: no KCOV handles enabled\n");
		write_ready_status(ready_path, 0, 0);
		fclose(out);
		return 1;
	}
	if (write_ready_status(ready_path, 1, enabled) != 0)
		fprintf(stderr, "horcrux-cov-server: ready file write failed\n");
	signal(SIGINT, on_signal);
	signal(SIGTERM, on_signal);
	while (!stopping)
		pause();
	for (int i = 0; i < enabled; i++) {
		ioctl(fds[i].fd, KCOV_DISABLE, 0);
		dump_one(out, &fds[i], i);
		if (fds[i].area)
			munmap(fds[i].area, (size_t)KCOV_AREA_SIZE * sizeof(uint64_t));
		close(fds[i].fd);
	}
	fflush(out);
	fclose(out);
	return 0;
}
