/*
 * Entry point from instrumented code.
 * This is called once per basic-block/edge.
 */
#define _GNU_SOURCE         /* See feature_test_macros(7) */
#include <sys/mman.h>
#include <unistd.h>
#include <sys/types.h>
#include <stdio.h>
#include <fcntl.h>
#include <sys/types.h>
#include <sys/shm.h>
#include <errno.h>
#include <string.h>
#include <pthread.h>
#include <stdlib.h>
#include <limits.h>

#include "userspace-kcov.h"

#include <sys/types.h>
#include <sys/socket.h>
#include <sys/ioctl.h>
#include <netinet/in.h>
#include <net/if.h>
#include <arpa/inet.h>
#include <stdatomic.h>

#ifdef __GNUC__
#define likely(x)       __builtin_expect(!!(x), 1)
#define unlikely(x)     __builtin_expect(!!(x), 0)
#else
#define likely(x)       (x)
#define unlikely(x)     (x)
#endif

#define MIN(x, y) ((x) < (y) ? (x) : (y))

#define notrace __attribute__((no_instrument_function))
#define _RET_IP_    (unsigned long)__builtin_return_address(0)
#define UCOV_CMP_SIZE(n)        ((n) << 1)
#define UCOV_WORDS_PER_CMP 4
#define UCOV_CMP_CONST          (1 << 0)
#define UCOV_TRACE_PC  0
#define UCOV_TRACE_CMP 1

typedef struct {
	unsigned long *area;
	int			  shmid;
}shm_info;

pthread_mutex_t cpy_mutex = PTHREAD_MUTEX_INITIALIZER;
pthread_mutex_t global_info_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t spec_init_mutex = PTHREAD_MUTEX_INITIALIZER;

#define shmInfoLen 300
static shm_info shm_infos[shmInfoLen];
static unsigned long *spec_areas[kMaxThreads] = {0};
static uint8_t  spec_areas_init = 0;
static int      spec_areas_cnt = 0;
static int      spec_fifo_err_logged = 0;

static __thread unsigned long *unspec_area = NULL, *dst_spec_area = NULL,
							  *spec_area = NULL, *tls_spec_area = NULL; //[2] = {0}; //AREA_SIZE
static __thread uint8_t unspec_init = 0;
static __thread int shmid = -1, cur_cnt = -1;
static __thread int program_id;
static notrace unsigned long canonicalize_ip(unsigned long ip) {
#ifdef CONFIG_RANDOMIZE_BASE
    ip -= kaslr_offset();
#endif
	ip ^= program_id;
    return ip;
}

static pthread_key_t key1, key2;
static pthread_once_t key1_once = PTHREAD_ONCE_INIT;
static pthread_once_t key2_once = PTHREAD_ONCE_INIT;
static int key1_ok = 0, key2_ok = 0;
static int value = 1, value2 = 2;
static int atexit_registered = 0;

static void notrace destr_fn(void *argv);
static void notrace free_tls_area(void *argv);

static int notrace ucov_debug_enabled(void) {
    static int cached = -1;
    int val = __atomic_load_n(&cached, __ATOMIC_RELAXED);
    if (val < 0) {
        const char *v = getenv("UCOV_DEBUG");
        val = (v && *v && strcmp(v, "0") != 0) ? 1 : 0;
        __atomic_store_n(&cached, val, __ATOMIC_RELAXED);
    }
    return val;
}

static void notrace init_key1(void) {
    int err = pthread_key_create(&key1, destr_fn);
    if (err != 0) {
        fprintf(stderr, "pthread_key_create key1 error %s\n", strerror(err));
        return;
    }
    key1_ok = 1;
}

static void notrace init_key2(void) {
    int err = pthread_key_create(&key2, free_tls_area);
    if (err != 0) {
        fprintf(stderr, "pthread_key_create key2 error %s\n", strerror(err));
        return;
    }
    key2_ok = 1;
}

static void notrace send_back_shmid(int id) {
    int fd2 = open(FIFONAME2, O_RDWR | O_NONBLOCK);
    if (fd2 < 0)
        return;
    (void)write(fd2, &id, sizeof(id));
    close(fd2);
}

void write_log(const char *out){
    int fd = open("/root/log", O_RDWR | O_CREAT | O_APPEND, 0600);
    if (fd < 0)
        return;
    (void)write(fd, out, strlen(out));
    close(fd);
}

