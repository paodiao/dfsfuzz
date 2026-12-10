// SPDX-License-Identifier: GPL-2.0
/*
 * horcrux-trace — standalone HMDFS/NFS BPF loader.
 *
 * The BPF programs are the same as the Monarch executor trace programs; this
 * daemon replaces the executor output stream with JSONL so Horcrux's Python
 * feedback session can consume events without src/executor.
 *
 * GlusterFS uses uprobes and needs the gelf/uprobe attach path from
 * glusterfs_trace.cc; that is intentionally kept as a separate daemon target.
 */

#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

struct trace_event {
	uint64_t timestamp;
	uint32_t func_id;
	int32_t ret;
	uint64_t ino;
	uint64_t args[6];
	uint64_t off;
	uint64_t size;
	uint64_t entry_ino;
	uint32_t i_mode;
	uint64_t entry_ts;
};

_Static_assert(sizeof(struct trace_event) == 112, "trace event layout changed");

static volatile sig_atomic_t stopping;
static FILE *out;

static void on_signal(int sig)
{
	(void)sig;
	stopping = 1;
}

static int on_event(void *ctx, void *data, size_t size)
{
	(void)ctx;
	if (size != sizeof(struct trace_event))
		return 0;
	const struct trace_event *e = data;
	uint32_t pid = (uint32_t)(e->args[3] >> 32);
	fprintf(out,
		"{\"pid\":%u,\"prog_idx\":0,\"func_id\":%u,\"ts_ns\":%llu,"
		"\"entry_ts_ns\":%llu,\"ret\":%d,\"ino\":%llu,"
		"\"entry_ino\":%llu,\"off\":%llu,\"size\":%llu,"
		"\"mode\":%u,\"truncated\":0,\"nodeid\":0}\n",
		pid, e->func_id, (unsigned long long)e->timestamp,
		(unsigned long long)e->entry_ts, e->ret,
		(unsigned long long)e->ino, (unsigned long long)e->entry_ino,
		(unsigned long long)e->off, (unsigned long long)e->size,
		e->i_mode);
	return 0;
}

static const char *section_func(const char *section, int *retprobe)
{
	if (strncmp(section, "kprobe/", 7) == 0) {
		*retprobe = 0;
		return section + 7;
	}
	if (strncmp(section, "kretprobe/", 10) == 0) {
		*retprobe = 1;
		return section + 10;
	}
	return NULL;
}

static char default_bpf_path[4096];

