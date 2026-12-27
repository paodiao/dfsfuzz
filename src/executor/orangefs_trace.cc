// SPDX-License-Identifier: GPL-2.0
/*
 * orangefs_trace.cc — OrangeFS pvfs2fuse uprobe tracer for syz-executor.
 *
 * Emits the exact same [ratio][offset][gap][count] 28-byte header and
 * 1228-byte wire event format as glusterfs_trace.cc so pkg/ipc parses both
 * via parseGlusterfsTraceEvents().  Server executors do not attach uprobes
 * and write a count=0 header to keep the [program][trace][fsMd] IPC stream
 * aligned.
 */

#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include <fcntl.h>
#include <gelf.h>
#include <libelf.h>
#include <unistd.h>

#include <bpf/bpf.h>
#include <bpf/libbpf.h>

#include "orangefs_trace.h"
#include "orangefs_trace.skel.h"

/* ── Executor output/time helpers (provided by executor.cc) ───── */
typedef unsigned int uint32;
typedef unsigned long long uint64;

extern uint32 *write_output(uint32 v);
extern uint32 *write_output_64(uint64 v);
extern uint64_t tsc_ns_to_global(uint64_t ns);
extern signed long long int tsc_offset;
extern uint64_t g_prog_end_raw;
extern double tsc_ns_ratio;
extern uint64_t tsc_best_gap;

/* ── Attach state ─────────────────────────────────────────────── */
static struct orangefs_trace_bpf *ofs_skel;
static struct ring_buffer *ofs_rb;
static std::vector<struct bpf_link *> ofs_links;
static std::string ofs_trace_root;

/* ── Ring buffer & final events ───────────────────────────────── */
static std::vector<struct orangefs_raw_event> ofs_raw_buf;
static std::vector<struct orangefs_trace_event> ofs_final_events;
static uint64_t ofs_dropped_events;
static uint64_t ofs_out_of_root;
static uint64_t ofs_path2_out_of_root;
static uint64_t ofs_drop_lookup;
static uint64_t ofs_prev_bpf_drops;
static uint64_t ofs_next_unique = 1;

static std::string ofs_trim_trace_root(const char *raw)
{
	if (!raw)
		return "";
	std::string s(raw);
	size_t start = 0;
	size_t end = s.size();
	while (start < end && s[start] == '/')
		start++;
	while (end > start && s[end - 1] == '/')
		end--;
	return s.substr(start, end - start);
}

static uint64_t ofs_read_bpf_drop_count(void)
{
	if (!ofs_skel)
		return 0;
	int ncpus = libbpf_num_possible_cpus();
	if (ncpus <= 0)
		return 0;
	std::vector<uint64_t> values((size_t)ncpus, 0);
	uint32_t key = 0;
	if (bpf_map_lookup_elem(bpf_map__fd(ofs_skel->maps.ofs_drop_count),
				&key, values.data()) != 0)
		return 0;
	uint64_t total = 0;
	for (uint64_t v : values)
		total += v;
	return total;
}

static int ofs_handle_raw(void *ctx, void *data, size_t data_sz)
{
	(void)ctx;
	if (data_sz != sizeof(struct orangefs_raw_event))
		return 0;
	ofs_raw_buf.push_back(*(const struct orangefs_raw_event *)data);
	return 0;
}

static bool ofs_normalize_trace_path(const std::string &raw, std::string &out)
{
	out.clear();
	if (raw.empty())
		return false;
	std::string p = raw;
	while (!p.empty() && p[0] == '/')
		p.erase(0, 1);
	if (p.empty())
		return false;
	if (p == "lost+found" || p.rfind("lost+found/", 0) == 0)
		return false;

	if (!ofs_trace_root.empty()) {
		const std::string &root = ofs_trace_root;
		if (p == root)
			return true;
		if (p.rfind(root + "/", 0) == 0) {
			p.erase(0, root.size() + 1);
			out = p;
			return true;
		}
		return false;
	}
	out = p;
	return true;
}