int hashProgramName() {
	char commfname[100];
	char progName[100];
	snprintf(commfname, sizeof(commfname), "/proc/%d/comm", getpid());
	int fd = open(commfname, O_RDONLY);
	if (fd < 0)
		return 0;
	ssize_t n = read(fd, progName, sizeof(progName) - 1);
	close(fd);
	if (n <= 0)
		return 0;
    long long p = 31, m = 1e9 + 7;
    long long hash = 0;
    long long p_pow = 1;
    for(ssize_t i = 0; i < n; i++) {
        hash = (hash + (progName[i] - 'a' + 1) * p_pow) % m;
        p_pow = (p_pow * p) % m;
    }
    return (int)hash;
}

static void notrace destr_fn(void* argv){
	int saved_errno = errno;
	void *tmp = unspec_area;
	if (ucov_debug_enabled()) {
		fprintf(stderr, "destr_fn: before unspec_area == NULL, shmid %d, thread %d, pid %d\n", shmid, gettid(), getpid());
	}

	if (*(int *)argv == 1) {
		if (unspec_area){
	        unspec_area = NULL;
	        shmdt(tmp);

	        int should_return = 1;
	        pthread_mutex_lock(&global_info_mutex);
			if (cur_cnt >= 0 && cur_cnt < shmInfoLen) {
				if (shm_infos[cur_cnt].area == tmp &&
					shm_infos[cur_cnt].shmid == shmid) {
					shm_infos[cur_cnt].area = NULL;
				} else {
					should_return = 0;
				}
			}
	        pthread_mutex_unlock(&global_info_mutex);
			cur_cnt = -1;

	        if (should_return) {
	        	if (ucov_debug_enabled()) {
	        		fprintf(stderr, "destr_fn: executor send back shm %p shmid %d\n", tmp, shmid);
	        	}
	        	send_back_shmid(shmid);
	        }
    	}
	} else if (*(int *)argv == 2) {
		int to_return[shmInfoLen];
		int nret = 0;
		pthread_mutex_lock(&global_info_mutex);
		for(int i=0; i< shmInfoLen; i++) {
			if (shm_infos[i].area) {
				to_return[nret++] = shm_infos[i].shmid;
				shm_infos[i].area = NULL;
			}
		}
		pthread_mutex_unlock(&global_info_mutex);
		if (nret > 0) {
			int fd2 = open(FIFONAME2, O_RDWR | O_NONBLOCK);
			if (fd2 >= 0) {
				for (int i = 0; i < nret; i++) {
					(void)write(fd2, &to_return[i], sizeof(to_return[i]));
				}
				close(fd2);
			}
		}
	}
	errno = saved_errno;
}

static void notrace free_tls_area(void *argv){
	(void)argv;
	unsigned long *p = tls_spec_area;
	if (spec_area == p)
		spec_area = NULL;
	dst_spec_area = NULL;
	tls_spec_area = NULL;
	free(p);
}

static void notrace proc_exit(){
	if (ucov_debug_enabled())
		fprintf(stderr, "proc_exit destr_fn\n");
    destr_fn((void *)&value2);
}

unsigned long* search_area(unsigned long req_pid) {
	for (int i=0; i < kMaxThreads; i++) {
		unsigned long *area = __atomic_load_n(&spec_areas[i], __ATOMIC_ACQUIRE);
		if (!area) continue;
		volatile long int cur_pid = area[2];
		if (cur_pid == req_pid) {
			return area;
		}
	}
	return NULL;
}

static void ucov_move_area(int mode, void *dst_area, void *src_area) {
    uint64_t word_size = sizeof(unsigned long);
    uint64_t count_size, entry_size_log;
    uint64_t dst_len, src_len;
    void *dst_entries, *src_entries;
    uint64_t dst_occupied, dst_free, bytes_to_move, entries_moved;

    switch (mode) {
    case UCOV_TRACE_PC:
        dst_len = *(unsigned long *)dst_area;
        src_len = *(unsigned long *)src_area;
        count_size = sizeof(unsigned long) * 3;
        entry_size_log = 3;//__ilog2_u64(sizeof(unsigned long));
        break;
    case UCOV_TRACE_CMP:
        dst_len = *(uint64_t *)dst_area;
        src_len = *(uint64_t *)src_area;
        count_size = sizeof(uint64_t) * 3;
        //BUILD_BUG_ON(!is_power_of_2(KCOV_WORDS_PER_CMP));
        entry_size_log = 5;//__ilog2_u64(sizeof(uint64_t) * UCOV_WORDS_PER_CMP);
        break;
    }

    // As arm can't divide u64 integers use log of entry size.
    if (dst_len > ((AREA_SIZE * word_size - count_size) >>
                entry_size_log))
        return;
    dst_occupied = count_size + (dst_len << entry_size_log);
    dst_free = AREA_SIZE * word_size - dst_occupied;
    bytes_to_move = MIN(dst_free, src_len << entry_size_log);
    dst_entries = dst_area + dst_occupied;
    src_entries = src_area + count_size;
    memcpy(dst_entries, src_entries, bytes_to_move);
    entries_moved = bytes_to_move >> entry_size_log;

    switch (mode) {
    case UCOV_TRACE_PC:
        *(unsigned long *)dst_area = dst_len + entries_moved;
        break;
    case UCOV_TRACE_CMP:
        *(uint64_t *)dst_area = dst_len + entries_moved;
        break;
    default:
        break;
    }
}

