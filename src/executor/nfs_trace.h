// SPDX-License-Identifier: GPL-2.0
/*
 * nfs_trace.h — Public API for NFS client function tracing.
 *
 * NFS reuses the HMDFS wire event (108 bytes on the wire; the in-memory C
 * event is 112 bytes) so the fuzzer can keep using parseHmdfsTraceEvents; only
 * the probe set and entry-state extraction are NFS-specific.
 */

#ifndef NFS_TRACE_H
#define NFS_TRACE_H

#define MAX_NFS_TRACE_EVENTS 8192

/* Test harness knob: set to 0 before init_nfs_trace() to attach probes for
 * non-syz-executor processes too (manual smoke). Production keeps 1. */
extern int nfs_trace_filter_comm;

int init_nfs_trace(int is_client, const char *trace_root);
void start_nfs_trace(void);
void stop_collect_nfs_trace(void);

#endif /* NFS_TRACE_H */
