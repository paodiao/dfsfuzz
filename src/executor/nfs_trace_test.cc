// SPDX-License-Identifier: GPL-2.0
/*
 * nfs_trace_test.cc — standalone NFS kprobe tracer smoke harness.
 *
 * Build: make nfs-trace-test
 * Run (in the target VM, as root):
 *   ./nfs-trace-test [--all]
 *
 * By default the harness disables the syz-executor comm filter so manual
 * `touch`/`ls`/`getfattr` operations are visible.  Press Enter to stop and
 * print the collected events.
 */

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "nfs_trace.cc"

static std::vector<unsigned char> g_wire_output;

static void wire_append(const void *data, size_t n)
{
	const unsigned char *p = static_cast<const unsigned char *>(data);
	g_wire_output.insert(g_wire_output.end(), p, p + n);
}

uint32 *write_output(uint32 v)
{
	static uint32 ret;
	wire_append(&v, sizeof(v));
	return &ret;
}

uint32 *write_output_64(uint64 v)
{
	static uint32 ret;
	wire_append(&v, sizeof(v));
	return &ret;
}

uint64_t tsc_ns_to_global(uint64_t ns)
{
	return ns;
}

signed long long int tsc_offset = 0;
uint64_t g_prog_end_raw = 0;
double tsc_ns_ratio = 1.0;
uint64_t tsc_best_gap = 0;

int main(int argc, char **argv)
{
	bool all = false;
	for (int i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "--all") || !strcmp(argv[i], "--raw"))
			all = true;
	}
	nfs_trace_filter_comm = all ? 0 : 1;
	if (!init_nfs_trace(1, nullptr)) {
		fprintf(stderr, "nfs-trace-test: init failed\n");
		return 1;
	}
	start_nfs_trace();
	fprintf(stderr,
		"nfs-trace-test: tracing; run NFS operations and press Enter\n");
	getchar();

	/* Consume the ring before stop_collect resets the array. */
	if (skel && rb)
		ring_buffer__consume(rb);
	fprintf(stderr, "nfs-trace-test: collected=%d\n", collected_count);
	for (int i = 0; i < collected_count; i++) {
		const struct nfs_event *e = &collected[i];
		printf("ev %d: ts=%llu fid=%u ret=%d ino=%llu entry=%llu "
		       "mode=0x%x off=%llu size=%llu\n",
		       i, (unsigned long long)e->timestamp, e->func_id, e->ret,
		       (unsigned long long)e->ino,
		       (unsigned long long)e->entry_ino, e->i_mode,
		       (unsigned long long)e->off,
		       (unsigned long long)e->size);
	}
	stop_collect_nfs_trace();
	fprintf(stderr, "nfs-trace-test: wire bytes=%zu\n", g_wire_output.size());
	return 0;
}