/* Horcrux single-host roles.
 *
 * UCOV_ROLE=server (glusterd/brick): use only the unspec areas from
 * /root/areas; never read a client spec FIFO.
 *
 * UCOV_ROLE=client (or unset; FUSE mount): use only the spec areas from
 * UCOV_SPEC_FIFO; never consume the server unspec pool.
 */
static int ucov_role_is_server(void)
{
	const char *role = getenv("UCOV_ROLE");
	return role && !strcmp(role, "server");
}

static int ucov_role_is_client(void)
{
	return !ucov_role_is_server();
}

static const char *ucov_spec_fifo(void)
{
	const char *path = getenv("UCOV_SPEC_FIFO");
	return (path && *path) ? path : FIFONAME3;
}

/* Preferred client hand-off: the setup passes the 16 spec shmids
 * directly in the environment.  This avoids depending on FIFO reader
 * timing: a FIFO is a pipe, and its buffered data is discarded when all
 * open descriptors are closed.  Keep the FIFO path as a compatibility
 * fallback for older launchers. */
static notrace int ucov_attach_spec_shms(void)
{
	const char *env = getenv("UCOV_SPEC_SHMS");
	char *copy = NULL, *token = NULL, *saveptr = NULL;
	unsigned long *areas[kMaxThreads] = {0};
	int count = 0, ok = 0;

	if (!env || !*env)
		return 0;

	copy = strdup(env);
	if (!copy)
		return 0;

	for (token = strtok_r(copy, ",", &saveptr); token != NULL;
	     token = strtok_r(NULL, ",", &saveptr)) {
		char *end = NULL;
		long shmid;
		void *area;

		if (count >= kMaxThreads)
			goto out;
		errno = 0;
		shmid = strtol(token, &end, 10);
		if (errno != 0 || end == token || *end != '\0' ||
		    shmid < 0 || shmid > INT_MAX)
			goto out;
		area = shmat((int)shmid, NULL, 0);
		if (area == (void *)-1) {
			fprintf(stderr,
				"ucov: shmat %ld from UCOV_SPEC_SHMS failed: %s\n",
				shmid, strerror(errno));
			goto out;
		}
		areas[count++] = area;
	}

	if (count != kMaxThreads) {
		fprintf(stderr, "ucov: UCOV_SPEC_SHMS has %d shmids, expected %d\n",
			count, kMaxThreads);
		goto out;
	}

	for (int i = 0; i < kMaxThreads; i++)
		__atomic_store_n(&spec_areas[i], areas[i], __ATOMIC_RELEASE);
	spec_areas_cnt = kMaxThreads;
	ok = 1;

out:
	if (!ok) {
		for (int i = 0; i < count; i++) {
			if (areas[i])
				shmdt(areas[i]);
		}
	}
	free(copy);
	return ok;
}

