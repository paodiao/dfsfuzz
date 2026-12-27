// SPDX-License-Identifier: GPL-2.0
/*
 * horcrux-trace-ofs.cc — standalone OrangeFS pvfs2fuse uprobe tracer daemon.
 *
 * Attaches uprobes/uretprobes to OrangeFS's internal pvfs_fuse_* handlers in
 * /opt/orangefs/bin/pvfs2fuse, plus __ucov_start/__ucov_stop in libucov.so
 * (caller PID context) and optional fuse_lib_lookup in libfuse.so.2 (LOOKUP vs
 * GETATTR disambiguation).  Emits Horcrux events.jsonl, trace.ready, and
 * trace.stats.json matching the native tracer contract.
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
#include <signal.h>
#include <unistd.h>

#include <bpf/bpf.h>
#include <bpf/libbpf.h>

#include "orangefs_trace.h"

static FILE *g_out;
static volatile sig_atomic_t g_stopping;

static struct bpf_object *g_obj;
static struct bpf_map *g_events_map;
static struct bpf_map *g_drop_map;
static struct ring_buffer *g_rb;
static std::vector<struct bpf_link *> g_links;

static std::string g_trace_root;
static std::vector<struct orangefs_raw_event> g_raw_buf;
static std::vector<struct orangefs_trace_event> g_final_events;
static std::vector<uint32_t> g_final_pids;
static std::vector<uint32_t> g_final_gpids;

static uint64_t g_raw_count;
static uint64_t g_final_count;
static uint64_t g_dropped_events;
static uint64_t g_out_of_root;
static uint64_t g_path2_out_of_root;
static uint64_t g_drop_lookup;
static uint64_t g_missing_pid;
static uint64_t g_kernel_release_zero_pid;
static bool g_lookup_split;
static uint64_t g_next_unique = 1;

static long bpf_ptr_err(const void *p)
{
	if (!p)
		return errno ? -errno : -EINVAL;
#if defined(LIBBPF_MAJOR_VERSION) && LIBBPF_MAJOR_VERSION >= 1
	return 0;
#else
	return libbpf_get_error(p);
#endif
}

static int write_ready_status(const char *path, int ready, int attached)
{
	char tmp[4096];
	if (!path || !*path)
		return 0;
	if (snprintf(tmp, sizeof(tmp), "%s.tmp", path) >= (int)sizeof(tmp))
		return -1;
	FILE *f = fopen(tmp, "w");
	if (!f)
		return -1;
	int ok = fprintf(
			 f,
			 "{\"ready\":%s,\"attached\":%d,\"failed\":0,"
			 "\"lookup_split\":%s}\n",
			 ready ? "true" : "false", attached,
			 g_lookup_split ? "true" : "false") > 0;
	if (fclose(f) != 0)
		ok = 0;
	if (!ok) {
		unlink(tmp);
		return -1;
	}
	if (std::rename(tmp, path) != 0) {
		unlink(tmp);
		return -1;
	}
	return 0;
}

static bool read_bpf_drop_count(uint64_t &total_out, std::string &err_out)
{
	total_out = 0;
	err_out.clear();
	if (!g_drop_map) {
		err_out = "ofs_drop_count map missing";
		return false;
	}
	int ncpus = libbpf_num_possible_cpus();
	if (ncpus <= 0) {
		err_out = "libbpf_num_possible_cpus failed";
		return false;
	}
	std::vector<uint64_t> values((size_t)ncpus, 0);
	uint32_t key = 0;
	if (bpf_map_lookup_elem(bpf_map__fd(g_drop_map), &key, values.data()) != 0) {
		err_out = std::string("bpf_map_lookup_elem failed: ") + strerror(errno);
		return false;
	}
	for (uint64_t v : values)
		total_out += v;
	return true;
}

static void write_json_str(FILE *f, const char *s, size_t n)
{
	fputc('"', f);
	for (size_t i = 0; i < n; i++) {
		unsigned char c = (unsigned char)s[i];
		if (c == '"' || c == '\\') {
			fprintf(f, "\\%c", c);
		} else if (c == '\n') {
			fputs("\\n", f);
		} else if (c == '\r') {
			fputs("\\r", f);
		} else if (c == '\t') {
			fputs("\\t", f);
		} else if (c < 0x20 || c >= 0x7f) {
			fprintf(f, "\\u%04x", c);
		} else {
			fputc(c, f);
		}
	}
	fputc('"', f);
}

static int write_stats_file(const char *path)
{
	char tmp[4096];
	if (!path || !*path)
		return 0;
	if (snprintf(tmp, sizeof(tmp), "%s.tmp", path) >= (int)sizeof(tmp))
		return -1;
	uint64_t bpf_drops = 0;
	std::string drop_err;
	bool drops_ok = read_bpf_drop_count(bpf_drops, drop_err);

	FILE *f = fopen(tmp, "w");
	if (!f)
		return -1;
	int ok = 1;
	if (drops_ok) {
		ok = fprintf(
			f,
			"{\"available\":true,\"raw_events\":%llu,"
			"\"final_events\":%llu,\"dropped\":%llu,"
			"\"bpf_drop_count\":%llu,\"out_of_root\":%llu,"
			"\"path2_out_of_root\":%llu,\"drop_lookup\":%llu,"
			"\"missing_pid\":%llu,\"kernel_release_zero_pid\":%llu,"
			"\"lookup_split\":%s}\n",
			(unsigned long long)g_raw_count,
			(unsigned long long)g_final_count,
			(unsigned long long)g_dropped_events,
			(unsigned long long)bpf_drops,
			(unsigned long long)g_out_of_root,
			(unsigned long long)g_path2_out_of_root,
			(unsigned long long)g_drop_lookup,
			(unsigned long long)g_missing_pid,
			(unsigned long long)g_kernel_release_zero_pid,
			g_lookup_split ? "true" : "false") > 0;
	} else {
		ok = fprintf(
			f,
			"{\"available\":false,\"raw_events\":%llu,"
			"\"final_events\":%llu,\"dropped\":%llu,"
			"\"out_of_root\":%llu,\"path2_out_of_root\":%llu,"
			"\"drop_lookup\":%llu,\"missing_pid\":%llu,"
			"\"kernel_release_zero_pid\":%llu,"
			"\"lookup_split\":%s,\"error\":",
			(unsigned long long)g_raw_count,
			(unsigned long long)g_final_count,
			(unsigned long long)g_dropped_events,
			(unsigned long long)g_out_of_root,
			(unsigned long long)g_path2_out_of_root,
			(unsigned long long)g_drop_lookup,
			(unsigned long long)g_missing_pid,
			(unsigned long long)g_kernel_release_zero_pid,
			g_lookup_split ? "true" : "false") > 0;
		if (ok) {
			write_json_str(f, drop_err.data(), drop_err.size());
			ok = fputs("}\n", f) != EOF;
		}
	}
	if (fclose(f) != 0)
		ok = 0;
	if (!ok) {
		unlink(tmp);
		return -1;
	}
	if (std::rename(tmp, path) != 0) {
		unlink(tmp);
		return -1;
	}
	return 0;
}

static std::string trim_trace_root(const std::string &raw)
{
	size_t start = 0;
	size_t end = raw.size();
	while (start < end && raw[start] == '/')
		start++;
	while (end > start && raw[end - 1] == '/')
		end--;
	return raw.substr(start, end - start);
}

static bool normalize_trace_path(const std::string &raw, std::string &out)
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

	if (!g_trace_root.empty()) {
		const std::string &root = g_trace_root;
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

static std::string raw_string(const char *buf, uint32_t len, uint32_t max)
{
	if (len > max)
		len = max;
	return std::string(buf, buf + len);
}

static int handle_raw(void *ctx, void *data, size_t data_sz)
{
	(void)ctx;
	if (data_sz != sizeof(struct orangefs_raw_event))
		return 0;
	g_raw_buf.push_back(*(const struct orangefs_raw_event *)data);
	return 0;
}

static void process_raw_events(void)
{
	g_raw_count += g_raw_buf.size();
	for (const auto &r : g_raw_buf) {
		std::string raw_p = raw_string(r.path, r.path_len, ORANGEFS_TRACE_PATH_MAX);
		std::string norm_p;
		if (!normalize_trace_path(raw_p, norm_p)) {
			g_out_of_root++;
			continue;
		}
		if (r.pid == 0) {
			/* Linux FUSE legitimately sends ctx.pid == 0 on
			 * kernel-initiated/async FUSE_RELEASE after process exit;
			 * keep it separate from real caller-PID attribution loss. */
			if (r.func_id == OFS_FUNC_RELEASE)
				g_kernel_release_zero_pid++;
			else
				g_missing_pid++;
			continue;
		}
		if (r.func_id == OFS_FUNC_LOOKUP &&
		    (norm_p.empty() || (r.truncated & 1u) != 0)) {
			g_drop_lookup++;
			continue;
		}

		std::string norm_p2;
		uint32_t trunc = r.truncated;
		if (r.func_id == OFS_FUNC_RENAME) {
			std::string raw_p2 = raw_string(
				r.path2, r.path2_len, ORANGEFS_TRACE_PATH_MAX);
			if (!normalize_trace_path(raw_p2, norm_p2)) {
				g_path2_out_of_root++;
				continue;
			}
		} else if (r.func_id == OFS_FUNC_SYMLINK) {
			/* Symlink target is raw payload, not stripped by trace_root. */
			norm_p2 = raw_string(r.path2, r.path2_len, ORANGEFS_TRACE_PATH_MAX);
		}

		if (g_final_events.size() >= MAX_ORANGEFS_TRACE_EVENTS) {
			g_dropped_events++;
			continue;
		}

		struct orangefs_trace_event ev = {};
		ev.timestamp = r.ts;
		ev.entry_ts = r.entry_ts;
		ev.func_id = r.func_id;
		ev.ret = r.ret;
		ev.nodeid = 0;
		ev.unique = g_next_unique++;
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

		g_final_events.push_back(ev);
		g_final_pids.push_back(r.pid);
		g_final_gpids.push_back(r.gpid);
	}
	g_raw_buf.clear();
}