static std::string ofs_raw_string(const char *buf, uint32_t len, uint32_t max)
{
	if (len > max)
		len = max;
	return std::string(buf, buf + len);
}

static void ofs_process_raw_events(void)
{
	for (const auto &r : ofs_raw_buf) {
		std::string raw_p = ofs_raw_string(
			r.path, r.path_len, ORANGEFS_TRACE_PATH_MAX);
		std::string norm_p;
		if (!ofs_normalize_trace_path(raw_p, norm_p)) {
			ofs_out_of_root++;
			continue;
		}
		if (r.func_id == OFS_FUNC_LOOKUP &&
		    (norm_p.empty() || (r.truncated & 1u) != 0)) {
			ofs_drop_lookup++;
			continue;
		}

		std::string norm_p2;
		uint32_t trunc = r.truncated;
		if (r.func_id == OFS_FUNC_RENAME) {
			std::string raw_p2 = ofs_raw_string(
				r.path2, r.path2_len, ORANGEFS_TRACE_PATH_MAX);
			if (!ofs_normalize_trace_path(raw_p2, norm_p2)) {
				ofs_path2_out_of_root++;
				continue;
			}
		} else if (r.func_id == OFS_FUNC_SYMLINK) {
			norm_p2 = ofs_raw_string(
				r.path2, r.path2_len, ORANGEFS_TRACE_PATH_MAX);
		}

		if (ofs_final_events.size() >= MAX_ORANGEFS_TRACE_EVENTS) {
			ofs_dropped_events++;
			continue;
		}

		struct orangefs_trace_event ev = {};
		ev.timestamp = tsc_ns_to_global(r.ts);
		ev.entry_ts = r.entry_ts ? tsc_ns_to_global(r.entry_ts) : 0;
		ev.func_id = r.func_id;
		ev.ret = r.ret;
		ev.nodeid = 0;
		ev.unique = ofs_next_unique++;
		ev.off = r.off;
		ev.size = r.size;
		ev.mode = r.mode;
		if (norm_p.size() > ORANGEFS_TRACE_PATH_MAX) {
			trunc |= 1u;
			norm_p.resize(ORANGEFS_TRACE_PATH_MAX);
		}
		if (norm_p2.size() > ORANGEFS_TRACE_PATH_MAX) {
			trunc |= 2u;
			norm_p2.resize(ORANGEFS_TRACE_PATH_MAX);
		}
		ev.path_len = (uint32_t)norm_p.size();
		ev.path2_len = (uint32_t)norm_p2.size();
		ev.xattr_name_len = 0;
		ev.truncated = trunc;
		if (ev.path_len)
			memcpy(ev.path, norm_p.data(), ev.path_len);
		if (ev.path2_len)
			memcpy(ev.path2, norm_p2.data(), ev.path2_len);
		ofs_final_events.push_back(ev);
	}
	ofs_raw_buf.clear();
}

/* ── Output serialization (1228-byte wire parity with GlusterFS) ─ */
static void ofs_write_bytes(const void *data, size_t n)
{
	const unsigned char *p = (const unsigned char *)data;
	size_t i = 0;
	for (; i + 8 <= n; i += 8) {
		uint64_t v;
		memcpy(&v, p + i, 8);
		write_output_64(v);
	}
	for (; i < n; i++)
		write_output((uint32)p[i]);
}

static void ofs_write_header(uint32_t count)
{
	write_output_64((uint64_t)(tsc_ns_ratio * 1000000000.0));
	write_output_64((uint64_t)tsc_offset);
	write_output_64(tsc_best_gap);
	write_output(count);
}

static void ofs_write_events(void)
{
	ofs_write_header((uint32_t)ofs_final_events.size());
	for (const auto &ev : ofs_final_events) {
		write_output_64(ev.timestamp);
		write_output_64(ev.entry_ts);
		write_output(ev.func_id);
		write_output((uint32)ev.ret);
		write_output_64(ev.nodeid);
		write_output_64(ev.unique);
		write_output_64(ev.off);
		write_output_64(ev.size);
		write_output(ev.mode);
		write_output(ev.path_len);
		write_output(ev.path2_len);
		write_output(ev.xattr_name_len);
		write_output(ev.truncated);
		ofs_write_bytes(ev.path, sizeof(ev.path));
		ofs_write_bytes(ev.path2, sizeof(ev.path2));
		ofs_write_bytes(ev.xattr_name, sizeof(ev.xattr_name));
	}
	ofs_final_events.clear();
}