void notrace __ucov_start(unsigned int req_pid) {

	if (!req_pid) return;

	if (ucov_role_is_server()) {
		dst_spec_area = NULL;
		spec_area = NULL;
		return;
	}

	int saved_errno = errno;

	//retrieve shared memory (guarded by spec_init_mutex; publish only once ready)
	if (!__atomic_load_n(&spec_areas_init, __ATOMIC_ACQUIRE)) {
		pthread_mutex_lock(&spec_init_mutex);
		if (!__atomic_load_n(&spec_areas_init, __ATOMIC_ACQUIRE)) {
			if (ucov_attach_spec_shms()) {
				__atomic_store_n(&spec_areas_init, 1, __ATOMIC_RELEASE);
			} else {
				const char *fifo = ucov_spec_fifo();
				int fd = open(fifo, O_RDONLY | O_NONBLOCK);
				if (fd == -1) {
					if (!spec_fifo_err_logged || ucov_debug_enabled()) {
						fprintf(stderr, "ucov: open spec fifo %s failed: %s\n",
							fifo, strerror(errno));
						spec_fifo_err_logged = 1;
					}
				} else {
					int tmp_shmid, bad_shmat = 0;
					while (spec_areas_cnt < kMaxThreads) {
						ssize_t ret = read(fd, &tmp_shmid, sizeof(tmp_shmid));
						if (ret != (ssize_t)sizeof(tmp_shmid)) {
							if (ret < 0 && errno == EINTR)
								continue;
							break;
						}
						unsigned long *tmp_area = shmat(tmp_shmid, NULL, 0);
						if (tmp_area == (unsigned long *)-1) {
							fprintf(stderr, "ucov: shmat %d failed: %s\n",
								tmp_shmid, strerror(errno));
							bad_shmat = 1;
							continue;
						}
						__atomic_store_n(&spec_areas[spec_areas_cnt], tmp_area, __ATOMIC_RELEASE);
						spec_areas_cnt++;
					}
					close(fd);
					if (spec_areas_cnt >= kMaxThreads || bad_shmat)
						__atomic_store_n(&spec_areas_init, 1, __ATOMIC_RELEASE);
				}
			}
		}
		pthread_mutex_unlock(&spec_init_mutex);
	}
    dst_spec_area = search_area(req_pid);
	if (!dst_spec_area) {
		errno = saved_errno;
		return;
	}

	if (!tls_spec_area) {
        tls_spec_area = (unsigned long*)malloc(sizeof(unsigned long)*AREA_SIZE);
		if (!tls_spec_area) {
			dst_spec_area = NULL;
			errno = saved_errno;
			return;
		}
		pthread_once(&key2_once, init_key2);
		if (key2_ok)
			pthread_setspecific(key2, (void *)&value);
	}

	//reset cnt
	tls_spec_area[0] = 0;
	//copy cov type
	tls_spec_area[1] = dst_spec_area[1];
	//set spec_area
	spec_area = tls_spec_area;
	errno = saved_errno;
}

void notrace __ucov_stop(void) {
	if (!dst_spec_area) return;

	//copy spec_area to dst_area
	pthread_mutex_lock(&cpy_mutex);
	int cnt = spec_area[0];
	if (cnt > 0) {
		ucov_move_area(dst_spec_area[1], dst_spec_area, spec_area); //sizeof(unsigned long)*(spec_area[0]+2));
	}
	pthread_mutex_unlock(&cpy_mutex);

	//reset spec_area
	spec_area = NULL;
	dst_spec_area = NULL;
}

void notrace __setup_unspec_area(void) {

	if (unspec_init) return;
	unspec_init = 1;

	/* Client roles must not consume the server unspec pool.  Their
	 * coverage comes from the pid-keyed spec areas. */
	if (ucov_role_is_client())
		return;

	int saved_errno = errno;

	//testcase level coverage
	if(access(FIFONAME, F_OK)){
		if (ucov_debug_enabled())
			fprintf(stderr, "executor __sanitizer_cov_trace_pc: no pipe file\n");
		errno = saved_errno;
	    return;
	}
	int fd = open(FIFONAME, O_RDWR | O_NONBLOCK);
	if (fd == -1) {
		if (ucov_debug_enabled())
			fprintf(stderr, "executor __sanitizer_cov_trace_pc: no pipe file\n");
		errno = saved_errno;
		return;
	}
	ssize_t rd;
	do {
		rd = read(fd, &shmid, sizeof(shmid));
	} while (rd < 0 && errno == EINTR);
	if (rd != (ssize_t)sizeof(shmid)){
		if (ucov_debug_enabled())
			fprintf(stderr, "executor __sanitizer_cov_trace_pc: no shmid remained\n");
		shmid = -1;
		close(fd);
		errno = saved_errno;
		return;
	}
	close(fd);

	//Send finished shmids back through callbacks (register process-wide atexit once)
	pthread_mutex_lock(&global_info_mutex);
	int need_atexit = !atexit_registered;
	if (need_atexit)
		atexit_registered = 1;
	pthread_mutex_unlock(&global_info_mutex);
	if (need_atexit) {
		if (ucov_debug_enabled())
			fprintf(stderr, "call atexit in pid %d tid %d\n", getpid(), gettid());
		atexit(proc_exit);
	}
	pthread_once(&key1_once, init_key1);
	if (key1_ok) {
		pthread_setspecific(key1, (void *)&value);
	}

	if (ucov_debug_enabled()) {
		fprintf(stderr, "executor __sanitizer_cov_trace_pc: retrieve shmid %d, thread %d, pid %d\n",
					shmid, gettid(), getpid());
	}

	//shmat
	errno = 0;
    unspec_area = (unsigned long *)shmat(shmid, NULL, 0);
    if (unspec_area == (unsigned long *)-1){
		int shmat_err = errno;
		unspec_area = NULL;
		fprintf(stderr, "Executor shmat error %s, shmid %d shmem -1\n",
 				strerror(shmat_err), shmid);
		if (shmat_err != EINVAL && shmat_err != EIDRM)
			send_back_shmid(shmid);
		shmid = -1;
		errno = saved_errno;
		return;
    }

	//assign a unique id to different programs
	program_id = hashProgramName();

	pthread_mutex_lock(&global_info_mutex);
	cur_cnt = -1;
	shm_info cur_info = {unspec_area, shmid};
	//cur_cnt = shm_cnt;
	for(int i=0; i < shmInfoLen; i++) {
		if (shm_infos[i].area == NULL) {
			cur_cnt = i;
			shm_infos[cur_cnt] = cur_info;
			break;
		}
	}
	//shm_cnt ++;
	pthread_mutex_unlock(&global_info_mutex);

	errno = saved_errno;
}