static void write_events(void)
{
	g_final_count = g_final_events.size();
	if (!g_out)
		return;
	for (size_t i = 0; i < g_final_events.size(); i++) {
		const auto &ev = g_final_events[i];
		uint32_t pid = i < g_final_pids.size() ? g_final_pids[i] : 0;
		uint32_t gpid = i < g_final_gpids.size() ? g_final_gpids[i] : 0;
		fprintf(g_out,
			"{\"pid\":%u,\"gpid\":%u,\"prog_idx\":0,\"func_id\":%u,"
			"\"ts_ns\":%llu,\"entry_ts_ns\":%llu,\"ret\":%d,"
			"\"ino\":0,\"entry_ino\":0,\"off\":%llu,\"size\":%llu,"
			"\"mode\":%u,\"truncated\":%u,\"nodeid\":%llu,\"unique\":%llu,"
			"\"path\":",
			pid, gpid, ev.func_id,
			(unsigned long long)ev.timestamp,
			(unsigned long long)ev.entry_ts,
			ev.ret,
			(unsigned long long)ev.off,
			(unsigned long long)ev.size,
			ev.mode, ev.truncated,
			(unsigned long long)ev.nodeid,
			(unsigned long long)ev.unique);
		write_json_str(g_out, ev.path, ev.path_len);
		fputs(",\"path2\":", g_out);
		write_json_str(g_out, ev.path2, ev.path2_len);
		fputs(",\"xattr\":\"\"}\n", g_out);
	}
	fflush(g_out);
}

