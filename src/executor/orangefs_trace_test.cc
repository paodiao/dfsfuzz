// SPDX-License-Identifier: GPL-2.0
/*
 * orangefs_trace_test.cc — standalone harness for orangefs_trace.cc.
 *
 * Includes orangefs_trace.cc directly and supplies executor output/tsc stubs
 * so offline aggregation & wire serialization checks can run without the full
 * syz-executor loop.
 */

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

typedef unsigned int uint32;
typedef unsigned long long uint64;

static std::vector<unsigned char> g_wire;
signed long long int tsc_offset = 0x1234;
uint64_t g_prog_end_raw = 0;
double tsc_ns_ratio = 1.0;
uint64_t tsc_best_gap = 7;

uint32 *write_output(uint32 v)
{
	size_t off = g_wire.size();
	g_wire.resize(off + 4);
	memcpy(g_wire.data() + off, &v, 4);
	return nullptr;
}

uint32 *write_output_64(uint64 v)
{
	size_t off = g_wire.size();
	g_wire.resize(off + 8);
	memcpy(g_wire.data() + off, &v, 8);
	return nullptr;
}

uint64_t tsc_ns_to_global(uint64_t ns)
{
	return ns;
}

#include "orangefs_trace.cc"

#define OFS_CHECK(cond)                                                       \
	do {                                                                  \
		if (!(cond)) {                                                \
			fprintf(stderr, "OFS_CHECK failed at %s:%d: %s\n",    \
				__FILE__, __LINE__, #cond);                   \
			return 1;                                             \
		}                                                             \
	} while (0)

static struct orangefs_raw_event make_raw(uint32_t fid, const char *p,
					  const char *p2, int ret,
					  uint64_t off, uint64_t size,
					  uint32_t mode)
{
	struct orangefs_raw_event r = {};
	r.entry_ts = 1000;
	r.ts = 2000;
	r.func_id = fid;
	r.ret = ret;
	r.off = off;
	r.size = size;
	r.mode = mode;
	r.pid = 4242;
	r.gpid = 1001;
	if (p) {
		size_t n = strlen(p);
		if (n > ORANGEFS_TRACE_PATH_MAX)
			n = ORANGEFS_TRACE_PATH_MAX;
		memcpy(r.path, p, n);
		r.path_len = (uint32_t)n;
	}
	if (p2) {
		size_t n = strlen(p2);
		if (n > ORANGEFS_TRACE_PATH_MAX)
			n = ORANGEFS_TRACE_PATH_MAX;
		memcpy(r.path2, p2, n);
		r.path2_len = (uint32_t)n;
	}
	return r;
}

static int run_self_test(void)
{
	OFS_CHECK(ofs_trim_trace_root("/eifuzz_root/") == "eifuzz_root");
	OFS_CHECK(ofs_trim_trace_root("///test_dfs_fuzzer//") == "test_dfs_fuzzer");
	OFS_CHECK(ofs_trim_trace_root("/") == "");

	ofs_trace_root = ofs_trim_trace_root("/eifuzz_root/");
	ofs_raw_buf.clear();
	ofs_final_events.clear();
	ofs_out_of_root = 0;
	ofs_path2_out_of_root = 0;
	ofs_drop_lookup = 0;
	ofs_dropped_events = 0;
	g_wire.clear();

	/* 1. Out-of-root path must be dropped. */
	ofs_raw_buf.push_back(make_raw(OFS_FUNC_GETATTR, "/lost+found", nullptr, 0, 0, 0, 0x4000));
	ofs_raw_buf.push_back(make_raw(OFS_FUNC_GETATTR, "/other/file", nullptr, 0, 0, 0, 0x8000));
	/* 2. LOOKUP on root itself (empty normalized path) must be dropped. */
	ofs_raw_buf.push_back(make_raw(OFS_FUNC_LOOKUP, "/eifuzz_root", nullptr, 0, 0, 0, 0x4000));
	/* 3. Valid CREATE + WRITE + SYMLINK + RENAME under eifuzz_root. */
	ofs_raw_buf.push_back(make_raw(OFS_FUNC_CREATE, "/eifuzz_root/d0/f1", nullptr, 0, 0, 0, 0x8000));
	ofs_raw_buf.push_back(make_raw(OFS_FUNC_WRITE, "/eifuzz_root/d0/f1", nullptr, 5, 0, 5, 0x8000));
	ofs_raw_buf.push_back(make_raw(OFS_FUNC_SYMLINK, "/eifuzz_root/d0/s1", "../target_raw", 0, 0, 0, 0xA000));
	ofs_raw_buf.push_back(make_raw(OFS_FUNC_RENAME, "/eifuzz_root/d0/f1", "/eifuzz_root/d1/f2", 0, 0, 0, 0));
	/* 4. RENAME with path2 outside root must be dropped. */
	ofs_raw_buf.push_back(make_raw(OFS_FUNC_RENAME, "/eifuzz_root/d0/f1", "/escape/f2", 0, 0, 0, 0));

	ofs_process_raw_events();
	OFS_CHECK(ofs_out_of_root == 2);
	OFS_CHECK(ofs_drop_lookup == 1);
	OFS_CHECK(ofs_path2_out_of_root == 1);
	OFS_CHECK(ofs_final_events.size() == 4);

	OFS_CHECK(std::string(ofs_final_events[0].path, ofs_final_events[0].path_len) == "d0/f1");
	OFS_CHECK(ofs_final_events[1].ret == 5 && ofs_final_events[1].size == 5);
	OFS_CHECK(std::string(ofs_final_events[2].path, ofs_final_events[2].path_len) == "d0/s1");
	OFS_CHECK(std::string(ofs_final_events[2].path2, ofs_final_events[2].path2_len) == "../target_raw");
	OFS_CHECK(std::string(ofs_final_events[3].path, ofs_final_events[3].path_len) == "d0/f1");
	OFS_CHECK(std::string(ofs_final_events[3].path2, ofs_final_events[3].path2_len) == "d1/f2");

	ofs_write_events();
	OFS_CHECK(g_wire.size() == 28 + 4 * ORANGEFS_TRACE_EVENT_SIZE);

	/* Server empty header must be exactly 28 bytes with count=0. */
	g_wire.clear();
	ofs_write_header(0);
	OFS_CHECK(g_wire.size() == 28);
	uint32_t count = 99;
	memcpy(&count, g_wire.data() + 24, 4);
	OFS_CHECK(count == 0);

	printf("orangefs_trace_test: --self-test PASSED\n");
	return 0;
}

int main(int argc, char **argv)
{
	if (argc >= 2 && !strcmp(argv[1], "--self-test"))
		return run_self_test();
	fprintf(stderr, "usage: orangefs-trace-test --self-test\n");
	return 2;
}