/* ── libelf symbol -> file offset ─────────────────────────────── */
struct ofs_symbol_offset {
	const char *name;
	uint64_t st_value;
	uint64_t file_offset;
	bool found;
};

static bool ofs_find_symbol_offsets(const char *path,
				    struct ofs_symbol_offset *syms,
				    size_t nsyms, bool quiet_missing)
{
	int fd = -1;
	Elf *elf = nullptr;
	Elf_Scn *scn = nullptr;
	size_t phnum = 0;
	bool ok = false;

	if (!path || !*path)
		return false;
	if (elf_version(EV_CURRENT) == EV_NONE)
		return false;
	fd = open(path, O_RDONLY);
	if (fd < 0) {
		if (!quiet_missing)
			fprintf(stderr, "orangefs_trace: open %s failed: %s\n",
				path, strerror(errno));
		return false;
	}
	elf = elf_begin(fd, ELF_C_READ, nullptr);
	if (!elf) {
		if (!quiet_missing)
			fprintf(stderr, "orangefs_trace: elf_begin %s failed\n",
				path);
		goto out;
	}

	while ((scn = elf_nextscn(elf, scn)) != nullptr) {
		GElf_Shdr shdr;
		if (!gelf_getshdr(scn, &shdr))
			continue;
		if (shdr.sh_type != SHT_SYMTAB && shdr.sh_type != SHT_DYNSYM)
			continue;
		Elf_Data *symdata = elf_getdata(scn, nullptr);
		if (!symdata)
			continue;
		size_t entsize = shdr.sh_entsize;
		if (!entsize)
			entsize = gelf_fsize(elf, ELF_T_SYM, 1, EV_CURRENT);
		if (!entsize)
			continue;
		size_t count = shdr.sh_size / entsize;
		for (size_t i = 1; i < count; i++) {
			GElf_Sym sym;
			if (!gelf_getsym(symdata, (int)i, &sym))
				continue;
			if (sym.st_shndx == SHN_UNDEF ||
			    sym.st_shndx == SHN_ABS ||
			    GELF_ST_TYPE(sym.st_info) != STT_FUNC)
				continue;
			const char *name = elf_strptr(elf, shdr.sh_link, sym.st_name);
			if (!name)
				continue;
			for (size_t j = 0; j < nsyms; j++) {
				if (syms[j].found || strcmp(name, syms[j].name))
					continue;
				syms[j].st_value = sym.st_value;
				syms[j].found = true;
			}
		}
	}

	if (elf_getphdrnum(elf, &phnum) != 0)
		goto out;

	for (size_t j = 0; j < nsyms; j++) {
		if (!syms[j].found)
			continue;
		bool mapped = false;
		for (size_t p = 0; p < phnum; p++) {
			GElf_Phdr phdr;
			if (!gelf_getphdr(elf, (int)p, &phdr))
				continue;
			if (phdr.p_type != PT_LOAD)
				continue;
			if (syms[j].st_value < phdr.p_vaddr ||
			    syms[j].st_value >= phdr.p_vaddr + phdr.p_filesz)
				continue;
			syms[j].file_offset = syms[j].st_value - phdr.p_vaddr +
					      phdr.p_offset;
			mapped = true;
			break;
		}
		if (!mapped && !quiet_missing)
			fprintf(stderr,
				"orangefs_trace: %s st_value=0x%llx outside PT_LOAD\n",
				syms[j].name,
				(unsigned long long)syms[j].st_value);
		syms[j].found = mapped;
	}

	ok = true;
	for (size_t j = 0; j < nsyms; j++) {
		if (syms[j].found)
			continue;
		if (!quiet_missing)
			fprintf(stderr,
				"orangefs_trace: symbol %s not found in %s\n",
				syms[j].name, path);
		ok = false;
	}
out:
	if (elf)
		elf_end(elf);
	if (fd >= 0)
		close(fd);
	return ok;
}