void notrace __sanitizer_cov_trace_pc(void) {

	if (!unspec_area) __setup_unspec_area();

	unsigned long *cur_area = spec_area ? spec_area : unspec_area;
	if (!cur_area) return;

	if (cur_area[1] !=  UCOV_TRACE_PC) {
		/*
		char buf[100];
		sprintf(buf, "__sanitizer_cov_trace_pc: %d\n", cur_area[1]);
		write_log(buf);
		*/
		return;
	}

	/*
	char buf[100];
    sprintf(buf, "Executor Process %d %d shmid %d shmem %p trace_pc\n", getpid(), gettid(), shmid, cur_area);
    write_log(buf);
	*/

    // cur_area[0]: the number of subsequent PCs, cur_area[2]: KCOV_MODE_TRACE_CMP and KCOV_MODE_TRACE_PC
	unsigned long cnt, pos;
    cnt = cur_area[0] + 1;
	pos = cnt + 2;
	
    if (likely(pos < AREA_SIZE)) {
        cur_area[pos] = _RET_IP_; //canonicalize_ip(_RET_IP_);
        cur_area[0] = cnt;
    }
}

static void notrace write_comp_data(uint64_t type, uint64_t arg1, uint64_t arg2, uint64_t ip) {

	//write_log("write_comp_data\n");

	if (!unspec_area) __setup_unspec_area();

	//write_log("after __setup_unspec_area\n");

    unsigned long *cur_area = spec_area ? spec_area : unspec_area;
    if (!cur_area) return;

	/*
	char buf[100];
	sprintf(buf, "after if (!cur_area) return; %d, %d, %d\n", cur_area[0], cur_area[1], cur_area[2]);
	write_log(buf);
	*/

	//KCOV_TRACE_PC = 0; KCOV_TRACE_CMP = 1;
    if (cur_area[1] !=  UCOV_TRACE_CMP) return;

	//write_log("after cur_area[1] !=  UCOV_TRACE_CMP\n");
	
	uint64_t count, start_index, end_pos, max_pos, pos;
	max_pos = AREA_BYTESIZE;
	//ip = canonicalize_ip(ip);
    count = cur_area[0];
	//pos = count + 2;

    /* Every record is KCOV_WORDS_PER_CMP 64-bit words. */
    start_index = 3 + count * UCOV_WORDS_PER_CMP;
    end_pos = (start_index + UCOV_WORDS_PER_CMP) * sizeof(uint64_t);
    if (likely(end_pos <= max_pos)) {
        cur_area[start_index] = type;
        cur_area[start_index + 1] = arg1;
        cur_area[start_index + 2] = arg2;
        cur_area[start_index + 3] = ip;
        cur_area[0] = count + 1;
    }
}

