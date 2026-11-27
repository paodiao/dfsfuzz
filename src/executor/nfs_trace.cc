// SPDX-License-Identifier: GPL-2.0
/*
 * nfs_trace.cc — Executor-side NFS BPF loading, control and collection.
 *
 * The client attaches 22 kprobes + 21 kretprobes (nfs_fsync_dir is
 * entry-only because it is a dummy return-0 function); the server does not attach
 * and only serialises an empty trace header.  The 108-byte wire record matches
 * HMDFS so parseHmdfsTraceEvents can consume both; the in-memory C event is
 * 112 bytes because of trailing struct padding.
 */

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <unistd.h>

#include <bpf/bpf.h>
#include <bpf/libbpf.h>

#include "nfs_trace.skel.h"
#include "nfs_trace.h"

/* Matches struct nfs_trace_event in nfs_trace.bpf.c. */
struct nfs_event {
	unsigned long long timestamp;
	unsigned int func_id;
	int ret;
	unsigned long long ino;
	unsigned long long args[6];
	unsigned long long off;
	unsigned long long size;
	unsigned long long entry_ino;
	unsigned int i_mode;
	unsigned long long entry_ts;
};

static_assert(sizeof(struct nfs_event) == 112,
	      "NFS ring event struct must stay 112 bytes");

typedef unsigned int uint32;
typedef unsigned long long uint64;

extern uint32 *write_output(uint32 v);
extern uint32 *write_output_64(uint64 v);
extern uint64_t tsc_ns_to_global(uint64_t ns);
extern signed long long int tsc_offset;
extern uint64_t g_prog_end_raw;
extern double tsc_ns_ratio;
extern uint64_t tsc_best_gap;

int nfs_trace_filter_comm = 1;

static struct nfs_trace_bpf *skel;
static struct ring_buffer *rb;
static int is_client_role;
static struct nfs_event collected[MAX_NFS_TRACE_EVENTS];
static int collected_count;

static int handle_event(void *ctx, void *data, size_t data_sz)
{
	(void)ctx;
	if (collected_count >= MAX_NFS_TRACE_EVENTS)
		return 0;
	if (data_sz != sizeof(struct nfs_event))
		return 0;
	memcpy(&collected[collected_count], data, sizeof(struct nfs_event));
	collected_count++;
	return 0;
}

static uint64_t read_drop_count(void)
{
	if (!skel)
		return 0;
	int fd = bpf_map__fd(skel->maps.nfs_drop_count);
	uint32_t key = 0;
	unsigned long long vals[256] = {};
	int n = libbpf_num_possible_cpus();
	if (fd < 0 || n <= 0 || n > (int)(sizeof(vals) / sizeof(vals[0])))
		return 0;
	if (bpf_map_lookup_elem(fd, &key, vals) != 0)
		return 0;
	uint64_t sum = 0;
	for (int i = 0; i < n; i++)
		sum += vals[i];
	return sum;
}

int init_nfs_trace(int is_client, const char *trace_root)
{
	(void)trace_root;
	is_client_role = is_client;
	if (!is_client) {
		fprintf(stderr,
			"nfs_trace: server executor, empty header only\n");
		return 1;
	}

	skel = nfs_trace_bpf__open();
	if (!skel) {
		fprintf(stderr, "nfs_trace: BPF open failed\n");
		return 0;
	}
	skel->rodata->nfs_filter_comm = nfs_trace_filter_comm;
	if (nfs_trace_bpf__load(skel) != 0) {
		fprintf(stderr, "nfs_trace: BPF load failed\n");
		nfs_trace_bpf__destroy(skel);
		skel = NULL;
		return 0;
	}
	if (nfs_trace_bpf__attach(skel) != 0) {
		fprintf(stderr, "nfs_trace: BPF attach failed\n");
		nfs_trace_bpf__destroy(skel);
		skel = NULL;
		return 0;
	}
	rb = ring_buffer__new(bpf_map__fd(skel->maps.events), handle_event,
			      NULL, NULL);
	if (!rb) {
		fprintf(stderr, "nfs_trace: ring buffer creation failed\n");
		nfs_trace_bpf__destroy(skel);
		skel = NULL;
		return 0;
	}
	fprintf(stderr,
		"nfs_trace: 22 kprobes + 21 kretprobes attached "
		"(fsync_dir entry-only)\n");
	return 1;
}

void start_nfs_trace(void)
{
	collected_count = 0;
	/* Drop events left over from the previous round's metadata traversal;
	 * their timestamps fall outside every call window. */
	if (skel && rb)
		ring_buffer__consume(rb);
}

static bool event_before(const struct nfs_event &a, const struct nfs_event &b)
{
	return a.timestamp < b.timestamp;
}

void stop_collect_nfs_trace(void)
{
	uint64_t dropped = 0;

	if (is_client_role && skel && rb) {
		ring_buffer__consume(rb);
		dropped = read_drop_count();
		if (collected_count > 0) {
			std::sort(collected, collected + collected_count,
				  event_before);
			for (int i = 0; i < collected_count; i++) {
				collected[i].timestamp =
					tsc_ns_to_global(collected[i].timestamp);
				if (collected[i].entry_ts)
					collected[i].entry_ts = tsc_ns_to_global(
						collected[i].entry_ts);
			}
		}
	}

	uint64_t prog_end_global = g_prog_end_raw - (uint64_t)tsc_offset;
	int prog_cnt = 0;
	for (int i = 0; i < collected_count; i++)
		if (collected[i].timestamp < prog_end_global)
			prog_cnt++;
	fprintf(stderr,
		"executor %d nfs trace: collected=%d prog_events=%d dropped=%llu\n",
		(int)getpid(), collected_count, prog_cnt,
		(unsigned long long)dropped);

	/* Same fixed-point header as HMDFS/GlusterFS. */
	write_output_64((uint64_t)(tsc_ns_ratio * 1000000000.0));
	write_output_64((uint64_t)tsc_offset);
	write_output_64(tsc_best_gap);
	write_output((uint32)collected_count);
	for (int i = 0; i < collected_count; i++) {
		write_output_64(collected[i].timestamp);
		write_output(collected[i].func_id);
		write_output((uint32)collected[i].ret);
		write_output_64(collected[i].ino);
		for (int j = 0; j < 6; j++)
			write_output_64(collected[i].args[j]);
		write_output_64(collected[i].off);
		write_output_64(collected[i].size);
		write_output_64(collected[i].entry_ino);
		write_output(collected[i].i_mode);
		write_output_64(collected[i].entry_ts);
	}

	/* stop_collect runs in the loop process; reset for the next round. */
	collected_count = 0;
}