static long ofs_ptr_err(const void *p)
{
	if (!p)
		return errno ? -errno : -EINVAL;
#if defined(LIBBPF_MAJOR_VERSION) && LIBBPF_MAJOR_VERSION >= 1
	return 0;
#else
	return libbpf_get_error(p);
#endif
}

static bool ofs_attach_one(struct bpf_program *prog, bool ret,
			   const char *path, uint64_t offset)
{
	if (!prog)
		return false;
	struct bpf_link *link = bpf_program__attach_uprobe(
		prog, ret, -1, path, offset);
	long err = ofs_ptr_err(link);
	if (err) {
		fprintf(stderr,
			"orangefs_trace: attach %s ret=%d off=0x%llx failed: %s\n",
			path, ret ? 1 : 0, (unsigned long long)offset,
			strerror((int)-err));
		return false;
	}
	ofs_links.push_back(link);
	return true;
}

static void ofs_destroy_attach(void)
{
	for (auto *link : ofs_links) {
		if (link)
			bpf_link__destroy(link);
	}
	ofs_links.clear();
	if (ofs_rb) {
		ring_buffer__free(ofs_rb);
		ofs_rb = nullptr;
	}
	if (ofs_skel) {
		orangefs_trace_bpf__destroy(ofs_skel);
		ofs_skel = nullptr;
	}
}

struct ofs_hook_spec {
	const char *sym_name;
	struct bpf_program *(*get_prog)(struct orangefs_trace_bpf *);
};

static struct bpf_program *get_ofs_getattr(struct orangefs_trace_bpf *s) { return s->progs.ofs_getattr; }
static struct bpf_program *get_ofs_fgetattr(struct orangefs_trace_bpf *s) { return s->progs.ofs_fgetattr; }
static struct bpf_program *get_ofs_readlink(struct orangefs_trace_bpf *s) { return s->progs.ofs_readlink; }
static struct bpf_program *get_ofs_mkdir(struct orangefs_trace_bpf *s) { return s->progs.ofs_mkdir; }
static struct bpf_program *get_ofs_unlink(struct orangefs_trace_bpf *s) { return s->progs.ofs_unlink; }
static struct bpf_program *get_ofs_rmdir(struct orangefs_trace_bpf *s) { return s->progs.ofs_rmdir; }
static struct bpf_program *get_ofs_symlink(struct orangefs_trace_bpf *s) { return s->progs.ofs_symlink; }
static struct bpf_program *get_ofs_rename(struct orangefs_trace_bpf *s) { return s->progs.ofs_rename; }
static struct bpf_program *get_ofs_chmod(struct orangefs_trace_bpf *s) { return s->progs.ofs_chmod; }
static struct bpf_program *get_ofs_chown(struct orangefs_trace_bpf *s) { return s->progs.ofs_chown; }
static struct bpf_program *get_ofs_utime(struct orangefs_trace_bpf *s) { return s->progs.ofs_utime; }
static struct bpf_program *get_ofs_truncate(struct orangefs_trace_bpf *s) { return s->progs.ofs_truncate; }
static struct bpf_program *get_ofs_open(struct orangefs_trace_bpf *s) { return s->progs.ofs_open; }
static struct bpf_program *get_ofs_create(struct orangefs_trace_bpf *s) { return s->progs.ofs_create; }
static struct bpf_program *get_ofs_read(struct orangefs_trace_bpf *s) { return s->progs.ofs_read; }
static struct bpf_program *get_ofs_write(struct orangefs_trace_bpf *s) { return s->progs.ofs_write; }
static struct bpf_program *get_ofs_release(struct orangefs_trace_bpf *s) { return s->progs.ofs_release; }
static struct bpf_program *get_ofs_fsync(struct orangefs_trace_bpf *s) { return s->progs.ofs_fsync; }
static struct bpf_program *get_ofs_readdir(struct orangefs_trace_bpf *s) { return s->progs.ofs_readdir; }