void notrace __sanitizer_cov_trace_cmp1(uint8_t arg1, uint8_t arg2) {
	//write_log("__sanitizer_cov_trace_cmp1\n");
    write_comp_data(UCOV_CMP_SIZE(0), arg1, arg2, _RET_IP_);
}
void notrace __sanitizer_cov_trace_cmp2(uint16_t arg1, uint16_t arg2) {
	//write_log("__sanitizer_cov_trace_cmp2");
    write_comp_data(UCOV_CMP_SIZE(1), arg1, arg2, _RET_IP_);
}
void notrace __sanitizer_cov_trace_cmp4(uint32_t arg1, uint32_t arg2) {
	//write_log("__sanitizer_cov_trace_cmp4");
    write_comp_data(UCOV_CMP_SIZE(2), arg1, arg2, _RET_IP_);
}
void notrace __sanitizer_cov_trace_cmp8(uint64_t arg1, uint64_t arg2)
{
	//write_log("__sanitizer_cov_trace_cmp8");
    write_comp_data(UCOV_CMP_SIZE(3), arg1, arg2, _RET_IP_);
}
void notrace __sanitizer_cov_trace_const_cmp1(uint8_t arg1, uint8_t arg2) {
    write_comp_data(UCOV_CMP_SIZE(0) | UCOV_CMP_CONST, arg1, arg2,
            _RET_IP_);
}
void notrace __sanitizer_cov_trace_const_cmp2(uint16_t arg1, uint16_t arg2) {
    write_comp_data(UCOV_CMP_SIZE(1) | UCOV_CMP_CONST, arg1, arg2,
            _RET_IP_);
}
void notrace __sanitizer_cov_trace_const_cmp4(uint32_t arg1, uint32_t arg2) {
    write_comp_data(UCOV_CMP_SIZE(2) | UCOV_CMP_CONST, arg1, arg2,
            _RET_IP_);
}
void notrace __sanitizer_cov_trace_const_cmp8(uint64_t arg1, uint64_t arg2) {
    write_comp_data(UCOV_CMP_SIZE(3) | UCOV_CMP_CONST, arg1, arg2,
            _RET_IP_);
}
void notrace __sanitizer_cov_trace_cmpf(float Arg1, float Arg2) {
	return;
}

void notrace __sanitizer_cov_trace_cmpd (double Arg1, double Arg2) {
	return;
}

void notrace __sanitizer_cov_trace_switch(uint64_t val, uint64_t *cases) {
    uint64_t i;
    uint64_t count = cases[0];
    uint64_t size = cases[1];
    uint64_t type = UCOV_CMP_CONST;

    switch (size) {
    case 8:
        type |= UCOV_CMP_SIZE(0);
        break;
    case 16:
        type |= UCOV_CMP_SIZE(1);
        break;
    case 32:
        type |= UCOV_CMP_SIZE(2);
        break;
    case 64:
        type |= UCOV_CMP_SIZE(3);
        break;
    default:
        return;
    }
    for (i = 0; i < count; i++)
        write_comp_data(type, cases[i + 2], val, _RET_IP_);
}

#include <sys/types.h>
#include <unistd.h>
pid_t notrace fork(void){
	int saved_errno = errno;
	if (ucov_debug_enabled())
		fprintf(stderr, "fork hook\n");
    pid_t pid = __libc_fork();
	int fork_errno = errno;
    if (pid == 0) {
        unsigned long *old_unspec = unspec_area;
        unspec_area = NULL;
        unspec_init = 0;
		shmid = -1;
		cur_cnt = -1;
		int detached_unspec = 0;
		for (int i = 0; i < shmInfoLen; i++) {
			unsigned long *a = shm_infos[i].area;
			if (a) {
				if (a == old_unspec)
					detached_unspec = 1;
				shmdt(a);
				shm_infos[i].area = NULL;
			}
			shm_infos[i].shmid = 0;
		}
		if (old_unspec && !detached_unspec)
			shmdt(old_unspec);
		pthread_mutex_init(&global_info_mutex, NULL);
		pthread_mutex_init(&cpy_mutex, NULL);
		pthread_mutex_init(&spec_init_mutex, NULL);
    }
	errno = (pid < 0) ? fork_errno : saved_errno;
    return pid;
}
/*
pid_t notrace vfork(void){
    fprintf(stderr, "vfork hook\n");
    pid_t pid = __libc_vfork();
    if (pid == 0) {
        unspec_area = NULL;
        unspec_init = 0;
    }
    return pid;
}
*/
int execvp (const char *file, char *const argv[]) {
	int op = 2;
	if (ucov_debug_enabled())
		fprintf(stderr, "execvp hook\n");
	destr_fn(&op);
	return execvpe(file, argv, __environ);
}