static int write_stats_file(const char *path, uint64_t drops, int available,
			    const char *error)
{
	char tmp[4096];
	FILE *f;

	if (!path || !*path)
		return 0;
	if (snprintf(tmp, sizeof(tmp), "%s.tmp", path) >= (int)sizeof(tmp))
		return -1;
	f = fopen(tmp, "w");
	if (!f)
		return -1;
	int ok = fprintf(f, "{\"nfs_drop_count\":%llu,\"available\":%s",
			 (unsigned long long)drops,
			 available ? "true" : "false") > 0;
	if (ok && error)
		ok = fprintf(f, ",\"error\":\"%s\"", error) > 0;
	if (ok)
		ok = fputs("}\n", f) >= 0;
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

static int write_ready_status(const char *path, int ready, int attached, int failed)
{
	char tmp[4096];
	FILE *f;

	if (!path || !*path)
		return 0;
	if (snprintf(tmp, sizeof(tmp), "%s.tmp", path) >= (int)sizeof(tmp))
		return -1;
	f = fopen(tmp, "w");
	if (!f)
		return -1;
	int ok = fprintf(f,
		"{\"ready\":%s,\"attached\":%d,\"failed\":%d}\n",
		ready ? "true" : "false", attached, failed) > 0;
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

static const char *find_default_bpf(const char *dfs)
{
	char exe[4096];
	ssize_t n = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
	if (n <= 0)
		return NULL;
	exe[n] = '\0';
	char *slash = strrchr(exe, '/');
	if (!slash)
		return NULL;
	*slash = '\0';
	const char *rel = !strcmp(dfs, "hmdfs")
		? "/../bpf/hmdfs/hmdfs_trace.bpf.o"
		: "/../bpf/glusterfs_nfs/nfs_trace.bpf.o";
	if (snprintf(default_bpf_path, sizeof(default_bpf_path), "%s%s",
		     exe, rel) >= (int)sizeof(default_bpf_path))
		return NULL;
	return default_bpf_path;
}

int main(int argc, char **argv)
{
	const char *bpf_path = NULL;
	const char *out_path = NULL;
	const char *dfs = NULL;
	const char *ready_path = NULL;
	const char *stats_path = NULL;
	for (int i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "--bpf") && i + 1 < argc)
			bpf_path = argv[++i];
		else if (!strcmp(argv[i], "--out") && i + 1 < argc)
			out_path = argv[++i];
		else if (!strcmp(argv[i], "--dfs") && i + 1 < argc)
			dfs = argv[++i];
		else if (!strcmp(argv[i], "--ready") && i + 1 < argc)
			ready_path = argv[++i];
		else if (!strcmp(argv[i], "--stats") && i + 1 < argc)
			stats_path = argv[++i];
	}
	if (!out_path || !dfs) {
		fprintf(stderr,
			"usage: horcrux-trace [--bpf <obj>] --out <events.jsonl> "
			"--dfs <hmdfs|nfs> [--ready <path>] [--stats <path>]\n");
		return 2;
	}
	if (!strcmp(dfs, "glusterfs")) {
		fprintf(stderr, "horcrux-trace: glusterfs requires the standalone "
			"uprobe loader\n");
		return 2;
	}
	if (strcmp(dfs, "hmdfs") && strcmp(dfs, "nfs")) {
		fprintf(stderr, "horcrux-trace: unsupported dfs %s\n", dfs);
		return 2;
	}
	if (!bpf_path)
		bpf_path = find_default_bpf(dfs);
	if (!bpf_path) {
		fprintf(stderr, "horcrux-trace: no --bpf path and default not found\n");
		return 2;
	}
	out = fopen(out_path, "w");
	if (!out) {
		fprintf(stderr, "horcrux-trace: open %s: %s\n", out_path,
			strerror(errno));
		return 1;
	}
	struct bpf_object *obj = bpf_object__open_file(bpf_path, NULL);
	if (!obj) {
		fprintf(stderr, "horcrux-trace: open bpf %s failed\n", bpf_path);
		return 1;
	}
	if (bpf_object__load(obj)) {
		fprintf(stderr, "horcrux-trace: load bpf failed\n");
		return 1;
	}
	struct bpf_link **links = NULL;
	size_t nlinks = 0;
	int failed = 0;
	struct bpf_program *prog;
	bpf_object__for_each_program(prog, obj) {
		int retprobe = 0;
		const char *func = section_func(bpf_program__section_name(prog),
						&retprobe);
		if (!func)
			continue;
		struct bpf_link *link =
			bpf_program__attach_kprobe(prog, retprobe != 0, func);
		if (!link) {
			fprintf(stderr, "horcrux-trace: attach %s failed: %s\n",
				func, strerror(errno));
			failed++;
			continue;
		}
		links = realloc(links, sizeof(*links) * (nlinks + 1));
		if (!links) {
			fprintf(stderr, "horcrux-trace: out of memory\n");
			return 1;
		}
		links[nlinks++] = link;
	}
	struct bpf_map *events = bpf_object__find_map_by_name(obj, "events");
	if (!events) {
		fprintf(stderr, "horcrux-trace: events map missing\n");
		return 1;
	}
	struct bpf_map *drop_map = NULL;
	if (!strcmp(dfs, "nfs"))
		drop_map = bpf_object__find_map_by_name(obj, "nfs_drop_count");
	struct ring_buffer *rb = ring_buffer__new(
		bpf_map__fd(events), on_event, NULL, NULL);
	if (!rb) {
		fprintf(stderr, "horcrux-trace: ring buffer failed\n");
		return 1;
	}
	if (write_ready_status(ready_path, failed == 0 && nlinks > 0,
			       (int)nlinks, failed) != 0)
		fprintf(stderr, "horcrux-trace: ready file write failed\n");
	signal(SIGINT, on_signal);
	signal(SIGTERM, on_signal);
	while (!stopping) {
		int n = ring_buffer__poll(rb, 100);
		if (n < 0 && n != -EINTR) {
			fprintf(stderr, "horcrux-trace: poll failed: %s\n",
				strerror(-n));
			break;
		}
	}
	ring_buffer__consume(rb);
	uint64_t drops = 0;
	int stats_available = 0;
	const char *stats_error = NULL;
	if (stats_path) {
		if (!drop_map) {
			stats_error = "nfs drop map missing";
		} else {
			int fd = bpf_map__fd(drop_map);
			int ncpu = libbpf_num_possible_cpus();
			if (fd < 0) {
				stats_error = "nfs drop map fd invalid";
			} else if (ncpu <= 0) {
				stats_error = "cpu count unavailable";
			} else if (ncpu > 256) {
				stats_error = "cpu count exceeds 256";
			} else {
				/* Match the EIFuzz/Monarch reader: a fixed 256-slot
				 * buffer and no guessed CPU count.  A per-CPU lookup
				 * must cover every possible CPU or it can undercount
				 * and write past a smaller user buffer. */
				uint64_t percpu[256] = {};
				uint32_t key = 0;
				if (bpf_map_lookup_elem(fd, &key, percpu) == 0) {
					for (int i = 0; i < ncpu; i++)
						drops += percpu[i];
					stats_available = 1;
				} else {
					stats_error = "nfs drop map read failed";
					fprintf(stderr,
						"horcrux-trace: nfs drop map read failed: %s\n",
						strerror(errno));
				}
			}
		}
	}
	if (write_stats_file(stats_path, drops, stats_available,
			     stats_error) != 0)
		fprintf(stderr, "horcrux-trace: stats file write failed\n");
	fflush(out);
	fclose(out);
	ring_buffer__free(rb);
	for (size_t i = 0; i < nlinks; i++)
		bpf_link__destroy(links[i]);
	free(links);
	bpf_object__close(obj);
	return 0;
}