static const struct ofs_hook_spec kOfsHooks[] = {
	{"pvfs_fuse_getattr", get_ofs_getattr},
	{"pvfs_fuse_fgetattr", get_ofs_fgetattr},
	{"pvfs_fuse_readlink", get_ofs_readlink},
	{"pvfs_fuse_mkdir", get_ofs_mkdir},
	{"pvfs_fuse_unlink", get_ofs_unlink},
	{"pvfs_fuse_rmdir", get_ofs_rmdir},
	{"pvfs_fuse_symlink", get_ofs_symlink},
	{"pvfs_fuse_rename", get_ofs_rename},
	{"pvfs_fuse_chmod", get_ofs_chmod},
	{"pvfs_fuse_chown", get_ofs_chown},
	{"pvfs_fuse_utime", get_ofs_utime},
	{"pvfs_fuse_truncate", get_ofs_truncate},
	{"pvfs_fuse_open", get_ofs_open},
	{"pvfs_fuse_create", get_ofs_create},
	{"pvfs_fuse_read", get_ofs_read},
	{"pvfs_fuse_write", get_ofs_write},
	{"pvfs_fuse_release", get_ofs_release},
	{"pvfs_fuse_fsync", get_ofs_fsync},
	{"pvfs_fuse_readdir", get_ofs_readdir},
};

/* ── Public API ───────────────────────────────────────────────── */
int init_orangefs_trace(const char *pvfs2fuse_bin, const char *ucov_so,
			const char *libfuse_so, const char *trace_root,
			int attach)
{
	ofs_trace_root = ofs_trim_trace_root(trace_root);
	if (!attach) {
		fprintf(stderr,
			"orangefs_trace: server executor, no uprobe attach\n");
		return 1;
	}
	if (ofs_trace_root.empty()) {
		fprintf(stderr,
			"orangefs_trace: client attach without trace_root; disabled\n");
		return 0;
	}
	if (!pvfs2fuse_bin || !*pvfs2fuse_bin) {
		fprintf(stderr, "orangefs_trace: missing pvfs2fuse path\n");
		return 0;
	}

	constexpr size_t kNumHooks = sizeof(kOfsHooks) / sizeof(kOfsHooks[0]);
	struct ofs_symbol_offset syms[kNumHooks];
	for (size_t i = 0; i < kNumHooks; i++)
		syms[i] = {kOfsHooks[i].sym_name, 0, 0, false};

	if (!ofs_find_symbol_offsets(pvfs2fuse_bin, syms, kNumHooks, false))
		return 0;

	ofs_skel = orangefs_trace_bpf__open_and_load();
	if (!ofs_skel) {
		fprintf(stderr, "orangefs_trace: BPF open_and_load failed\n");
		return 0;
	}

	ofs_rb = ring_buffer__new(bpf_map__fd(ofs_skel->maps.ofs_events),
				  ofs_handle_raw, nullptr, nullptr);
	long rb_err = ofs_ptr_err(ofs_rb);
	if (rb_err) {
		ofs_rb = nullptr;
		fprintf(stderr, "orangefs_trace: ring_buffer__new failed: %s\n",
			strerror((int)-rb_err));
		ofs_destroy_attach();
		return 0;
	}

	/* Optional caller PID context (useful when libucov.so is present). */
	struct ofs_symbol_offset ucov_syms[] = {
		{"__ucov_start", 0, 0, false},
		{"__ucov_stop", 0, 0, false},
	};
	if (ucov_so && *ucov_so &&
	    ofs_find_symbol_offsets(ucov_so, ucov_syms, 2, true)) {
		size_t before = ofs_links.size();
		if (!ofs_attach_one(ofs_skel->progs.ofs_ucov_stop, false,
				    ucov_so, ucov_syms[1].file_offset) ||
		    !ofs_attach_one(ofs_skel->progs.ofs_ucov_start, false,
				    ucov_so, ucov_syms[0].file_offset)) {
			while (ofs_links.size() > before) {
				bpf_link__destroy(ofs_links.back());
				ofs_links.pop_back();
			}
		}
	}

	/* Optional fuse_lib_lookup context (splits LOOKUP vs GETATTR).
	 * Attach uretprobe before entry uprobe so an in-flight lookup cannot
	 * leave a stale ofs_in_lookup entry behind. */
	struct ofs_symbol_offset libfuse_syms[] = {
		{"fuse_lib_lookup", 0, 0, false},
	};
	if (libfuse_so && *libfuse_so &&
	    ofs_find_symbol_offsets(libfuse_so, libfuse_syms, 1, true)) {
		size_t before = ofs_links.size();
		if (!ofs_attach_one(ofs_skel->progs.ofs_lookup_exit, true,
				    libfuse_so, libfuse_syms[0].file_offset) ||
		    !ofs_attach_one(ofs_skel->progs.ofs_lookup_enter, false,
				    libfuse_so, libfuse_syms[0].file_offset)) {
			while (ofs_links.size() > before) {
				bpf_link__destroy(ofs_links.back());
				ofs_links.pop_back();
			}
			fprintf(stderr,
				"orangefs_trace: warning: fuse_lib_lookup attach failed; "
				"pvfs_fuse_getattr will emit GETATTR only\n");
		}
	} else {
		fprintf(stderr,
			"orangefs_trace: warning: fuse_lib_lookup not found in %s; "
			"pvfs_fuse_getattr will emit GETATTR only\n",
			(libfuse_so && *libfuse_so) ? libfuse_so : "(unset)");
	}

	/* Attach uretprobe before entry uprobe for each pvfs_fuse_* handler. */
	for (size_t i = 0; i < kNumHooks; i++) {
		if (!ofs_attach_one(ofs_skel->progs.ofs_common_ret, true,
				    pvfs2fuse_bin, syms[i].file_offset) ||
		    !ofs_attach_one(kOfsHooks[i].get_prog(ofs_skel), false,
				    pvfs2fuse_bin, syms[i].file_offset)) {
			ofs_destroy_attach();
			return 0;
		}
	}

	fprintf(stderr, "orangefs_trace: attached %zu uprobes on %s\n",
		ofs_links.size(), pvfs2fuse_bin);
	return 1;
}