/* ── libelf symbol -> file offset (checks .symtab and .dynsym) ── */
struct symbol_offset {
	const char *name;
	uint64_t st_value;
	uint64_t file_offset;
	bool found;
};

static bool find_symbol_offsets(const char *path, struct symbol_offset *syms,
				size_t nsyms, bool quiet_missing)
{
	int fd = -1;
	Elf *elf = nullptr;
	Elf_Scn *scn = nullptr;
	size_t phnum = 0;
	bool ok = false;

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

static bool attach_one(struct bpf_program *prog, bool ret, const char *path,
		       uint64_t offset)
{
	if (!prog) {
		fprintf(stderr, "orangefs_trace: missing BPF program\n");
		return false;
	}
	struct bpf_link *link = bpf_program__attach_uprobe(
		prog, ret, -1, path, offset);
	long err = bpf_ptr_err(link);
	if (err) {
		fprintf(stderr,
			"orangefs_trace: attach %s ret=%d off=0x%llx failed: %s\n",
			path, ret ? 1 : 0, (unsigned long long)offset,
			strerror((int)-err));
		return false;
	}
	g_links.push_back(link);
	return true;
}

static void destroy_all(void)
{
	for (auto *link : g_links) {
		if (link)
			bpf_link__destroy(link);
	}
	g_links.clear();
	if (g_rb) {
		ring_buffer__free(g_rb);
		g_rb = nullptr;
	}
	if (g_obj) {
		bpf_object__close(g_obj);
		g_obj = nullptr;
	}
	g_events_map = nullptr;
	g_drop_map = nullptr;
}

struct pvfs_hook_spec {
	const char *sym_name;
	const char *prog_name;
};

static const struct pvfs_hook_spec kPvfsHooks[] = {
	{"pvfs_fuse_getattr", "ofs_getattr"},
	{"pvfs_fuse_fgetattr", "ofs_fgetattr"},
	{"pvfs_fuse_readlink", "ofs_readlink"},
	{"pvfs_fuse_mkdir", "ofs_mkdir"},
	{"pvfs_fuse_unlink", "ofs_unlink"},
	{"pvfs_fuse_rmdir", "ofs_rmdir"},
	{"pvfs_fuse_symlink", "ofs_symlink"},
	{"pvfs_fuse_rename", "ofs_rename"},
	{"pvfs_fuse_chmod", "ofs_chmod"},
	{"pvfs_fuse_chown", "ofs_chown"},
	{"pvfs_fuse_utime", "ofs_utime"},
	{"pvfs_fuse_truncate", "ofs_truncate"},
	{"pvfs_fuse_open", "ofs_open"},
	{"pvfs_fuse_create", "ofs_create"},
	{"pvfs_fuse_read", "ofs_read"},
	{"pvfs_fuse_write", "ofs_write"},
	{"pvfs_fuse_release", "ofs_release"},
	{"pvfs_fuse_fsync", "ofs_fsync"},
	{"pvfs_fuse_readdir", "ofs_readdir"},
};

static std::string default_bpf_path(void)
{
	char exe[4096];
	ssize_t n = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
	if (n <= 0)
		return "";
	exe[n] = '\0';
	std::string p(exe);
	size_t slash = p.rfind('/');
	if (slash == std::string::npos)
		return "";
	return p.substr(0, slash) + "/../bpf/orangefs/orangefs_trace.bpf.o";
}

static void on_signal(int sig)
{
	(void)sig;
	g_stopping = 1;
}

static void usage(void)
{
	fprintf(stderr,
		"usage: horcrux-trace-ofs [--pvfs2fuse PATH] [--ucov-so PATH] "
		"[--libfuse-so PATH] [--bpf PATH] --out PATH "
		"[--trace-root ROOT] [--ready PATH] [--stats PATH]\n");
}

int main(int argc, char **argv)
{
	std::string pvfs2fuse_path = "/opt/orangefs/bin/pvfs2fuse";
	std::string ucov_so_path = "/usr/local/lib/libucov.so";
	std::string libfuse_so_path = "/lib/x86_64-linux-gnu/libfuse.so.2";
	std::string bpf_path;
	std::string out_path;
	std::string ready_path;
	std::string stats_path;

	if (const char *env_out = getenv("HORCRUX_TRACE_OUT"))
		out_path = env_out;

	for (int i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "--pvfs2fuse") && i + 1 < argc) {
			pvfs2fuse_path = argv[++i];
		} else if (!strcmp(argv[i], "--ucov-so") && i + 1 < argc) {
			ucov_so_path = argv[++i];
		} else if (!strcmp(argv[i], "--libfuse-so") && i + 1 < argc) {
			libfuse_so_path = argv[++i];
		} else if (!strcmp(argv[i], "--bpf") && i + 1 < argc) {
			bpf_path = argv[++i];
		} else if (!strcmp(argv[i], "--out") && i + 1 < argc) {
			out_path = argv[++i];
		} else if (!strcmp(argv[i], "--trace-root") && i + 1 < argc) {
			g_trace_root = trim_trace_root(argv[++i]);
		} else if (!strcmp(argv[i], "--ready") && i + 1 < argc) {
			ready_path = argv[++i];
		} else if (!strcmp(argv[i], "--stats") && i + 1 < argc) {
			stats_path = argv[++i];
		} else {
			usage();
			return 2;
		}
	}

	if (out_path.empty()) {
		usage();
		return 2;
	}
	if (bpf_path.empty())
		bpf_path = default_bpf_path();
	if (bpf_path.empty()) {
		fprintf(stderr, "orangefs_trace: cannot resolve default --bpf path\n");
		return 1;
	}

	g_out = fopen(out_path.c_str(), "w");
	if (!g_out) {
		fprintf(stderr, "orangefs_trace: open %s failed: %s\n",
			out_path.c_str(), strerror(errno));
		return 1;
	}

	constexpr size_t kNumPvfs = sizeof(kPvfsHooks) / sizeof(kPvfsHooks[0]);
	struct symbol_offset pvfs_syms[kNumPvfs];
	for (size_t i = 0; i < kNumPvfs; i++) {
		pvfs_syms[i] = {kPvfsHooks[i].sym_name, 0, 0, false};
	}
	if (!find_symbol_offsets(pvfs2fuse_path.c_str(), pvfs_syms, kNumPvfs, false)) {
		fclose(g_out);
		return 1;
	}

	struct symbol_offset ucov_syms[] = {
		{"__ucov_start", 0, 0, false},
		{"__ucov_stop", 0, 0, false},
	};
	if (!find_symbol_offsets(ucov_so_path.c_str(), ucov_syms, 2, false)) {
		fprintf(stderr,
			"orangefs_trace: __ucov_start/__ucov_stop required in %s "
			"for Horcrux caller PID matching\n",
			ucov_so_path.c_str());
		fclose(g_out);
		return 1;
	}

	struct symbol_offset libfuse_syms[] = {
		{"fuse_lib_lookup", 0, 0, false},
	};
	bool has_libfuse_lookup =
		!libfuse_so_path.empty() &&
		find_symbol_offsets(libfuse_so_path.c_str(), libfuse_syms, 1, true);

	g_obj = bpf_object__open_file(bpf_path.c_str(), nullptr);
	long obj_err = bpf_ptr_err(g_obj);
	if (obj_err) {
		g_obj = nullptr;
		fprintf(stderr, "orangefs_trace: BPF open failed (%s): %s\n",
			bpf_path.c_str(), strerror((int)-obj_err));
		destroy_all();
		fclose(g_out);
		return 1;
	}
	if (bpf_object__load(g_obj) != 0) {
		fprintf(stderr, "orangefs_trace: BPF load failed (%s): %s\n",
			bpf_path.c_str(), strerror(errno));
		destroy_all();
		fclose(g_out);
		return 1;
	}

	g_events_map = bpf_object__find_map_by_name(g_obj, "ofs_events");
	g_drop_map = bpf_object__find_map_by_name(g_obj, "ofs_drop_count");
	if (!g_events_map) {
		fprintf(stderr, "orangefs_trace: ofs_events ringbuf missing\n");
		destroy_all();
		fclose(g_out);
		return 1;
	}
	g_rb = ring_buffer__new(bpf_map__fd(g_events_map), handle_raw, nullptr, nullptr);
	long rb_err = bpf_ptr_err(g_rb);
	if (rb_err) {
		g_rb = nullptr;
		fprintf(stderr, "orangefs_trace: ring_buffer__new failed: %s\n",
			strerror((int)-rb_err));
		destroy_all();
		fclose(g_out);
		return 1;
	}

	struct bpf_program *p_ret =
		bpf_object__find_program_by_name(g_obj, "ofs_common_ret");
	struct bpf_program *p_ucov_start =
		bpf_object__find_program_by_name(g_obj, "ofs_ucov_start");
	struct bpf_program *p_ucov_stop =
		bpf_object__find_program_by_name(g_obj, "ofs_ucov_stop");

	if (!attach_one(p_ucov_stop, false, ucov_so_path.c_str(),
			ucov_syms[1].file_offset) ||
	    !attach_one(p_ucov_start, false, ucov_so_path.c_str(),
			ucov_syms[0].file_offset)) {
		destroy_all();
		fclose(g_out);
		return 1;
	}

	g_lookup_split = false;
	if (has_libfuse_lookup) {
		struct bpf_program *p_lk_en = bpf_object__find_program_by_name(
			g_obj, "ofs_lookup_enter");
		struct bpf_program *p_lk_ex = bpf_object__find_program_by_name(
			g_obj, "ofs_lookup_exit");
		size_t before = g_links.size();
		/* Attach uretprobe before entry uprobe so an in-flight lookup
		 * cannot leave a stale ofs_in_lookup entry behind. */
		if (!attach_one(p_lk_ex, true, libfuse_so_path.c_str(),
				libfuse_syms[0].file_offset) ||
		    !attach_one(p_lk_en, false, libfuse_so_path.c_str(),
				libfuse_syms[0].file_offset)) {
			while (g_links.size() > before) {
				bpf_link__destroy(g_links.back());
				g_links.pop_back();
			}
			fprintf(stderr,
				"orangefs_trace: warning: fuse_lib_lookup attach failed; "
				"continuing without LOOKUP/GETATTR split\n");
		} else {
			g_lookup_split = true;
		}
	} else {
		fprintf(stderr,
			"orangefs_trace: warning: fuse_lib_lookup not found in %s; "
			"pvfs_fuse_getattr will emit GETATTR only\n",
			libfuse_so_path.c_str());
	}

	for (size_t i = 0; i < kNumPvfs; i++) {
		struct bpf_program *prog = bpf_object__find_program_by_name(
			g_obj, kPvfsHooks[i].prog_name);
		/* Attach uretprobe before entry uprobe so a request entering
		 * between the two attaches cannot wedge single-threaded
		 * pvfs2fuse tracing. */
		if (!attach_one(p_ret, true, pvfs2fuse_path.c_str(),
				pvfs_syms[i].file_offset) ||
		    !attach_one(prog, false, pvfs2fuse_path.c_str(),
				pvfs_syms[i].file_offset)) {
			destroy_all();
			fclose(g_out);
			return 1;
		}
	}

	signal(SIGINT, on_signal);
	signal(SIGTERM, on_signal);

	if (write_ready_status(ready_path.c_str(), 1, (int)g_links.size()) != 0) {
		fprintf(stderr, "orangefs_trace: write ready status failed\n");
		destroy_all();
		fclose(g_out);
		return 1;
	}

	while (!g_stopping) {
		ring_buffer__consume(g_rb);
		process_raw_events();
		usleep(10000);
	}

	/* Final drain after workload finishes. */
	ring_buffer__consume(g_rb);
	process_raw_events();
	write_events();
	if (write_stats_file(stats_path.c_str()) != 0)
		fprintf(stderr, "orangefs_trace: write stats failed\n");

	destroy_all();
	fclose(g_out);
	g_out = nullptr;
	return 0;
}
