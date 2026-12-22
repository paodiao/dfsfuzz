// SPDX-License-Identifier: GPL-2.0
/*
 * horcrux-cov-server — NFS server remote KCOV collector.
 *
 * Each remote handle is owned by its own thread: Linux KCOV allows only one
 * KCOV_REMOTE_ENABLE per task, and KCOV_DISABLE must be issued by the same
 * task that enabled it.  This mirrors the executor's run_one_remote_cover()
 * model.
 *
 * Modes:
 *   --out <file> [--ready <file>]             one-shot collector
 *   --daemon --socket <path> --ready <file>   persistent socket daemon
 *       [--pid-file <file>]
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/ioctl.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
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
#define PROTOCOL_VERSION 1
#define MAX_LINE 8192
#define MAX_PATH_LEN 4096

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

struct remote_handle {
	int idx;
	int fd;
	uint64_t *area;
	int thread_created;
	int stop;
	int error;
	pthread_t thread;
};

static struct remote_handle handles[KCOV_HANDLES];
static pthread_mutex_t pool_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t pool_cond = PTHREAD_COND_INITIALIZER;
static int startup_done;
static int startup_errors;
static volatile sig_atomic_t stopping;

static void on_signal(int sig)
{
	(void)sig;
	stopping = 1;
}

static void install_signals(void)
{
	struct sigaction sa;
	memset(&sa, 0, sizeof(sa));
	sa.sa_handler = on_signal;
	sigemptyset(&sa.sa_mask);
	sa.sa_flags = 0;
	sigaction(SIGINT, &sa, NULL);
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGHUP, &sa, NULL);
	sigaction(SIGQUIT, &sa, NULL);
	signal(SIGPIPE, SIG_IGN);
}

static int open_handle(struct remote_handle *h)
{
	int fd = open(KCOV_PATH, O_RDWR | O_CLOEXEC);
	if (fd < 0)
		return -1;
	if (ioctl(fd, KCOV_INIT_TRACE, (unsigned long)KCOV_AREA_SIZE) < 0) {
		int saved = errno;
		close(fd);
		errno = saved;
		return -1;
	}
	uint64_t *area = mmap(NULL,
			      (size_t)KCOV_AREA_SIZE * sizeof(uint64_t),
			      PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (area == MAP_FAILED) {
		int saved = errno;
		close(fd);
		errno = saved;
		return -1;
	}
	struct kcov_remote_arg arg;
	memset(&arg, 0, sizeof(arg));
	arg.trace_mode = KCOV_TRACE_PC;
	arg.area_size = KCOV_AREA_SIZE;
	arg.num_handles = 0;
	arg.common_handle = KCOV_SUBSYSTEM_COMMON | (KCOV_HANDLE_BASE + h->idx);
	if (ioctl(fd, KCOV_REMOTE_ENABLE, &arg) < 0) {
		int saved = errno;
		munmap(area, (size_t)KCOV_AREA_SIZE * sizeof(uint64_t));
		close(fd);
		errno = saved;
		return -1;
	}
	area[0] = 0;
	h->fd = fd;
	h->area = area;
	return 0;
}

static void close_handle(struct remote_handle *h)
{
	if (h->fd >= 0) {
		ioctl(h->fd, KCOV_DISABLE, 0);
		h->fd = -1;
	}
	if (h->area) {
		munmap(h->area, (size_t)KCOV_AREA_SIZE * sizeof(uint64_t));
		h->area = NULL;
	}
}

static void *owner_thread(void *arg)
{
	struct remote_handle *h = arg;
	int err = 0;
	if (open_handle(h) < 0)
		err = errno ? errno : EIO;
	pthread_mutex_lock(&pool_lock);
	h->error = err;
	if (err) {
		startup_errors++;
		fprintf(stderr,
			"horcrux-cov-server: enable handle %d failed: %s\n",
			KCOV_HANDLE_BASE + h->idx, strerror(err));
	} else {
		while (!h->stop)
			pthread_cond_wait(&pool_cond, &pool_lock);
	}
	startup_done++;
	pthread_cond_broadcast(&pool_cond);
	pthread_mutex_unlock(&pool_lock);
	if (!err)
		close_handle(h);
	return NULL;
}

static void stop_and_join_handles(int launched)
{
	pthread_mutex_lock(&pool_lock);
	for (int i = 0; i < launched; i++) {
		if (handles[i].thread_created)
			handles[i].stop = 1;
	}
	pthread_cond_broadcast(&pool_cond);
	pthread_mutex_unlock(&pool_lock);
	for (int i = 0; i < launched; i++) {
		if (!handles[i].thread_created)
			continue;
		pthread_join(handles[i].thread, NULL);
		handles[i].thread_created = 0;
	}
}

static int start_handle_pool(void)
{
	pthread_attr_t attr;
	sigset_t block, oldmask;
	int launched = 0;

	memset(handles, 0, sizeof(handles));
	startup_done = 0;
	startup_errors = 0;
	for (int i = 0; i < KCOV_HANDLES; i++) {
		handles[i].idx = i;
		handles[i].fd = -1;
		handles[i].area = NULL;
	}

	sigemptyset(&block);
	sigaddset(&block, SIGINT);
	sigaddset(&block, SIGTERM);
	sigaddset(&block, SIGHUP);
	sigaddset(&block, SIGQUIT);
	pthread_sigmask(SIG_BLOCK, &block, &oldmask);
	pthread_attr_init(&attr);
	pthread_attr_setstacksize(&attr, 256 * 1024);

	for (int i = 0; i < KCOV_HANDLES; i++) {
		int rc = pthread_create(&handles[i].thread, &attr,
					owner_thread, &handles[i]);
		if (rc != 0) {
			pthread_mutex_lock(&pool_lock);
			startup_errors++;
			pthread_mutex_unlock(&pool_lock);
			fprintf(stderr,
				"horcrux-cov-server: pthread_create %d failed: %s\n",
				i, strerror(rc));
			break;
		}
		handles[i].thread_created = 1;
		launched++;
	}
	pthread_attr_destroy(&attr);
	pthread_sigmask(SIG_SETMASK, &oldmask, NULL);

	pthread_mutex_lock(&pool_lock);
	while (startup_done < launched)
		pthread_cond_wait(&pool_cond, &pool_lock);
	int errors = startup_errors;
	pthread_mutex_unlock(&pool_lock);

	if (launched != KCOV_HANDLES || errors) {
		stop_and_join_handles(launched);
		return -1;
	}
	return 0;
}

static void reset_all(void)
{
	for (int i = 0; i < KCOV_HANDLES; i++) {
		if (handles[i].area)
			handles[i].area[0] = 0;
	}
	struct timespec ts = { .tv_sec = 0, .tv_nsec = 1000000 };
	nanosleep(&ts, NULL);
	for (int i = 0; i < KCOV_HANDLES; i++) {
		if (handles[i].area)
			handles[i].area[0] = 0;
	}
}

static int collect_to_file(const char *out_path, uint64_t round_id)
{
	const uint64_t max_pcs = KCOV_AREA_SIZE - 1;
	uint64_t *tmp = malloc((size_t)max_pcs * sizeof(uint64_t));
	if (!tmp) {
		errno = ENOMEM;
		return -1;
	}
	char tmp_path[MAX_PATH_LEN];
	if (snprintf(tmp_path, sizeof(tmp_path), "%s.tmp.%ld",
		     out_path, (long)getpid()) >= (int)sizeof(tmp_path)) {
		free(tmp);
		errno = ENAMETOOLONG;
		return -1;
	}
	FILE *out = fopen(tmp_path, "w");
	if (!out) {
		int saved = errno;
		free(tmp);
		errno = saved;
		return -1;
	}
	int ok = 1;
	for (int i = 0; i < KCOV_HANDLES; i++) {
		struct remote_handle *h = &handles[i];
		uint64_t count = h->area ? h->area[0] : 0;
		int truncated = count >= max_pcs;
		if (count > max_pcs)
			count = max_pcs;
		for (uint64_t j = 0; j < count; j++)
			tmp[j] = h->area[j + 1];
		if (h->area)
			h->area[0] = 0;
		if (fprintf(out,
			    "{\"round_id\":%llu,\"client\":-1,"
			    "\"source\":\"kcov-server\",\"handle\":%d,"
			    "\"truncated\":%s,\"pcs\":[",
			    (unsigned long long)round_id,
			    KCOV_HANDLE_BASE + h->idx,
			    truncated ? "true" : "false") < 0) {
			ok = 0;
			break;
		}
		for (uint64_t j = 0; j < count; j++) {
			if (fprintf(out, "%s%llu", j ? "," : "",
				    (unsigned long long)tmp[j]) < 0) {
				ok = 0;
				break;
			}
		}
		if (!ok)
			break;
		if (fputs("]}\n", out) == EOF) {
			ok = 0;
			break;
		}
	}
	if (ok && fflush(out) != 0)
		ok = 0;
	if (fclose(out) != 0)
		ok = 0;
	if (!ok) {
		unlink(tmp_path);
		free(tmp);
		return -1;
	}
	if (rename(tmp_path, out_path) != 0) {
		int saved = errno;
		unlink(tmp_path);
		free(tmp);
		errno = saved;
		return -1;
	}
	free(tmp);
	return 0;
}

static int write_ready_status(const char *path, int ready, int enabled,
			      const char *mode, const char *error)
{
	char tmp[MAX_PATH_LEN];
	if (!path || !*path)
		return 0;
	if (snprintf(tmp, sizeof(tmp), "%s.tmp.%ld", path,
		     (long)getpid()) >= (int)sizeof(tmp))
		return -1;
	FILE *f = fopen(tmp, "w");
	if (!f)
		return -1;
	int ok = fprintf(f,
		"{\"ready\":%s,\"enabled_handles\":%d,\"protocol\":%d,"
		"\"mode\":\"%s\"%s%s%s}\n",
		ready ? "true" : "false", enabled, PROTOCOL_VERSION, mode,
		(error && *error) ? ",\"error\":\"" : "",
		(error && *error) ? error : "",
		(error && *error) ? "\"" : "") > 0;
	if (fclose(f) != 0)
		ok = 0;
	if (ok && rename(tmp, path) != 0)
		ok = 0;
	if (!ok)
		unlink(tmp);
	return ok ? 0 : -1;
}

static int write_pid_file(const char *path)
{
	char tmp[MAX_PATH_LEN];
	if (!path || !*path)
		return 0;
	if (snprintf(tmp, sizeof(tmp), "%s.tmp.%ld", path,
		     (long)getpid()) >= (int)sizeof(tmp))
		return -1;
	FILE *f = fopen(tmp, "w");
	if (!f)
		return -1;
	int ok = fprintf(f, "%ld\n", (long)getpid()) > 0;
	if (fclose(f) != 0)
		ok = 0;
	if (ok && rename(tmp, path) != 0)
		ok = 0;
	if (!ok)
		unlink(tmp);
	return ok ? 0 : -1;
}

static int send_all(int fd, const char *buf, size_t len)
{
	while (len > 0) {
		ssize_t n = send(fd, buf, len, MSG_NOSIGNAL);
		if (n < 0) {
			if (errno == EINTR)
				continue;
			return -1;
		}
		buf += n;
		len -= (size_t)n;
	}
	return 0;
}

static void send_error(int fd, const char *cmd, const char *message,
		       int err)
{
	char buf[512];
	if (err)
		snprintf(buf, sizeof(buf),
			 "{\"ok\":false,\"cmd\":\"%s\",\"protocol\":%d,"
			 "\"error\":\"%s\",\"errno\":%d}\n",
			 cmd, PROTOCOL_VERSION, message, err);
	else
		snprintf(buf, sizeof(buf),
			 "{\"ok\":false,\"cmd\":\"%s\",\"protocol\":%d,"
			 "\"error\":\"%s\"}\n",
			 cmd, PROTOCOL_VERSION, message);
	send_all(fd, buf, strlen(buf));
}

static int handle_command(int fd, char *line)
{
	size_t len = strlen(line);
	if (len > 0 && line[len - 1] == '\r')
		line[len - 1] = '\0';
	if (strcmp(line, "RESET") == 0) {
		reset_all();
		const char *reply =
			"{\"ok\":true,\"cmd\":\"reset\",\"protocol\":1,"
			"\"enabled_handles\":100}\n";
		send_all(fd, reply, strlen(reply));
		return 0;
	}
	if (strcmp(line, "STOP") == 0) {
		const char *reply =
			"{\"ok\":true,\"cmd\":\"stop\",\"protocol\":1}\n";
		send_all(fd, reply, strlen(reply));
		stopping = 1;
		return 1;
	}
	if (strncmp(line, "COLLECT ", 8) == 0) {
		char *p = line + 8;
		char *end = NULL;
		errno = 0;
		unsigned long long rid = strtoull(p, &end, 10);
		if (errno || end == p || *end != ' ' || end[1] == '\0') {
			send_error(fd, "collect", "invalid collect arguments", 0);
			return 0;
		}
		const char *path = end + 1;
		if (strlen(path) >= MAX_PATH_LEN) {
			send_error(fd, "collect", "output path too long", 0);
			return 0;
		}
		if (collect_to_file(path, (uint64_t)rid) != 0) {
			int saved = errno ? errno : EIO;
			send_error(fd, "collect", "write failed", saved);
			return 0;
		}
		char reply[256];
		snprintf(reply, sizeof(reply),
			 "{\"ok\":true,\"cmd\":\"collect\",\"protocol\":%d,"
			 "\"round_id\":%llu,\"handles\":%d}\n",
			 PROTOCOL_VERSION, rid, KCOV_HANDLES);
		send_all(fd, reply, strlen(reply));
		return 0;
	}
	send_error(fd, "unknown", "unknown command", 0);
	return 0;
}

static void serve_client(int fd)
{
	char line[MAX_LINE];
	size_t used = 0;
	while (!stopping) {
		struct pollfd pfd = { .fd = fd, .events = POLLIN };
		int rc = poll(&pfd, 1, 1000);
		if (rc < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		if (rc == 0)
			continue;
		if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL))
			break;
		if (!(pfd.revents & POLLIN))
			continue;
		char chunk[1024];
		ssize_t n = recv(fd, chunk, sizeof(chunk), 0);
		if (n < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		if (n == 0)
			break;
		for (ssize_t i = 0; i < n; i++) {
			char c = chunk[i];
			if (c == '\n') {
				line[used] = '\0';
				used = 0;
				if (handle_command(fd, line))
					return;
				continue;
			}
			if (used + 1 >= sizeof(line)) {
				send_error(fd, "unknown", "line too long", 0);
				return;
			}
			line[used++] = c;
		}
	}
}

static int same_socket_inode(const char *path, const struct stat *st)
{
	struct stat cur;
	if (!path || !*path || !st)
		return 0;
	if (lstat(path, &cur) != 0)
		return 0;
	return cur.st_dev == st->st_dev && cur.st_ino == st->st_ino;
}

static void unlink_owned_socket(const char *path, const struct stat *st)
{
	if (same_socket_inode(path, st))
		unlink(path);
}

static int create_unix_socket(const char *path, struct stat *socket_stat)
{
	struct sockaddr_un addr;
	if (!path || !*path || strlen(path) >= sizeof(addr.sun_path)) {
		fprintf(stderr, "horcrux-cov-server: invalid socket path\n");
		return -1;
	}
	memset(&addr, 0, sizeof(addr));
	addr.sun_family = AF_UNIX;
	strncpy(addr.sun_path, path, sizeof(addr.sun_path) - 1);
	if (access(path, F_OK) == 0) {
		struct stat before;
		int have_before = lstat(path, &before) == 0;
		int probe = socket(AF_UNIX,
				   SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC,
				   0);
		if (probe < 0)
			return -1;
		int rc = connect(probe, (struct sockaddr *)&addr, sizeof(addr));
		int saved = errno;
		close(probe);
		if (rc == 0 || saved == EINPROGRESS || saved == EAGAIN ||
		    saved == EWOULDBLOCK) {
			fprintf(stderr,
				"horcrux-cov-server: socket already active: %s\n",
				path);
			errno = EADDRINUSE;
			return -1;
		}
		if (saved == ENOENT) {
			/* Path vanished between access() and connect(); retry bind. */
		} else if (saved == ECONNREFUSED) {
			struct stat after;
			if (!have_before || lstat(path, &after) != 0 ||
			    before.st_dev != after.st_dev ||
			    before.st_ino != after.st_ino) {
				fprintf(stderr,
					"horcrux-cov-server: socket changed during "
					"stale cleanup: %s\n", path);
				errno = EADDRINUSE;
				return -1;
			}
			if (unlink(path) != 0 && errno != ENOENT) {
				int unlink_err = errno;
				fprintf(stderr,
					"horcrux-cov-server: cannot remove stale "
					"socket %s: %s\n", path,
					strerror(unlink_err));
				errno = unlink_err;
				return -1;
			}
		} else {
			fprintf(stderr,
				"horcrux-cov-server: socket probe %s failed: %s\n",
				path, strerror(saved));
			errno = saved;
			return -1;
		}
	}
	int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
	if (fd < 0)
		return -1;
	if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
		int saved = errno;
		close(fd);
		errno = saved;
		return -1;
	}
	if (lstat(path, socket_stat) != 0) {
		int saved = errno;
		close(fd);
		unlink(path);
		errno = saved;
		return -1;
	}
	if (chmod(path, 0600) < 0) {
		/* Best effort; bind may still have restrictive umask. */
	}
	if (listen(fd, 1) < 0) {
		int saved = errno;
		close(fd);
		unlink_owned_socket(path, socket_stat);
		errno = saved;
		return -1;
	}
	return fd;
}