/* Called inside the forked execute_one() child: drain stale ringbuf records
 * only, never mutate parent-only aggregation vectors. */
void start_orangefs_trace(void)
{
	if (!ofs_rb)
		return;
	ring_buffer__consume(ofs_rb);
	ofs_raw_buf.clear();
}

void stop_collect_orangefs_trace(void)
{
	if (!ofs_rb) {
		ofs_write_header(0);
		return;
	}
	int n = ring_buffer__consume(ofs_rb);
	if (n < 0)
		fprintf(stderr, "orangefs_trace: ringbuf consume: %d\n", n);
	ofs_final_events.clear();
	ofs_dropped_events = 0;
	ofs_out_of_root = 0;
	ofs_path2_out_of_root = 0;
	ofs_drop_lookup = 0;
	ofs_process_raw_events();
	uint64_t total_bpf_drops = ofs_read_bpf_drop_count();
	uint64_t round_bpf_drops = total_bpf_drops >= ofs_prev_bpf_drops
				       ? (total_bpf_drops - ofs_prev_bpf_drops)
				       : total_bpf_drops;
	ofs_prev_bpf_drops = total_bpf_drops;
	fprintf(stderr,
		"orangefs_trace: final=%zu out_root=%llu path2_out_root=%llu "
		"drop_lookup=%llu dropped=%llu bpf_drops=%llu\n",
		ofs_final_events.size(),
		(unsigned long long)ofs_out_of_root,
		(unsigned long long)ofs_path2_out_of_root,
		(unsigned long long)ofs_drop_lookup,
		(unsigned long long)ofs_dropped_events,
		(unsigned long long)round_bpf_drops);
	ofs_write_events();
}