static int run_daemon(const char *socket_path, const char *ready_path,
		      const char *pid_path)
{
	pid_t parent = getppid();
	struct stat socket_stat;
	memset(&socket_stat, 0, sizeof(socket_stat));
	if (prctl(PR_SET_PDEATHSIG, SIGTERM) < 0)
		fprintf(stderr, "horcrux-cov-server: PR_SET_PDEATHSIG failed: %s\n",
			strerror(errno));
	if (getppid() != parent) {
		write_ready_status(ready_path, 0, 0, "daemon",
				   "parent exited during startup");
		return 1;
	}
	install_signals();
	int listen_fd = create_unix_socket(socket_path, &socket_stat);
	if (listen_fd < 0) {
		fprintf(stderr, "horcrux-cov-server: socket %s failed: %s\n",
			socket_path, strerror(errno));
		write_ready_status(ready_path, 0, 0, "daemon",
				   "socket setup failed");
		return 1;
	}
	if (start_handle_pool() != 0) {
		write_ready_status(ready_path, 0, 0, "daemon",
				   "KCOV enable failed");
		close(listen_fd);
		unlink_owned_socket(socket_path, &socket_stat);
		return 1;
	}
	if (pid_path && *pid_path && write_pid_file(pid_path) != 0)
		fprintf(stderr, "horcrux-cov-server: pid file write failed: %s\n",
			strerror(errno));
	if (write_ready_status(ready_path, 1, KCOV_HANDLES, "daemon", NULL) != 0) {
		fprintf(stderr, "horcrux-cov-server: ready file write failed\n");
		stop_and_join_handles(KCOV_HANDLES);
		close(listen_fd);
		if (pid_path && *pid_path)
			unlink(pid_path);
		unlink_owned_socket(socket_path, &socket_stat);
		return 1;
	}
	while (!stopping) {
		struct pollfd pfd = { .fd = listen_fd, .events = POLLIN };
		int rc = poll(&pfd, 1, 1000);
		if (rc < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		if (rc == 0)
			continue;
		int client = accept4(listen_fd, NULL, NULL, SOCK_CLOEXEC);
		if (client < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		serve_client(client);
		close(client);
	}
	close(listen_fd);
	/* Disable/close KCOV handles before removing the socket so a
	 * subsequent daemon cannot race with still-registered handles.
	 * Remove pid before socket: Python waits for socket disappearance as
	 * the completion signal for the whole cleanup. */
	stop_and_join_handles(KCOV_HANDLES);
	if (pid_path && *pid_path)
		unlink(pid_path);
	unlink_owned_socket(socket_path, &socket_stat);
	return 0;
}

static int run_oneshot(const char *out_path, const char *ready_path)
{
	install_signals();
	if (start_handle_pool() != 0) {
		write_ready_status(ready_path, 0, 0, "oneshot",
				   "KCOV enable failed");
		return 1;
	}
	if (write_ready_status(ready_path, 1, KCOV_HANDLES, "oneshot",
			       NULL) != 0)
		fprintf(stderr, "horcrux-cov-server: ready file write failed\n");
	while (!stopping)
		pause();
	int rc = collect_to_file(out_path, 0) == 0 ? 0 : 1;
	stop_and_join_handles(KCOV_HANDLES);
	return rc;
}

int main(int argc, char **argv)
{
	const char *out_path = NULL;
	const char *ready_path = NULL;
	const char *socket_path = NULL;
	const char *pid_path = NULL;
	int daemon_mode = 0;
	for (int i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "--out") && i + 1 < argc)
			out_path = argv[++i];
		else if (!strcmp(argv[i], "--ready") && i + 1 < argc)
			ready_path = argv[++i];
		else if (!strcmp(argv[i], "--socket") && i + 1 < argc)
			socket_path = argv[++i];
		else if (!strcmp(argv[i], "--pid-file") && i + 1 < argc)
			pid_path = argv[++i];
		else if (!strcmp(argv[i], "--daemon"))
			daemon_mode = 1;
	}
	if (daemon_mode) {
		if (!socket_path) {
			fprintf(stderr,
				"usage: horcrux-cov-server --daemon --socket <path> "
				"--ready <path> [--pid-file <path>]\n");
			return 2;
		}
		return run_daemon(socket_path, ready_path, pid_path);
	}
	if (!out_path) {
		fprintf(stderr,
			"usage: horcrux-cov-server --out <server.kcov.jsonl> "
			"[--ready <path>]\n");
		return 2;
	}
	return run_oneshot(out_path, ready_path);
}
