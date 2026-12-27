# -*- coding: utf-8 -*-

# repeat a file operation N times
# allow for multi-thread tests with stonewalling
# we can launch any combination of these to simulate more complex workloads
# possible enhancements:
#    embed parallel python and thread launching logic so we can have both
#    CLI and GUI interfaces to same code
#
# to run all unit tests:
#   python smallfile.py
# to run just one of unit tests do
#   python -m unittest smallfile.Test.your-unit-test
# alternative single-test syntax:
#   python smallfile.py -v Test.test_c1_Mkdir
#
# on older Fedoras:
#   yum install python-unittest2
# on Fedora 33 with python 3.9.2, unittest is built in and no package is needed


import codecs
import copy
import csv
import ctypes
import errno
import json
import logging
import math
import os
import signal
import os.path
import random
import re
import shutil
import socket
import sys
import threading
import time
import traceback
import multiprocessing
import string
from os.path import exists, join
from shutil import rmtree

from config import (FILE_SIZES_KB, FILE_SIZE_WEIGHTS, Config, parse_args,
                    resolve_executable)
from oracle import check_ceph_oracle
from oracle_generic import check_round
from run_utils import (DriverLog, diff_signature, print_dry_run, record_bug,
                       run_restore, write_json)
from tree_state import TreeState
from fileTree import FileTree
import stat
from commands import (Ano, Relation, Command, configure_commands,
                      get_commands, generate_root_command)
from commands_map import CommandMap
from guidance_state import (GuidanceError, apply_sparse_weights,
                            guidance_path, load_or_reconstruct_guidance,
                            random_state_from_json, save_guidance,
                            sparse_weight_count, sparse_weights)
from feedback.callrecorder import CallRecorder
from feedback.kcov import KcovSampler, suspend_active_kcov
from feedback.session import FeedbackSession, check_feedback_root
from feedback.ucov import UcovClient

from sync_files import ensure_deleted, ensure_dir_exists, touch

OK = 0  # system call return code for success
NOTOK = 1
KB_PER_GB = 1 << 20
USEC_PER_SEC = 1000000.0

# min % of files processed considered acceptable for a test run
# this should be a parameter but we'll just lower it to 70% for now
# FIXME: should be able to calculate default based on thread count, etc.
pct_files_min = 70


class _KcovAwareFileHandler(logging.FileHandler):
    def _open(self):
        with suspend_active_kcov():
            return super()._open()

    def emit(self, record):
        with suspend_active_kcov():
            super().emit(record)


class _KcovAwareStreamHandler(logging.StreamHandler):
    def emit(self, record):
        with suspend_active_kcov():
            super().emit(record)


def _sleep_without_kcov(seconds):
    with suspend_active_kcov():
        time.sleep(seconds)


def _urandom_without_kcov(size):
    with suspend_active_kcov():
        return os.urandom(size)

# we have to support a variety of python environments,
# so for optional features don't blow up if they aren't there, just remember

xattr_installed = False
try:
    import xattr

    xattr_installed = True
except ImportError:
    pass

fadvise_installed = False
try:
    import drop_buffer_cache

    fadvise_installed = True
except ImportError:
    pass

fallocate_installed = False
try:
    import fallocate  # not yet in python os module

    fallocate_installed = True
except ImportError:
    pass

unittest_module = None
try:
    import unittest2

    unittest_module = unittest2
except ImportError:
    pass

try:
    import unittest

    unittest_module = unittest
except ImportError:
    pass

# makes using python -m pdb easier with unit tests
# set .pdbrc file to contain something like:
#   b run_unit_tests
#   c
#   b Test.test_whatever


def run_unit_tests():
    if unittest_module:
        unittest_module.main()
    else:
        raise SMFRunException("no python unittest module available")


# python threading module method name isAlive changed to is_alive in python3


use_isAlive = sys.version_info[0] < 3

# Windows 2008 server seemed to have this environment variable
# didn't check if it's universal

is_windows_os = os.getenv("HOMEDRIVE") is not None

# O_BINARY variable means we don't need to special-case windows
# in every open statement

O_BINARY = 0
if is_windows_os:
    O_BINARY = os.O_BINARY

# for timeout debugging

debug_timeout = os.getenv("DEBUG_TIMEOUT")

# FIXME: pass in file pathname instead of file number


class MFRdWrExc(Exception):
    def __init__(self, opname_in, filenum_in, rqnum_in, bytesrtnd_in):
        self.opname = opname_in
        self.filenum = filenum_in
        self.rqnum = rqnum_in
        self.bytesrtnd = bytesrtnd_in

    def __str__(self):
        return "file {filenum} request {rqnum} byte count {bc} {op}".format(
            filenum=str(self.filenum),
            rqnum=str(self.rqnum),
            bc=str(self.bytesrtnd),
            op=self.opname,
        )


class SMFResultException(Exception):
    pass


class SMFRunException(Exception):
    pass


def myassert(bool_expr):
    if not bool_expr:
        raise SMFRunException("assertion failed!")


# abort routine just cleans up threads


def abort_test(abort_fn, thread_list):
    if not os.path.exists(abort_fn):
        touch(abort_fn)
    for t in thread_list:
        t.terminate()


# hide difference between python2 and python3
# python threading module method name isAlive changed to is_alive in python3


def thrd_is_alive(thrd):
    use_isAlive = sys.version_info[0] < 3
    return thrd.isAlive() if use_isAlive else thrd.is_alive()


# next two routines are for asynchronous replication
# we remember the time when a file was completely written
# and its size using xattr,
# then we read xattr in do_await_create operation
# and compute latencies from that


def remember_ctime_size_xattr(filedesc):
    nowtime = str(time.time())
    st = os.fstat(filedesc)
    xattr.setxattr(
        filedesc,
        "user.smallfile-ctime-size",
        nowtime + "," + str(st.st_size / Eris.BYTES_PER_KB),
    )


def recall_ctime_size_xattr(pathname):
    (ctime, size_kb) = (None, None)
    try:
        with open(pathname, "r") as fd:
            xattr_str = xattr.getxattr(fd, "user.smallfile-ctime-size")
            token_pair = str(xattr_str).split(",")
            ctime = float(token_pair[0][2:])
            size_kb = int(token_pair[1].split(".")[0])
    except IOError as e:
        eno = e.errno
        if eno != errno.ENODATA:
            raise e
    return (ctime, size_kb)


def get_hostname(h):
    if h is None:
        h = socket.gethostname()
    return h


def hostaddr(h):  # return the IP address of a hostname
    if h is None:
        a = socket.gethostbyname(socket.gethostname())
    else:
        a = socket.gethostbyname(h)
    return a


def hexdump(b):
    s = ""
    for j in range(0, len(b)):
        s += "%02x" % b[j]
    return s


def binary_buf_str(b):  # display a binary buffer as a text string
    if sys.version < "3":
        return codecs.unicode_escape_decode(b)[0]
    else:
        if isinstance(b, str):
            return bytes(b).decode("UTF-8", "backslashreplace")
        else:
            return b.decode("UTF-8", "backslashreplace")


class Eris:
    rename_suffix = ".rnm"
    all_op_names = [
        "create",
        "delete",
        "append",
        "overwrite",
        "read",
        "readdir",
        "rename",
        "delete-renamed",
        "cleanup",
        "symlink",
        "hardlink",
        "mkdir",
        "rmdir",
        "stat",
        "chmod",
        "setxattr",
        "getxattr",
        "swift-get",
        "swift-put",
        "ls-l",
        "await-create",
        "truncate-overwrite",
    ]
    OK = 0
    NOTOK = 1
    BYTES_PER_KB = 1024
    MICROSEC_PER_SEC = 1000000.0

    # number of files between stonewalling check at smallest file size
    max_files_between_checks = 100

    # default for UNIX
    tmp_dir = os.getenv("TMPDIR")
    if tmp_dir is None:  # windows case
        tmp_dir = os.getenv("TEMP")
    if tmp_dir is None:  # assume POSIX-like
        tmp_dir = "/var/tmp"

    # Change here to generate workloads in different directories
    tmp_dir = ""
    # constant file size
    fsdistr_fixed = -1
    # a file size distribution type that results in a few files much larger
    # than the mean and mostly files much smaller than the mean
    fsdistr_random_exponential = 0
    # weighted distribution (same shape as generate_test_files.py)
    fsdistr_weighted = 1

    # multiply mean size by this to get max file size

    random_size_limit = 8

    # large prime number used to randomly select directory given file number

    some_prime = 900593

    # build largest supported buffer, and fill it full of random hex digits,
    # then just use a substring of it below

    biggest_buf_size_bits = 20
    random_seg_size_bits = 10
    biggest_buf_size = 1 << biggest_buf_size_bits

    # initialize files with up to this many different random patterns
    buf_offset_range = 1 << 10

    loggers = {}  # so we only instantiate logger for a given thread name once

    # added by fuchen, here we record all the files generated by the fuzzer
    generated_files =[]

    # added by fuchen, here we record all the directories generated by the fuzzer
    generated_dirs = []

    # operations on the lists
    def add_generated_files(self, filename):
        if filename not in self.generated_files:
            self.generated_files.append(filename)
    
    def delete_generated_files(self, filename):
        if filename in self.generated_files:
            self.generated_files.remove(filename)

    def clear_generated_files(self):
        self.generated_files = []

    def add_generated_dirs(self, dirname):
        if dirname not in self.generated_dirs:
            self.generated_dirs.append(dirname)

    def delete_generated_dirs(self, dirname):
        # Forget the directory and every descendant without touching the
        # file system: the directory may already have been removed by
        # another client, and the original os.listdir() call could raise.
        prefix = dirname.rstrip("/") + "/"
        self.generated_dirs = [
            item for item in self.generated_dirs
            if item != dirname and not item.startswith(prefix)
        ]
        self.generated_files = [
            item for item in self.generated_files
            if item != dirname and not item.startswith(prefix)
        ]

    def remove_sub_dir(self, start_dir):
        # Compatibility shim; no file-system access.
        self.delete_generated_dirs(start_dir)

    def clear_generated_dirs(self):
        self.generated_dirs = []

    def random_choose_a_file(self):
        if self.generated_files == []:
            # currently, the generated files are empty
            return None
        else:
            chosen_file = random.choice(self.generated_files)
            return chosen_file

    def random_choose_a_dir(self):
        if self.generated_dirs == []:
            # currently, the generated dirs are empty
            return None
        else:
            chosen_dir = random.choice(self.generated_dirs)
            return chosen_dir

    # constructor sets up initial, default values for test parameters
    # user overrides these values using CLI interface parameters
    # for boolean parameters,
    # preceding comment describes what happens if parameter is set to True

    def __init__(self):
        # all threads share same directory
        self.is_shared_dir = False

        # selected by configure_commands()/Fuzzer.setUp(); used by
        # DFS-specific path rules such as HMDFS same-directory rename.
        self.dfs_type = None

        # file operation type, default idempotent
        self.opname = "cleanup"

        # how many files accessed, default = quick test
        self.iterations = 200

        # file that tells thread when to start running
        self.starting_gate = None

        # transfer size (KB), 0 = default to file size
        self.record_sz_kb = 0

        # total data read/written in KB
        self.total_sz_kb = 102400

        # file size distribution, default = all files same size
        # self.filesize_distr = self.fsdistr_fixed
        self.filesize_distr = self.fsdistr_random_exponential

        # how many directories to use
        self.files_per_dir = 100

        # fanout if > 1 dir/thread needed
        self.dirs_per_dir = 10

        # size of xattrs to read/write
        self.xattr_size = 0

        # number of xattrs to read/write
        self.xattr_count = 0

        # test-over polling rate
        self.files_between_checks = 20

        # prepend this to file name
        self.prefix = ""

        # append this to file name
        self.suffix = ""

        # directories are accessed randomly
        self.hash_to_dir = False

        # fsync() issued after a file is modified
        self.fsync = False

        # update xattr with ctime+size
        self.record_ctime_size = False

        # end test as soon as any thread finishes
        self.stonewall = True

        # finish remaining requests after test ends
        self.finish_all_rq = False

        # append response times to .rsptimes
        self.measure_rsptimes = False

        # write/expect binary random (incompressible) data
        self.incompressible = False

        # , compare read data to what was written
        self.verify_read = True

        # should we attempt to adjust pause between files
        self.auto_pause = False

        # sleep this long between each file op
        self.pause_between_files = 0.0

        # collect samples for this long, then add to start time
        self.pause_history_duration = 1.0

        # wait this long after cleanup for async. deletion activity to finish
        self.cleanup_delay_usec_per_file = 0

        # which host the invocation ran on
        self.onhost = get_hostname(None)

        # thread ID
        self.tid = ""

        # debug to screen
        self.log_to_stderr = False

        # print debug messages
        self.verbose = True

        # create directories as needed
        self.dirs_on_demand = False

        # logging level, default is just informational, warning or error
        self.log_level = logging.INFO

        # will be initialized later with thread-safe python logging object
        self.log = None

        # buffer for reads and writes will be here
        self.buf = None

        # copy from here on writes, compare to here on reads
        self.biggest_buf = None

        # random seed used to control sequence of random numbers,
        # default to different sequence every time
        self.randstate = random.Random()

        # Per-instance generated-path tracking (the original class-level
        # lists were shared by every Eris instance).
        self.generated_files = []
        self.generated_dirs = []

        # File-size distribution and hard cap for append.
        self.file_sizes_kb = list(FILE_SIZES_KB)
        self.file_size_weights = list(FILE_SIZE_WEIGHTS)
        self.max_file_size_cap_kb = 0
        self.last_file_size_kb = 0

        # Delay after each create/mkdir/link operation.  The original
        # hardcoded value was 1 second; keep it as the default.
        self.op_delay_sec = 1.0

        # Safety marker used by cleanup.  An empty string disables it.
        self.top_marker = "test_dfs_fuzzer"

        # number of hosts/pods in test, default is 1 smallfile host/pod
        self.total_hosts = 1

        # number of threads in each host/pod
        self.threads = 1

        # reset object state variables

        self.reset()

    # FIXME: should be converted to dictionary and output in JSON
    # convert object to string for logging, etc.

    def reset_tree(self, new_path, runtime_tree=None):
        self.file_tree = FileTree(new_path, runtime_tree)

    def __str__(self):
        s = " opname=" + self.opname
        s += " iterations=" + str(self.iterations)
        s += " top_dirs=" + str(self.top_dirs)
        s += " src_dirs=" + str(self.src_dirs)
        s += " dest_dirs=" + str(self.dest_dirs)
        s += " network_dir=" + str(self.network_dir)
        s += " shared=" + str(self.is_shared_dir)
        s += " record_sz_kb=" + str(self.record_sz_kb)
        s += " total_sz_kb=" + str(self.total_sz_kb)
        s += " filesize_distr=" + str(self.filesize_distr)
        s += " files_per_dir=%d" % self.files_per_dir
        s += " dirs_per_dir=%d" % self.dirs_per_dir
        s += " dirs_on_demand=" + str(self.dirs_on_demand)
        s += " xattr_size=%d" % self.xattr_size
        s += " xattr_count=%d" % self.xattr_count
        s += " starting_gate=" + str(self.starting_gate)
        s += " prefix=" + self.prefix
        s += " suffix=" + self.suffix
        s += " hash_to_dir=" + str(self.hash_to_dir)
        s += " fsync=" + str(self.fsync)
        s += " stonewall=" + str(self.stonewall)
        s += " cleanup_delay_usec_per_file=" + str(self.cleanup_delay_usec_per_file)
        s += " files_between_checks=" + str(self.files_between_checks)
        s += " pause=" + str(self.pause_between_files)
        s += " pause_sec=" + str(self.pause_sec)
        s += " auto_pause=" + str(self.auto_pause)
        s += " verify_read=" + str(self.verify_read)
        s += " incompressible=" + str(self.incompressible)
        s += " finish_all_rq=" + str(self.finish_all_rq)
        s += " rsp_times=" + str(self.measure_rsptimes)
        s += " tid=" + self.tid
        s += " loglevel=" + str(self.log_level)
        s += " filenum=" + str(self.filenum)
        s += " filenum_final=" + str(self.filenum_final)
        s += " rq=" + str(self.rq)
        s += " rq_final=" + str(self.rq_final)
        s += " total_hosts=" + str(self.total_hosts)
        s += " threads=" + str(self.threads)
        s += " start=" + str(self.start_time)
        s += " end=" + str(self.end_time)
        s += " elapsed=" + str(self.elapsed_time)
        s += " host=" + str(self.onhost)
        s += " status=" + str(self.status)
        s += " abort=" + str(self.abort)
        s += " log_to_stderr=" + str(self.log_to_stderr)
        s += " verbose=" + str(self.verbose)
        return s

    # if you want to use the same instance for multiple tests
    # call reset() method between tests

    def reset(self):
        # results returned in variables below
        self.filenum = 0  # how many files have been accessed so far
        self.filenum_final = None  # how many files accessed when test ended
        self.rq = 0  # how many reads/writes have been attempted so far
        self.rq_final = None  # how many reads/writes completed when test ended
        self.abort = False
        self.file_dirs = []  # subdirectores within per-thread dir
        self.status = ok

        # response time samples for auto-pause feature
        self.pause_rsptime_count = 100
        # special value that means no response times have been measured yet
        self.pause_rsptime_unmeasured = -11
        self.files_between_pause = 5
        self.pause_rsptime_index = self.pause_rsptime_unmeasured
        self.pause_rsptime_history = [0 for k in range(0, self.pause_rsptime_count)]
        self.pause_sample_count = 0
        # start time for this history interval
        self.pause_history_start_time = 0.0
        self.pause_sec = self.pause_between_files / self.MICROSEC_PER_SEC
        # recalculate this to capture any changes in self.total_hosts and self.threads
        self.total_threads = self.total_hosts * self.threads
        self.throttling_factor = 0.1 * math.log(self.total_threads + 1, 2)

        # to measure per-thread elapsed time
        self.start_time = None
        self.end_time = None
        self.elapsed_time = None

        # to measure file operation response times
        self.op_start_time = None
        self.rsptimes = []
        self.rsptime_filename = None

    # given a set of top-level directories (e.g. for NFS benchmarking)
    # set up shop in them
    # we only use one directory for network synchronization

    def set_top(self, top_dirs, network_dir=None):
        self.top_dirs = top_dirs
        # create/read files here
        self.src_dirs = [join(d, "file_srcdir") for d in top_dirs]
        # rename files to here
        self.dest_dirs = [join(d, "file_dstdir") for d in top_dirs]

        # directory for synchronization files shared across hosts
        self.network_dir = join(top_dirs[0], "network_shared")
        if network_dir:
            self.network_dir = network_dir

    def create_top_dirs(self, is_multi_host):
        if os.path.exists(self.network_dir):
            rmtree(self.network_dir)
            if is_multi_host:
                # so all remote clients see that directory was recreated
                time.sleep(2.1)
        ensure_dir_exists(self.network_dir)
        for dlist in [self.src_dirs, self.dest_dirs]:
            for d in dlist:
                ensure_dir_exists(d)
        if is_multi_host:
            # workaround to force cross-host synchronization
            time.sleep(1.1)  # lets NFS mount option actimeo=1 take effect
            os.listdir(self.network_dir)

    # create per-thread log file
    # we have to avoid getting the logger for self.tid more than once,
    # or else we'll add a handler more than once to this logger
    # and cause duplicate log messages in per-invoke log file

    def start_log(self):
        try:
            self.log = self.loggers[self.tid]
        except KeyError:
            self.log = logging.getLogger(self.tid)
            self.loggers[self.tid] = self.log
            if self.log_to_stderr:
                h = _KcovAwareStreamHandler()
            else:
                h = _KcovAwareFileHandler(self.log_fn())
            log_format = self.tid + " %(asctime)s - %(levelname)s - %(message)s"
            formatter = logging.Formatter(log_format)
            h.setFormatter(formatter)
            self.log.addHandler(h)
        self.loglevel = logging.INFO
        if self.verbose:
            self.loglevel = logging.DEBUG
        self.log.setLevel(self.loglevel)

    # indicate start of an operation

    def op_starttime(self, starttime=None):
        if not starttime:
            self.op_start_time = time.time()
        else:
            self.op_start_time = starttime

    # indicate end of an operation,
    # this appends the elapsed time of the operation to .rsptimes array

    def op_endtime(self, opname):
        end_time = time.time()
        rsp_time = end_time - self.op_start_time
        if self.measure_rsptimes:
            self.rsptimes.append((opname, self.op_start_time, rsp_time))
        self.op_start_time = None
        if self.auto_pause:
            self.adjust_pause_time(end_time, rsp_time)

    # save response times seen by this thread

    def save_rsptimes(self):
        fname = "rsptimes_{tid}_{host}_{op}_{ts}.csv".format(
            tid=str(self.tid),
            host=get_hostname(None),
            op=self.opname,
            ts=str(self.start_time),
        )
        rsptime_fname = join(self.network_dir, fname)
        with open(rsptime_fname, "w") as f:
            for opname, start_time, rsp_time in self.rsptimes:
                # time granularity is microseconds, accuracy is less
                f.write(
                    "%8s, %9.6f, %9.6f\n"
                    % (opname, start_time - self.start_time, rsp_time)
                )
            os.fsync(f.fileno())  # particularly for NFS this is needed

    # compute pause time based on available response time samples,
    # assuming all threads converge to roughly the same average response time
    # we treat the whole system as one big queueing center and apply
    # little's law U = XS to it to estimate what pause time should be
    # to achieve max throughput without excessive queueing and unfairness

    def calculate_pause_time(self, end_time):
        # there are samples to process
        mean_rsptime = sum(self.pause_rsptime_history) / self.pause_rsptime_count
        time_so_far = end_time - self.pause_history_start_time
        # estimate system throughput assuming all threads are same
        # per-thread throughput is measured by number of rsptime samples
        # in this interval divided by length of interval
        est_throughput = self.pause_sample_count * self.total_threads / time_so_far
        # assumption: all threads converge to the same throughput
        mean_utilization = mean_rsptime * est_throughput
        old_pause = self.pause_sec
        new_pause = mean_utilization * mean_rsptime * self.throttling_factor
        self.pause_sec = (old_pause + 2 * new_pause) / 3.0
        self.log.debug(
            "time_so_far %f samples %d index %d mean_rsptime %f throttle %f est_throughput %f mean_util %f"
            % (
                time_so_far,
                self.pause_sample_count,
                self.pause_rsptime_index,
                mean_rsptime,
                self.throttling_factor,
                est_throughput,
                mean_utilization,
            )
        )
        self.log.info(
            "per-thread pause changed from %9.6f to %9.6f" % (old_pause, self.pause_sec)
        )

    # adjust pause time based on whether response time was significantly bigger than pause time
    # we lower the pause time until

    def adjust_pause_time(self, end_time, rsp_time):
        self.log.debug(
            "adjust_pause_time %f %f %f %f"
            % (end_time, rsp_time, self.pause_sec, self.pause_history_start_time)
        )
        if self.pause_rsptime_index == self.pause_rsptime_unmeasured:
            self.pause_sec = 0.00001
            self.pause_history_start_time = end_time - rsp_time
            # try to get the right order of magnitude for response time estimate immediately
            self.pause_rsptime_history = [
                rsp_time for k in range(0, self.pause_rsptime_count)
            ]
            self.pause_rsptime_index = 1
            self.pause_sample_count = 1
            self.pause_sec = self.throttling_factor * rsp_time
            # self.calculate_pause_time(end_time)
            self.log.info("per-thread pause initialized to %9.6f" % self.pause_sec)
        else:
            # insert response time into ring buffer of most recent response times
            self.pause_rsptime_history[self.pause_rsptime_index] = rsp_time
            self.pause_rsptime_index += 1
            if self.pause_rsptime_index >= self.pause_rsptime_count:
                self.pause_rsptime_index = 0
            self.pause_sample_count += 1

            # if it's time to adjust pause_sec...
            if (
                self.pause_history_start_time + self.pause_history_duration < end_time
                or self.pause_sample_count > self.pause_rsptime_count / 2
            ):
                self.calculate_pause_time(end_time)
                self.pause_history_start_time = end_time
                self.pause_sample_count = 0

    # determine if test interval is over for this thread

    # each thread uses this to signal that it is at the starting gate
    # (i.e. it is ready to immediately begin generating workload)

    def gen_thread_ready_fname(self, tid, hostname=None):
        return join(self.tmp_dir, "thread_ready." + tid + ".tmp")

    # each host uses this to signal that it is
    # ready to immediately begin generating workload
    # each host places this file in a directory shared by all hosts
    # to indicate that this host is ready

    def gen_host_ready_fname(self, hostname=None):
        if not hostname:
            hostname = self.onhost
        return join(self.network_dir, "host_ready." + hostname + ".tmp")

    # abort file tells other threads not to start test
    # because something has already gone wrong

    def abort_fn(self):
        return join(self.network_dir, "abort.tmp")

    # stonewall file stops test measurement
    # (does not stop worker thread unless --finish N is used)

    def stonewall_fn(self):
        return join(self.network_dir, "stonewall.tmp")

    # log file for this worker thread goes here

    def log_fn(self):
        return join(self.tmp_dir, "invoke_logs-%s.log" % self.tid)

    # file for result stored as pickled python object

    def host_result_filename(self, result_host=None):
        if result_host is None:
            result_host = self.onhost
        return join(self.network_dir, result_host + "_result.pickle")

    # we use the seed function to control per-thread random sequence
    # we want seed to be saved
    # so that operations subsequent to initial create will know
    # what file size is for thread T's file j without having to stat the file

    def init_random_seed(self):
        fn = self.gen_thread_ready_fname(self.tid, hostname=self.onhost) + ".seed"
        thread_seed = str(time.time())
        self.log.debug("seed opname: " + self.opname)
        if self.opname == "create" or self.opname == "swift-put":
            thread_seed = str(time.time()) + " " + self.tid
            ensure_deleted(fn)
            with open(fn, "w") as seedfile:
                seedfile.write(str(thread_seed))
                self.log.debug("write seed %s " % thread_seed)
        # elif ['append', 'read', 'swift-get'].__contains__(self.opname):
        else:
            try:
                with open(fn, "r") as seedfile:
                    thread_seed = seedfile.readlines()[0].strip()
                    self.log.debug("read seed %s " % thread_seed)
            except OSError as e:
                if e.errno == errno.ENOENT and self.opname in [
                    "cleanup",
                    "rmdir",
                    "delete",
                ]:
                    self.log.info(
                        "no saved random seed found in %s but it does not matter for deletes"
                        % fn
                    )
        self.randstate.seed(thread_seed)

    def max_file_size_kb(self):
        if self.filesize_distr == self.fsdistr_weighted:
            return max(self.file_sizes_kb) if self.file_sizes_kb else 0
        if self.filesize_distr == self.fsdistr_random_exponential:
            return int(self.total_sz_kb * self.random_size_limit)
        return int(self.total_sz_kb)

    def mean_file_size_kb(self):
        if self.filesize_distr == self.fsdistr_weighted:
            total_weight = sum(self.file_size_weights)
            if total_weight <= 0:
                return 0
            return sum(size * weight for size, weight in
                       zip(self.file_sizes_kb, self.file_size_weights)) / float(total_weight)
        return int(self.total_sz_kb)

    def get_next_file_size(self):
        if self.filesize_distr == self.fsdistr_weighted:
            next_size = self.randstate.choices(
                self.file_sizes_kb, weights=self.file_size_weights, k=1)[0]
        elif self.filesize_distr == self.fsdistr_random_exponential:
            next_size = max(
                1,
                min(
                    int(self.randstate.expovariate(1.0 / self.total_sz_kb)),
                    self.total_sz_kb * self.random_size_limit,
                ),
            )
            if self.log_level == logging.DEBUG:
                self.log.debug("rnd expn file size %d KB" % next_size)
            else:
                self.log.debug("fixed file size %d KB" % next_size)
        else:
            next_size = self.total_sz_kb
        self.last_file_size_kb = next_size
        return next_size

    def get_file_size(self, filename):
        file_stat = os.stat(filename)
        return file_stat.st_size

    # tell test driver that we're at the starting gate
    # this is a 2 phase process
    # first wait for each thread on this host to reach starting gate
    # second, wait for each host in test to reach starting gate
    # in case we have a lot of threads/hosts, sleep 1 sec between polls
    # also, wait 2 sec after seeing starting gate to maximize probability
    # that other hosts will also see it at the same time

    def wait_for_gate(self):
        if self.starting_gate:
            gateReady = self.gen_thread_ready_fname(self.tid)
            touch(gateReady)
            delay_time = 0.1
            while not os.path.exists(self.starting_gate):
                if os.path.exists(self.abort_fn()):
                    raise SMFRunException("thread " + str(self.tid) + " saw abort flag")
                # wait a little longer so that
                # other clients have time to see that gate exists
                delay_time = delay_time * 1.5
                if delay_time > 2.0:
                    delay_time = 2.0
                _sleep_without_kcov(delay_time)
            gateinfo = os.stat(self.starting_gate)
            synch_time = gateinfo.st_mtime + 3.0 - time.time()
            if synch_time > 0.0:
                _sleep_without_kcov(synch_time)
            if synch_time < 0.0:
                self.log.warn("other threads may have already started")
            if self.verbose:
                self.log.debug(
                    "started test at %f sec after waiting %f sec"
                    % (time.time(), synch_time)
                )

    # record info needed to compute test statistics

    def end_test(self):
        # be sure end_test is not called more than once
        # during do_workload()
        if self.test_ended():
            return
        myassert(
            self.end_time is None
            and self.rq_final is None
            and self.filenum_final is None
        )
        self.rq_final = self.rq
        self.filenum_final = self.filenum
        self.end_time = time.time()
        self.elapsed_time = self.end_time - self.start_time
        stonewall_path = self.stonewall_fn()
        if self.filenum >= self.iterations and not os.path.exists(stonewall_path):
            try:
                touch(stonewall_path)
                self.log.info("stonewall file %s written" % stonewall_path)
            except IOError as e:
                err = e.errno
                if err != errno.EEXIST:
                    # workaround for possible bug in Gluster
                    if err != errno.EINVAL:
                        self.log.error(
                            "unable to write stonewall file %s" % stonewall_path
                        )
                        self.log.exception(e)
                        self.status = err
                    else:
                        self.log.info("saw EINVAL on stonewall, ignoring it")

    def test_ended(self):
        return (self.end_time is not None) and (self.end_time > self.start_time)

    # see if we should do one more file
    # to minimize overhead, do not check stonewall file before every iteration

    def do_another_file(self):
        if self.stonewall and (((self.filenum + 1) % self.files_between_checks) == 0):
            stonewall_path = self.stonewall_fn()
            if self.verbose:
                self.log.debug(
                    "checking for stonewall file %s after %s iterations"
                    % (stonewall_path, self.filenum)
                )
            if os.path.exists(stonewall_path):
                self.log.info(
                    "stonewall file %s seen after %d iterations"
                    % (stonewall_path, self.filenum)
                )
                self.end_test()

        # if user doesn't want to finish all requests and test has ended, stop

        if not self.finish_all_rq and self.test_ended():
            return False
        if self.status != ok:
            self.end_test()
            return False
        if self.filenum >= self.iterations:
            self.end_test()
            return False
        if self.abort:
            raise SMFRunException("thread " + str(self.tid) + " saw abort flag")
        self.filenum += 1
        if self.pause_sec > 0.0 and self.iterations % self.files_between_pause == 0:
            time.sleep(self.pause_sec * self.files_between_pause)
        return True

    # in this method of directory selection, as filenum increments upwards,
    # we place F = files_per_dir files into directory,
    # then next F files into directory D+1, etc.
    # we generate directory pathnames like radix-D numbers
    # where D is subdirectories per directory
    # see URL http://gmplib.org/manual/Binary-to-Radix.html#Binary-to-Radix
    # this algorithm should take O(log(F))

    def mk_seq_dir_name(self, file_num):
        dir_in = file_num // self.files_per_dir
        # generate powers of self.files_per_dir not greater than dir_in
        level_dirs = []
        dirs_for_this_level = self.dirs_per_dir
        while dirs_for_this_level <= dir_in:
            level_dirs.append(dirs_for_this_level)
            dirs_for_this_level *= self.dirs_per_dir

        # generate each "digit" in radix-D number as result of quotients
        # from dividing remainder by next lower power of D (think of base 10)

        levels = len(level_dirs)
        level = levels - 1
        pathlist = []
        while level > -1:
            dirs_in_level = level_dirs[level]
            quotient = dir_in // dirs_in_level
            dir_in = dir_in - quotient * dirs_in_level
            dirnm = "d_" + str(quotient).zfill(3)
            pathlist.append(dirnm)
            level -= 1
        pathlist.append("d_" + str(dir_in).zfill(3))
        return os.sep.join(pathlist)

    def mk_hashed_dir_name(self, file_num):
        pathlist = []
        random_hash = file_num * self.some_prime % self.iterations
        dir_num = random_hash // self.files_per_dir
        while dir_num > 1:
            dir_num_hash = dir_num * self.some_prime % self.dirs_per_dir
            pathlist.insert(0, "h_" + str(dir_num_hash).zfill(3))
            dir_num //= self.dirs_per_dir
        return os.sep.join(pathlist)

    def mk_dir_name(self, file_num):
        if self.hash_to_dir:
            return self.mk_hashed_dir_name(file_num)
        else:
            return self.mk_seq_dir_name(file_num)

    # generate file name to put in this directory
    # prefix can be used for process ID or host ID for example
    # names are unique to each thread
    # automatically computes subdirectory for file based on
    # files_per_dir, dirs_per_dir and placing file as high in tree as possible
    # for multiple-mountpoint tests,
    # we need to select top-level dir based on file number
    # to spread load across mountpoints,
    # so we use round-robin mountpoint selection
    # NOTE: this routine is called A LOT,
    # so need to optimize by avoiding lots of os.path.join calls

    def mk_file_nm(self, base_dirs, filenum=-1):
        if filenum == -1:
            filenum = self.filenum
        listlen = len(base_dirs)
        tree = base_dirs[filenum % listlen]
        components = [
            tree,
            os.sep,
            self.file_dirs[filenum],
            os.sep,
            self.prefix,
            "_",
            self.onhost,
            "_",
            self.tid,
            "_",
            str(filenum),
            "_",
            self.suffix,
            "_",
            str(int(time.time()))
        ]
        return "".join(components)

    # generate buffer contents, use these on writes and
    # compare against them for reads where random data is used,

    def create_biggest_buf(self, contents_random):
        # generate random byte sequence if desired.

        random_segment_size = 1 << self.random_seg_size_bits
        if not self.incompressible:
            # generate a random byte sequence of length 2^random_seg_size_bits
            # and then repeat the sequence
            # until we get to size 2^biggest_buf_size_bits in length

            if contents_random:
                biggest_buf = bytearray(
                    [
                        self.randstate.randrange(0, 127)
                        for k in range(0, random_segment_size)
                    ]
                )
            else:
                biggest_buf = bytearray(
                    [k % 128 for k in range(0, random_segment_size)]
                )

            # to prevent confusion in python when printing out buffer contents
            # WARNING: this line breaks PythonTidy utility
            biggest_buf = biggest_buf.replace(b"\\", b"!")

            # keep doubling buffer size until it is big enough

            next_power_2 = self.biggest_buf_size_bits - self.random_seg_size_bits
            for j in range(0, next_power_2):
                biggest_buf.extend(biggest_buf[:])

        else:  # if incompressible
            # for buffer to be incompressible,
            # we can't repeat the same (small) random sequence
            # FIXME: why shouldn't we always do it this way?

            # initialize to a single random byte
            biggest_buf = bytearray([self.randstate.randrange(0, 255)])
            myassert(len(biggest_buf) == 1)
            powerof2 = 1
            powersum = 1
            for j in range(0, self.biggest_buf_size_bits - 1):
                myassert(len(biggest_buf) == powersum)
                powerof2 *= 2
                powersum += powerof2
                # biggest_buf length is now 2^j - 1
                biggest_buf.extend(
                    bytearray(
                        [self.randstate.randrange(0, 255) for k in range(0, powerof2)]
                    )
                )
            biggest_buf.extend(bytearray([self.randstate.randrange(0, 255)]))

        # add extra space at end
        # so that we can get different buffer contents
        # by just using different offset into biggest_buf

        biggest_buf.extend(biggest_buf[0 : self.buf_offset_range])
        myassert(len(biggest_buf) == self.biggest_buf_size + self.buf_offset_range)
        return biggest_buf

    # allocate buffer of correct size with offset based on filenum, tid, etc.

    def prepare_buf(self):
        # determine max record size of I/Os

        total_space_kb = self.record_sz_kb
        if total_space_kb == 0:
            total_space_kb = self.max_file_size_kb()

        total_space = total_space_kb * self.BYTES_PER_KB
        if total_space > Eris.biggest_buf_size:
            total_space = Eris.biggest_buf_size

        # ensure pre-allocated pre-initialized buffer space
        # big enough for xattr ops
        # use +, not *, see way buffers are used

        total_xattr_space = self.xattr_size + self.xattr_count
        if total_xattr_space > total_space:
            total_space = total_xattr_space

        # create a buffer with somewhat unique contents for this file,
        # so we'll know if there is a read error
        # unique_offset has to have same value across smallfile runs
        # so that we can write data and then
        # know what to expect in written data later on
        # NOTE: this means self.biggest_buf must be
        # 1K larger than Eris.biggest_buf_size

        max_buffer_offset = 1 << 10
        try:
            unique_offset = ((int(self.tid) + 1) * self.filenum) % max_buffer_offset
        except ValueError:
            unique_offset = self.filenum % max_buffer_offset
        myassert(total_space + unique_offset < len(self.biggest_buf))
        # if self.verbose:
        #    self.log.debug('unique_offset: %d' % unique_offset)

        self.buf = self.biggest_buf[unique_offset : total_space + unique_offset]
        # if self.verbose:
        #    self.log.debug('start of prepared buf: %s' % self.buf.hex()[0:40])

    # determine record size to use in test
    # if record size is 0, that means to use largest possible value
    # we try to use the file size as the record size, but
    # if the biggest_buf_size is less than the file size, use it instead.

    def get_record_size_to_use(self):
        rszkb = self.record_sz_kb
        if rszkb == 0:
            rszkb = self.max_file_size_kb()
        if rszkb > Eris.biggest_buf_size // self.BYTES_PER_KB:
            rszkb = Eris.biggest_buf_size // self.BYTES_PER_KB
        return rszkb

    # make all subdirectories needed for test in advance,
    # don't include in measurement
    # use set to avoid duplicating operations on directories

    def make_all_subdirs(self):
        self.log.debug("making all subdirs")
        abort_filename = self.abort_fn()
        if self.tid != "00" and self.is_shared_dir:
            return
        dirset = set()

        # FIXME: we could check to see if
        # self.dest_dirs is actually used before we include it

        for tree in [self.src_dirs, self.dest_dirs]:
            tree_range = range(0, len(tree))

            # if we are hashing into directories,
            # we can't make any assumptions about
            # which directories will be used first

            if self.hash_to_dir:
                dir_range = range(0, self.iterations + 1)
            else:
                # optimization: if not hashing into directories,
                # we put files_per_dir files into each directory, so
                # we only need to check every files_per_dir filenames
                # for a new directory name
                dir_range = range(
                    0, self.iterations + self.files_per_dir, self.files_per_dir
                )

            # we need this range because
            # we need to create directories in each top dir
            for k in tree_range:
                for j in dir_range:
                    fpath = self.mk_file_nm(tree, j + k)
                    dpath = os.path.dirname(fpath)
                    dirset.add(dpath)

        # since we put them into a set, duplicates are filtered out

        for unique_dpath in dirset:
            if exists(abort_filename):
                break
            if not exists(unique_dpath):
                try:
                    os.makedirs(unique_dpath, 0o777)
                    if debug_timeout:
                        _sleep_without_kcov(1)
                except OSError as e:
                    if not (e.errno == errno.EEXIST and self.is_shared_dir):
                        raise e

    # operation-specific test code goes in do_<opname>()
    # whatever record size sequence we use in do_create
    # must also be attempted in do_read

    def do_create(self, opRands):
        fn = opRands[0]
        self.op_starttime()
        fd = -1
        try:
            fd = os.open(fn, os.O_CREAT | os.O_EXCL | os.O_WRONLY | O_BINARY)
            _sleep_without_kcov(self.op_delay_sec)
            self.add_generated_files(fn)
            self.log.info(
                "COMMAND: fd = os.open(%s,os.O_CREAT | os.O_EXCL | os.O_WRONLY | O_BINARY)"
                % fn
            )
            if fd < 0:
                self.log.error("failed to open file %s" % fn)
                raise MFRdWrExc(self.opname, self.filenum, 0, 0)
            remaining_kb = self.get_next_file_size()
            rszkb = self.get_record_size_to_use()
            while remaining_kb > 0:
                next_kb = min(rszkb, remaining_kb)
                rszbytes = next_kb * self.BYTES_PER_KB
                # Per-file random content: identical deterministic buffers
                # would make the CRC comparison blind to content corruption.
                data = _urandom_without_kcov(rszbytes)
                written = os.write(fd, data)
                self.log.info(
                    "COMMAND: os.write(fd, <random %d bytes>)"
                    % rszbytes
                )
                if written != rszbytes:
                    raise MFRdWrExc(self.opname, self.filenum, self.rq, written)
                self.rq += 1
                remaining_kb -= next_kb
            if self.record_ctime_size:
                remember_ctime_size_xattr(fd)
        # except OSError as e:
        #     if e.errno == errno.ENOENT and self.dirs_on_demand:
        #         os.makedirs(os.path.dirname(fn))
        #         self.filenum -= 1  # retry this file now that dir. exists
        #         continue
        #     self.status = e.errno
        #     raise e
        finally:
            if fd >= 0:
                if self.fsync:
                    os.fsync(fd)
                os.close(fd)
        self.op_endtime(self.opname)

    def do_mkdir(self, opRands):
        dir_name = opRands[0]
        self.op_starttime()
        try:
            self.add_generated_dirs(dir_name)
            os.mkdir(dir_name)
            self.log.info(
                "COMMAND: os.mkdir(%s)"
                % dir_name
            )
            _sleep_without_kcov(self.op_delay_sec)
        # except OSError as e:
        #     if e.errno == errno.ENOENT and self.dirs_on_demand:
        #         os.makedirs(os.path.dirname(dir))
        #         self.filenum -= 1
        #         continue
        #     raise e
        finally:
            self.op_endtime(self.opname)

    def _is_under_top(self, path):
        if not getattr(self, "top_dirs", None):
            return False
        target = os.path.normpath(path)
        for top in self.top_dirs:
            top = os.path.normpath(top)
            if target == top or target.startswith(top + os.sep):
                return True
        return False

    def _remove_path(self, path):
        # Preserve the original "rm -rf" semantics: remove files, symlinks
        # and non-empty directories, but only below the configured top.
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        elif os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.lexists(path):
            os.unlink(path)
        else:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)

    def do_rmdir(self, opRands):
        # dir = self.mk_file_nm(self.src_dirs) + ".d"
        # dir = self.random_choose_a_dir()
        dir = opRands[0]
        self.op_starttime()
        if (not self._is_under_top(dir) or
                os.path.normpath(dir) == os.path.normpath(self.top_dirs[0])):
            self.log.error("rmdir refused outside top: %s" % dir)
            self.op_endtime(self.opname)
            return
        self._remove_path(dir)
        self.delete_generated_dirs(dir)
        self.log.info(
            "COMMAND: remove(%s)"
            % dir
        )
        self.op_endtime(self.opname)

    def do_symlink(self, opRands):
        # chosen_file = self.random_choose_a_file()
        # fn = self.mk_file_nm(self.src_dirs)
        # fn2 = self.mk_file_nm(self.dest_dirs) + ".s"
        fn = opRands[0]
        fn2 = opRands[1]
        self.op_starttime()
        os.symlink(fn, fn2)
        _sleep_without_kcov(self.op_delay_sec)
        # self.add_generated_files(fn2)
        self.log.info(
            "COMMAND: os.symlink(%s, %s)"
            % (fn, fn2)
        )
        self.op_endtime(self.opname)

    def do_hardlink(self, opRands):
        # chosen_file = self.random_choose_a_file()
        # fn = self.mk_file_nm(self.src_dirs)
        # fn2 = self.mk_file_nm(self.dest_dirs) + ".s"
        fn = opRands[0]
        fn2 = opRands[1]
        self.op_starttime()
        os.link(fn, fn2)
        _sleep_without_kcov(self.op_delay_sec)
        # self.add_generated_files(fn2)
        self.log.info(
            "COMMAND: os.link(%s, %s)"
            % (fn, fn2)
        )
        self.op_endtime(self.opname)

    def do_chmod(self,opRands):
        # fn = self.mk_file_nm(self.src_dirs)
        fn = opRands[0]
        self.op_starttime()
        # Same mode set as the original, minus stat.S_ENFMT (not defined
        # on every Python build).
        list_of_mode = [stat.S_ISUID, stat.S_ISGID, stat.S_ISVTX,
                        stat.S_IREAD, stat.S_IWRITE, stat.S_IEXEC,
                        stat.S_IRWXU, stat.S_IRUSR, stat.S_IWUSR,
                        stat.S_IXUSR, stat.S_IRWXG, stat.S_IRGRP,
                        stat.S_IWGRP, stat.S_IXGRP, stat.S_IRWXO,
                        stat.S_IROTH, stat.S_IWOTH, stat.S_IXOTH]
        selected_mode = self.randstate.choice(list_of_mode)
        # os.chmod(fn, 0o646)
        os.chmod(fn, selected_mode)
        self.log.info(
            "COMMAND: os.chmod(%s,%d)"
            % (fn,selected_mode)
        )
        self.op_endtime(self.opname)

    def do_append(self,opRands):
        return self.do_write(opRands,append=True)

    def do_overwrite(self, opRands):
        return self.do_write(opRands)

    def do_truncate_overwrite(self, opRands):
        return self.do_write(opRands, truncate=True)

    def do_write(self, opRands, append=False, truncate=False):
        if self.record_ctime_size and not xattr_installed:
            raise SMFRunException(
                "xattr module not present but record-ctime-size specified"
            )
        if append and truncate:
            raise SMFRunException("can not append and truncate at the same time")

        fn = opRands[0]
        self.op_starttime()
        fd = -1
        try:
            # don't use O_APPEND, it has different semantics!
            open_mode = os.O_WRONLY | O_BINARY
            if truncate:
                open_mode |= os.O_TRUNC
            fd = os.open(fn, open_mode)
            self.log.info(
                "COMMAND: fd = os.open(%s,%d)"
                % (fn,open_mode)
            )
            if append:
                os.lseek(fd, 0, os.SEEK_END)
                self.log.info(
                    "COMMAND: os.lseek(fd, 0, os.SEEK_END)"
                )
            remaining_kb = self.get_next_file_size()
            # Cap append growth so a 48h run cannot fill the volume.
            if append and self.max_file_size_cap_kb > 0:
                current_kb = self.get_file_size(fn) // self.BYTES_PER_KB
                allowed_kb = self.max_file_size_cap_kb - current_kb
                if allowed_kb <= 0:
                    self.log.info(
                        "append skipped: %s reached cap %d KB"
                        % (fn, self.max_file_size_cap_kb))
                    remaining_kb = 0
                else:
                    remaining_kb = min(remaining_kb, allowed_kb)
            rszkb = self.get_record_size_to_use()
            while remaining_kb > 0:
                next_kb = min(remaining_kb, rszkb)
                rszbytes = next_kb * self.BYTES_PER_KB
                data = _urandom_without_kcov(rszbytes)
                written = os.write(fd, data)
                self.log.info(
                    "COMMAND: os.write(fd, <random %d bytes>)"
                    % rszbytes
                )
                self.rq += 1
                if written != rszbytes:
                    raise MFRdWrExc(self.opname, self.filenum, self.rq, written)
                remaining_kb -= next_kb
            if self.record_ctime_size:
                remember_ctime_size_xattr(fd)
            if self.fsync:
                os.fsync(fd)
                self.log.info(
                    "COMMAND: os.fsync(fd)"
                )
        finally:
            if fd >= 0:
                os.close(fd)
                self.log.info(
                    "COMMAND: os.close(fd)"
                )
        self.op_endtime(self.opname)

    def do_read(self, opRands):
        # fn = self.mk_file_nm(self.src_dirs)
        fn = opRands[0]
        # DEBUG:file p_cephclient-Standard-PC-i440FX-PIIX-1996_regtest_1_s_1687313576 read
        self.op_starttime()
        fd = -1
        try:
            # next_fsz = self.get_next_file_size()
            next_fsz = self.get_file_size(fn)
            fd = os.open(fn, os.O_RDONLY | O_BINARY)
            self.log.info(
                "COMMAND: fd = os.open(%s, os.O_RDONLY | O_BINARY)"
                % fn
            )
            self.prepare_buf()
            rszkb = self.get_record_size_to_use()
            remaining_kb = next_fsz/1024
            while remaining_kb > 0:
                next_kb = min(rszkb, remaining_kb)
                rszbytes = int(next_kb * self.BYTES_PER_KB)
                bytesread = os.read(fd, rszbytes)
                self.log.debug(
                    "rszkb is %d, remaining_kb is %d and next_kb is %d" %
                    (rszkb, remaining_kb, next_kb)
                )
                self.log.info(
                    "COMMAND: os.read(fd, %d)"
                    % rszbytes
                )
                self.rq += 1
                # if len(bytesread) != rszbytes:
                #     raise MFRdWrExc(
                #         self.opname, self.filenum, self.rq, len(bytesread)
                #     )
                if self.verify_read:
                    # this is in fast path so avoid evaluating self.log.debug
                    # unless people really want to see it
                    if self.verbose:
                        self.log.debug(
                            "read fn %s next_fsz %u remain %u rszbytes %u bytesread %u"
                            % (fn, next_fsz, remaining_kb, rszbytes, len(bytesread))
                        )
                    if self.buf[0:rszbytes] != bytesread:
                        bytes_matched = len(bytesread)
                        for k in range(0, rszbytes):
                            if self.buf[k] != bytesread[k]:
                                bytes_matched = k
                                break
                        # self.log.debug('front of read buffer: %s' % bytesread.hex()[0:40])
                        raise MFRdWrExc(
                            "read: buffer contents matched up through byte %d"
                            % bytes_matched,
                            self.filenum,
                            self.rq,
                            len(bytesread),
                        )
                remaining_kb -= next_kb
        finally:
            if fd > -1:
                os.close(fd)
                self.log.info(
                    "COMMAND: os.close(fd)"
                )
        self.op_endtime(self.opname)

    def do_readdir(self, opRands):
        if self.hash_to_dir:
            raise SMFRunException("cannot do readdir test with --hash-into-dirs option")
        prev_dir = ""
        dir_map = {}
        file_count = 0

        fn = opRands[0]
        dir = os.path.dirname(fn)
        common_dir = None
        for d in self.top_dirs:
            if dir == d or dir.startswith(d + os.sep):
                common_dir = dir[len(d):]
                break
        if not common_dir:
            raise SMFRunException(
                "readdir: filename %s is not in any top dir in %s"
                % (fn, str(self.top_dirs))
            )
        if common_dir != prev_dir:
            if file_count != len(dir_map):
                raise MFRdWrExc(
                    ("readdir: not all files in " + "directory %s were found")
                    % prev_dir,
                    self.filenum,
                    self.rq,
                    0,
                )
            self.op_starttime()
            dir_contents = []
            for t in self.top_dirs:
                next_dir = t + common_dir
                dir_contents.extend(os.listdir(next_dir))
            self.op_endtime(self.opname)
            prev_dir = common_dir
            dir_map = {}
            for listdir_filename in dir_contents:
                if not listdir_filename[0] == "d":
                    dir_map[listdir_filename] = True  # only include files
            file_count = 0
        if not fn.startswith("d"):
            file_count += 1  # only count files, not directories
        if os.path.basename(fn) not in dir_map:
            raise MFRdWrExc(
                "readdir: file missing from directory %s" % prev_dir,
                self.filenum,
                self.rq,
                0,
            )

    # this operation simulates a user doing "ls -lR" on a big directory tree
    # eventually we'll be able to use readdirplus() system call
    # if python supports it?

    def do_rename(self, opRands):
        fn1 = opRands[0]
        fn2 = opRands[1]
        if self.dfs_type == "hmdfs":
            fn2 = hmdfs_same_dir_rename_target(fn1, fn2)
        self.op_starttime()
        os.rename(fn1, fn2)
        self.delete_generated_files(fn1)
        self.add_generated_files(fn2)
        self.op_endtime(self.opname)

    def do_delete(self, opRands):
        fn = opRands[0]
        self.op_starttime()
        os.unlink(fn)
        self.delete_generated_files(fn)
        self.op_endtime(self.opname)

    # unlike other ops, cleanup must always finish regardless of other threads

    def do_cleanup(self, opRands):
        top = self.top_dirs[0]
        if self.top_marker and self.top_marker not in top:
            self.log.error(
                "cleanup refused: %s does not contain marker %r"
                % (top, self.top_marker))
            return
        try:
            with os.scandir(top) as iterator:
                for entry in iterator:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            shutil.rmtree(entry.path)
                        else:
                            os.unlink(entry.path)
                    except OSError as exc:
                        # NFS sillyrename files may be busy; leave them
                        # behind and let the oracle filter them.
                        self.log.error("cleanup failed for %s: %s" % (entry.path, exc))
        except OSError as exc:
            self.log.error("cleanup failed for %s: %s" % (top, exc))
            return

        self.generated_dirs = []
        self.generated_files = []
        self.log.info("COMMAND: cleanup %s" % top)

    def old_do_workload(self):
        self.reset()
        for j in range(0, self.iterations + self.files_per_dir):
            self.file_dirs.append(self.mk_dir_name(j))
        self.start_log()
        self.log.info("do_workload: " + str(self))
        ensure_dir_exists(self.network_dir)
        if ["create", "mkdir", "swift-put"].__contains__(self.opname):
            self.make_all_subdirs()
        # create_biggest_buf() depends on init_random_seed()
        self.init_random_seed()
        self.biggest_buf = self.create_biggest_buf(False)
        if self.total_sz_kb > 0:
            self.files_between_checks = max(
                10, int(self.max_files_between_checks - self.total_sz_kb / 100)
            )
        try:
            self.wait_for_gate()
            self.start_time = time.time()
            o = self.opname
            func = Eris.workloads[o]
            func(self)  # call the do_ function for that workload type
        except KeyError as e:
            self.log.error("invalid workload type " + o)
            self.status = e.ENOKEY
        except KeyboardInterrupt as e:
            self.log.error("control-C (SIGINT) signal received, ending test")
            self.status = e.EINTR
        except OSError as e:
            self.status = e.errno
            self.log.error("OSError status %s seen" % e.errno)
            self.log.exception(e)
        except MFRdWrExc as e:
            self.status = errno.EIO
            self.log.error("MFRdWrExc seen")
            self.log.exception(e)
        if self.measure_rsptimes:
            self.save_rsptimes()
        if self.status != ok:
            self.log.error("invocation did not complete cleanly")
        if self.filenum != self.iterations:
            self.log.info("recorded throughput after " + str(self.filenum) + " files")
        self.log.info("finished %s" % self.opname)
        # this next call works fine with python 2.7
        # but not with python 2.6, why? do we need it?
        #    logging.shutdown()

        return self.status

    def do_workload(self,opRands, ano):
        self.start_log()
        self.status = ok
        self.log.info("do_workload: " + str(self) + ", with the anomaly:" + ano.value)
        # Only read needs the deterministic buffer now; create/write use
        # per-file random content.
        if self.opname == "read":
            self.biggest_buf = self.create_biggest_buf(False)
        max_kb = self.max_file_size_kb()
        if max_kb > 0:
            self.files_between_checks = max(
                10, int(self.max_files_between_checks - max_kb / 100)
            )
        try:
            self.start_time = time.time()
            o = self.opname
            func = Eris.workloads[o]
            func(self,opRands)  # call the do_ function for that workload type
            # TODO: re-write each do functions to support opRands
        except KeyError as e:
            self.log.error("invalid workload type " + o)
            self.status = e.ENOKEY
        except KeyboardInterrupt as e:
            self.log.error("control-C (SIGINT) signal received, ending test")
            self.status = e.EINTR
        except OSError as e:
            self.status = e.errno
            self.log.error("OSError status %s seen" % e.errno)
            self.log.exception(e)
        except MFRdWrExc as e:
            self.status = errno.EIO
            self.log.error("MFRdWrExc seen")
            self.log.exception(e)
        if self.measure_rsptimes:
            self.save_rsptimes()
        if self.status != ok:
            self.log.error("invocation did not complete cleanly")
        self.log.info("finished %s" % self.opname)
        # this next call works fine with python 2.7
        # but not with python 2.6, why? do we need it?
        #    logging.shutdown()

        return self.status

    # we look up the function for the workload type
    # by workload name in this dictionary (hash table)

    workloads = {
        "create": do_create,
        "delete": do_delete,
        "symlink": do_symlink,
        "hardlink": do_hardlink,
        "mkdir": do_mkdir,
        "rmdir": do_rmdir,
        "readdir": do_readdir,
        "chmod": do_chmod,
        "append": do_append,
        "overwrite": do_overwrite,
        "truncate-overwrite": do_truncate_overwrite,
        "read": do_read,
        "rename": do_rename,
        "cleanup": do_cleanup,
    }

class Fuzzer():
    # run before every test
    def setUp(self, config, client_idx):
        self.invok = Eris()
        self.invok.dfs_type = config.dfs_type
        self.invok.opname = "create"
        self.invok.iterations = 1
        self.invok.files_per_dir = 5
        self.invok.dirs_per_dir = 2
        self.invok.verbose = config.verbose
        self.invok.finish_all_rq = True
        self.invok.tid = "client%d" % client_idx
        self.invok.tmp_dir = config.run_dir
        self.invok.top_marker = config.top_marker
        self.invok.op_delay_sec = config.per_op_delay_sec
        self.invok.max_file_size_cap_kb = config.max_file_size_kb
        self.invok.verify_read = False
        self.invok.randstate.seed(config.seed + client_idx)
        if config.filesize == "weighted":
            self.invok.filesize_distr = Eris.fsdistr_weighted
            self.invok.total_sz_kb = 0
        elif config.filesize == "fixed":
            self.invok.filesize_distr = Eris.fsdistr_fixed
            self.invok.total_sz_kb = config.fixed_size_kb
        else:
            self.invok.filesize_distr = Eris.fsdistr_random_exponential
            self.invok.total_sz_kb = config.exponential_mean_kb

    def deltree(self, topdir):
        if not os.path.exists(topdir):
            return
        if not os.path.isdir(topdir):
            return
        for dir, subdirs, files in os.walk(topdir, topdown=False):
            for f in files:
                os.unlink(join(dir, f))
            for d in subdirs:
                os.rmdir(join(dir, d))
        os.rmdir(topdir)

    def chk_status(self):
        if self.invok.status != ok:
            raise SMFRunException(
                "test failed, check log file %s" % self.invok.log_fn()
            )

    def runTest(self, opName, opRands, ano=Ano.NORMAL):
        # ensure_deleted(self.invok.stonewall_fn())
        self.invok.opname = opName
        self.invok.do_workload(opRands, ano)
        # self.chk_status()

    def lastFileNameInTest(self, tree):
            # Change here to get the actual filenum
            return self.invok.mk_file_nm(tree, self.invok.filenum - 1)

    def checkDirListEmpty(self, emptyDirList):
        for d in emptyDirList:
            if exists(d):
                assert os.listdir(d) == []

    def cleanup_files(self):
        self.runTest("cleanup",[])

    def reset_top(self,top, runtime_tree):
        self.invok.set_top([top])
        self.invok.reset_tree(top, runtime_tree)

    def __getstate__(self):
        # multiprocessing with the spawn start method would otherwise try
        # to pickle an open logging.Logger and a 1MB buffer.
        state = self.__dict__.copy()
        invok = copy.copy(state.get("invok"))
        if invok is not None:
            invok.log = None
            invok.biggest_buf = None
            invok.buf = None
            # Child processes only execute one operation; they never select
            # paths, so the (potentially large) tree view is not needed.
            invok.file_tree = None
        state["invok"] = invok
        return state

ok = 0
from commands import *

def mutate_chosen_basic_program(basic_program):
    commands = get_commands()
    com_name = []
    com_weight = []
    for can_com in commands:
        com_name.append(can_com["name"])
        com_weight.append(can_com["weight"])
    for id in range(0,len(basic_program)):
        if random.random() <= 0.1: # 10% possiblity to mutate
            new_command = random.choices(com_name, weights=com_weight, k=1)[0]
            basic_program[id] = new_command
        else:
            continue
    return basic_program

def generate_cur_program(command_num, program_pool):
    # should return the current program
    # if program_pool:
    #     # we choose based on an existing program
    #     chosen_basic_program = random.choice(program_pool)
    #     res_program = mutate_chosen_basic_program(chosen_basic_program)
    #     return res_program
    
    #  if the program pool is empty
    commands = get_commands()
    res_program = []
    for i in range(0, command_num):
        # decide the i_th command in this program
        com_name = []
        com_weight = []
        for can_com in commands:
            # if the current candidate command has a pre command and the command is not in the program yet
            if (len(can_com["pre_command"]) != 0) and (can_com["pre_command"][0] not in res_program):
                continue
            com_name.append(can_com["name"])
            com_weight.append(can_com["weight"])
        # choose a command according to its weight
        # print(com_name)
        # print(com_weight)
        chosen_command = random.choices(com_name, weights=com_weight, k=1)[0]
        res_program.append(chosen_command)
    return res_program


_PRCTL_LIBC = None
_PR_SET_NAME = 15


def _set_workload_comm(name: bytes = b"horcrux-cli") -> None:
    """Set the current child thread's comm for the HMDFS/NFS BPF filters."""
    global _PRCTL_LIBC
    if os.name != "posix":
        return
    if _PRCTL_LIBC is None:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl.argtypes = [
            ctypes.c_int, ctypes.c_char_p,
            ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
        ]
        libc.prctl.restype = ctypes.c_int
        _PRCTL_LIBC = libc
    if _PRCTL_LIBC.prctl(
            _PR_SET_NAME, ctypes.c_char_p(name), 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(
            err, "prctl(PR_SET_NAME) failed: %s" % os.strerror(err))


def _client_index_from_tid(tid):
    if not isinstance(tid, str) or not re.fullmatch(r"client[0-9]+", tid):
        raise ValueError("invalid client tid %r" % (tid,))
    return int(tid[len("client"):])


class Execute_Program(multiprocessing.Process):
    def __init__(self,fuzzer,command,params,ano,delay_ano_sec=2.0):
        multiprocessing.Process.__init__(self)
        self.fuzzer = fuzzer
        self.command = command
        self.params = params
        self.ano = ano
        self.delay_ano_sec = delay_ano_sec
    def run(self):
        try:
            if self.ano == Ano.DELAY:
                time.sleep(self.delay_ano_sec)
            round_dir = os.environ.get("HORCRUX_FEEDBACK_ROUND_DIR")
            if not round_dir:
                self.fuzzer.runTest(self.command, self.params, self.ano)
                return
            tid = getattr(self.fuzzer.invok, "tid", "")
            try:
                client = _client_index_from_tid(tid)
            except ValueError as exc:
                raise RuntimeError(str(exc))
            mount = ""
            tops = getattr(self.fuzzer.invok, "top_dirs", None) or []
            if tops:
                mount = tops[0]
            round_id = int(os.environ.get("HORCRUX_FEEDBACK_ROUND_ID", "0"))
            dfs_type = os.environ.get("HORCRUX_FEEDBACK_DFS", "")
            if dfs_type in ("hmdfs", "nfs"):
                _set_workload_comm()
            ucov = None
            operation_error = None
            if dfs_type in ("glusterfs", "orangefs"):
                ucov = UcovClient(client, round_dir, round_id=round_id)
                if not ucov.start():
                    raise RuntimeError(
                        "ucov client start failed: %s" %
                        "; ".join(ucov.diag))
            # GlusterFS/OrangeFS FUSE client coverage is userspace ucov only,
            # matching EIFuzz/Monarch in_userspace=1. NFS/HMDFS keep client KCOV.
            kcov = None
            if dfs_type not in ("glusterfs", "orangefs"):
                kcov = KcovSampler()
                try:
                    kcov.__enter__()
                except Exception as exc:
                    kcov.diag.append("KCOV init failed: %s" % exc)
                    try:
                        kcov.__exit__(None, None, None)
                    except Exception:
                        pass
            try:
                try:
                    with CallRecorder(
                        round_dir=round_dir,
                        round_id=round_id,
                        client=client,
                        mount=mount,
                        dfs_type=dfs_type,
                    ) as recorder:
                        if recorder.failed:
                            raise RuntimeError(
                                "call recorder unavailable: %s" %
                                "; ".join(recorder.diag))
                        self.fuzzer.runTest(
                            self.command, self.params, self.ano)
                        if recorder.failed:
                            raise RuntimeError(
                                "call recorder failed: %s" %
                                "; ".join(recorder.diag))
                    if recorder.failed:
                        raise RuntimeError(
                            "call recorder cleanup failed: %s" %
                            "; ".join(recorder.diag))
                except Exception as exc:
                    operation_error = exc
                finally:
                    if kcov is not None:
                        try:
                            kcov.stop()
                            pcs, truncated = kcov.read()
                            kcov_available = kcov.available
                            kcov_error = "; ".join(kcov.diag)
                            kcov_notes = list(kcov.notes)
                            kcov_path = os.path.join(
                                round_dir, "client%d.kcov.jsonl" % client)
                            with open(kcov_path, "w",
                                      encoding="utf-8") as handle:
                                handle.write(json.dumps({
                                    "round_id": round_id,
                                    "client": client,
                                    "source": "kcov",
                                    "pcs": pcs,
                                    "truncated": truncated,
                                    "available": kcov_available,
                                    "error": kcov_error,
                                    "notes": kcov_notes,
                                }, sort_keys=True) + "\n")
                        except Exception as exc:
                            if operation_error is None:
                                operation_error = exc
                    try:
                        if ucov is not None and not ucov.stop():
                            if operation_error is None:
                                operation_error = RuntimeError(
                                    "ucov client stop failed: %s" %
                                    "; ".join(ucov.diag))
                    except Exception as exc:
                        if operation_error is None:
                            operation_error = exc
                    if kcov is not None:
                        try:
                            kcov.__exit__(None, None, None)
                        except Exception as exc:
                            if operation_error is None:
                                operation_error = exc
            finally:
                if kcov is not None and (
                        kcov.available or kcov.fd is not None):
                    try:
                        kcov.__exit__(None, None, None)
                    except Exception:
                        pass
            if operation_error is not None:
                raise operation_error
        except Exception:
            # The parent checks exitcode and discards the round; never
            # report a failed child as a successful execution.
            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)
        # execute done

# The old no-argument check_oracle()/record_program() helpers were tied to
# the Ceph-only oracle.  The driver now calls oracle_generic.check_round()
# and run_utils.record_bug(); the Ceph path calls check_ceph_oracle()
# directly in run_fuzzing().

# create the concurrent commands for each client to exeucte the command concurrently
def create_horcrux(cur_command):
    if ["append","overwrite","truncate-overwrite"].__contains__(cur_command):
        candidates = ["append","overwrite","truncate-overwrite"]
        chosen_horcrux = random.choice(candidates)
        return chosen_horcrux
    elif ["rename","symlink","delete","chmod","hardlink"].__contains__(cur_command):
        candidates = ["rename","symlink","delete","chmod","hardlink"]
        chosen_horcrux = random.choice(candidates)
        return chosen_horcrux
    elif ["create", "mkdir", "rmdir"].__contains__(cur_command):
        candidates = ["create", "mkdir", "rmdir"]
        chosen_horcrux = random.choice(candidates)
        return chosen_horcrux
    return cur_command

def hmdfs_same_dir_rename_target(src, dst):
    """Keep an HMDFS merge_view rename inside the source directory.

    hmdfs_rename_merge() returns -EPERM when the old and new parents differ.
    The fuzzer TOP is the merge_view, so HMDFS renames must preserve dirname.
    """
    src_dir = os.path.dirname(src)
    if src_dir == os.path.dirname(dst):
        return dst
    return os.path.join(src_dir, os.path.basename(dst))


def _select_para_unchecked(file_tree, cur_command, dfs_type=None):
    if ["append","delete","chmod","overwrite","truncate-overwrite"].__contains__(cur_command):
        # for these commands return an existing file
        current_files = file_tree.get_all_files()
        selected_para = [random.choice(current_files)]
        return selected_para
    elif ["rename","symlink","hardlink"].__contains__(cur_command):
        # for these commands return an existing file and a new file name
        current_files = file_tree.get_all_files()
        existing_file = random.choice(current_files)
        # generate new file name
        prefix = "Eris_"
        middle = get_random_string(10)
        suffix = str(int(time.time()))
        file_type = get_random_string(3)

        if cur_command == "rename" and dfs_type == "hmdfs":
            symfile_dir = os.path.dirname(existing_file)
        else:
            symfile_dir = random.choice(file_tree.get_all_dirs())

        new_file = symfile_dir + "/" + prefix + middle + "_" + suffix + "." + file_type
        selected_para = [existing_file, new_file]
        if cur_command == "rename" and dfs_type == "hmdfs":
            selected_para[1] = hmdfs_same_dir_rename_target(
                selected_para[0], selected_para[1])
        return selected_para
    elif ["create"].__contains__(cur_command):
        current_dirs = file_tree.get_all_dirs()
        current_dirs.append(file_tree.get_path())
        prefix_dir = random.choice(current_dirs)
        # for these commands return a new file name
        prefix = "Eris_"
        middle = get_random_string(10)
        suffix = str(int(time.time()))
        file_type = get_random_string(3)
        # Eris_dfjkaghkhe_2387471094.age
        new_file = prefix_dir + "/" + prefix + middle + "_" + suffix + "." + file_type
        return [new_file]
    elif ["mkdir"].__contains__(cur_command):
        # return a new dir name
        current_dirs = file_tree.get_all_dirs()
        current_dirs.append(file_tree.get_path())
        prefix_dir = random.choice(current_dirs)
        # generate new dir name
        prefix = "Eris_"
        middle = get_random_string(10)
        suffix = str(time.time())
        file_type = "d"
        # Eris_dfjkaghkhe_2387471094.d    
        new_dir = prefix_dir + "/" + prefix + middle + "_" + suffix + "." + file_type
        return [new_dir]
    elif ["rmdir"].__contains__(cur_command):
        # return an existing dir name
        current_dirs = file_tree.get_all_dirs()
        selected_para = random.choice(current_dirs)
        return [selected_para]
    else:
        return []


def _valid_test_path(file_tree, path):
    """True for a real test path: under TOP, but not TOP itself."""
    try:
        root = os.path.normpath(os.path.abspath(file_tree.get_path()))
        candidate = os.path.normpath(os.path.abspath(path))
    except (OSError, TypeError, ValueError):
        return False
    if candidate == root:
        return False
    try:
        return os.path.commonpath([candidate, root]) == root
    except (OSError, TypeError, ValueError):
        return False


def select_para(file_tree, cur_command, dfs_type=None):
    params = _select_para_unchecked(file_tree, cur_command, dfs_type)
    if params and not all(_valid_test_path(file_tree, p) for p in params):
        return []
    return params


def _father_below_root(file_tree, path):
    father = file_tree.get_father(path)
    if not _valid_test_path(file_tree, father):
        return None
    return father


def top_level_param_indices(params, top):
    """Indices of root parameters that are TOP itself or direct children."""
    top = os.path.normpath(top)
    indices = set()
    for index, path in enumerate(params):
        path = os.path.normpath(path)
        if path == top or os.path.dirname(path) == top:
            indices.add(index)
    return indices


def _select_para_under_guidance_unchecked(file_tree, parallel_op, root_paras,
                                           dfs_type=None):
    cur_command = parallel_op.opcode
    if ["append","delete","chmod","overwrite","truncate-overwrite"].__contains__(cur_command):
        # for these commands return an existing file, one-one relation or two-one relation
        #  if the root operation has one parameter, which is the same as the parallel operation
        root_para0 = root_paras[0]
        relation = parallel_op.relation[0]
        selected_para = []
        if relation == Relation.SELF: # the selected parameter should be exactly the same as the root oepration
            selected_para.append(root_para0)
        elif relation == Relation.FATHER: # the selected parameter should be the father of the root oepration
            father = _father_below_root(file_tree, root_para0)
            if father is None:
                return []
            selected_para.append(father)
        elif relation == Relation.SON: # the selected parameter should be the son of the root oepration
            childs = file_tree.get_child(root_para0)
            child = random.choice(childs)
            selected_para.append(child)
        else: # the selected parameter should be noRel
            current_files = file_tree.get_all_files()
            selected_para = [random.choice(current_files)]
        print("Select relation:",relation)
        print("Root para:",root_para0)
        print("Selected para",selected_para)
        return selected_para
    
    elif ["rename","symlink","hardlink"].__contains__(cur_command):
        # for these commands return an existing file and a new file name, one-two or two-two
        root_para0 = root_paras[0]
        relation = parallel_op.relation[0]
        print("Select relation:",relation)
        selected_para = []
        if relation == Relation.SELF: # the selected parameter should be exactly the same as the root oepration
            selected_para.append(root_para0)
        elif relation == Relation.FATHER: # the selected parameter should be the father of the root oepration
            father = _father_below_root(file_tree, root_para0)
            if father is None:
                return []
            selected_para.append(father)
        elif relation == Relation.SON: # the selected parameter should be the son of the root oepration
            childs = file_tree.get_child(root_para0)
            child = random.choice(childs)
            selected_para.append(child)
        else: # the selected parameter should be noRel
            current_files = file_tree.get_all_files()
            selected_para = [random.choice(current_files)]
        if len(root_paras) == 1:
            #  the root operation has no second param
            # generate new file name
            prefix = "Eris_"
            middle = get_random_string(10)
            suffix = str(int(time.time()))
            file_type = get_random_string(3)

            if cur_command == "rename" and dfs_type == "hmdfs":
                symfile_dir = os.path.dirname(selected_para[0])
            else:
                symfile_dir = random.choice(file_tree.get_all_dirs())

            new_file = symfile_dir + "/" + prefix + middle + "_" + suffix + "." + file_type
            selected_para.append(new_file)
        else:
            root_para1 = root_paras[1]
            relation = parallel_op.relation[1]
            # selected_para = []
            if relation == Relation.SELF: # the selected parameter should be exactly the same as the root oepration
                selected_para.append(root_para1)
            elif relation == Relation.FATHER: # the selected parameter should be the father of the root oepration
                father = _father_below_root(file_tree, root_para1)
                if father is None:
                    return []
                selected_para.append(father)
            elif relation == Relation.SON: # the selected parameter should be the son of the root oepration
                childs = file_tree.get_child(root_para1)
                child = random.choice(childs)
                selected_para.append(child)
            else: # the selected parameter should be noRel
                prefix = "Eris_"
                middle = get_random_string(10)
                suffix = str(int(time.time()))
                file_type = get_random_string(3)

                if cur_command == "rename" and dfs_type == "hmdfs":
                    symfile_dir = os.path.dirname(selected_para[0])
                else:
                    symfile_dir = random.choice(file_tree.get_all_dirs())

                new_file = symfile_dir + "/" + prefix + middle + "_" + suffix + "." + file_type
                selected_para.append(new_file)
        if cur_command == "rename" and dfs_type == "hmdfs" and len(selected_para) == 2:
            selected_para[1] = hmdfs_same_dir_rename_target(
                selected_para[0], selected_para[1])
        return selected_para
    elif ["create"].__contains__(cur_command):
        root_para0 = root_paras[0]
        relation = parallel_op.relation[0]
        print("Select relation:",relation)
        selected_para = []
        if relation == Relation.SELF: # the selected parameter should be exactly the same as the root oepration
            selected_para.append(root_para0)
        elif relation == Relation.FATHER: # the selected parameter should be the father of the root oepration
            father = _father_below_root(file_tree, root_para0)
            if father is None:
                return []
            selected_para.append(father)
        elif relation == Relation.SON: # the selected parameter should be the son of the root oepration
            childs = file_tree.get_child(root_para0)
            child = random.choice(childs)
            selected_para.append(child)
        else: # the selected parameter should be noRel
            current_dirs = file_tree.get_all_dirs()
            current_dirs.append(file_tree.get_path())
            prefix_dir = random.choice(current_dirs)
            # for these commands return a new file name
            prefix = "Eris_"
            middle = get_random_string(10)
            suffix = str(int(time.time()))
            file_type = get_random_string(3)
            # Eris_dfjkaghkhe_2387471094.age
            new_file = prefix_dir + "/" + prefix + middle + "_" + suffix + "." + file_type
            selected_para = [new_file]
        return selected_para
    
    elif ["mkdir"].__contains__(cur_command):
        # return a new dir name
        root_para0 = root_paras[0]
        relation = parallel_op.relation[0]
        print("Select relation:",relation)
        selected_para = []
        if relation == Relation.SELF: # the selected parameter should be exactly the same as the root oepration
            selected_para.append(root_para0)
        elif relation == Relation.FATHER: # the selected parameter should be the father of the root oepration
            father = _father_below_root(file_tree, root_para0)
            if father is None:
                return []
            selected_para.append(father)
        elif relation == Relation.SON: # the selected parameter should be the son of the root oepration
            childs = file_tree.get_child(root_para0)
            child = random.choice(childs)
            selected_para.append(child)
        else: # the selected parameter should be noRel
            current_dirs = file_tree.get_all_dirs()
            current_dirs.append(file_tree.get_path())
            prefix_dir = random.choice(current_dirs)
            # generate new dir name
            prefix = "Eris_"
            middle = get_random_string(10)
            suffix = str(time.time())
            file_type = "d"
            # Eris_dfjkaghkhe_2387471094.d    
            new_dir = prefix_dir + "/" + prefix + middle + "_" + suffix + "." + file_type
            selected_para = [new_dir]
        return selected_para
    elif ["rmdir"].__contains__(cur_command):
        # return an existing dir name
        root_para0 = root_paras[0]
        relation = parallel_op.relation[0]
        print("Select relation:",relation)
        selected_para = []
        if relation == Relation.SELF: # the selected parameter should be exactly the same as the root oepration
            selected_para.append(root_para0)
        elif relation == Relation.FATHER: # the selected parameter should be the father of the root oepration
            father = _father_below_root(file_tree, root_para0)
            if father is None:
                return []
            selected_para.append(father)
        elif relation == Relation.SON: # the selected parameter should be the son of the root oepration
            childs = file_tree.get_child(root_para0)
            child = random.choice(childs)
            selected_para.append(child)
        else: # the selected parameter should be noRel
            current_dirs = file_tree.get_all_dirs()
            selected_para.append(random.choice(current_dirs))
        return selected_para
    else:
        return []


def select_para_under_guidance(file_tree, parallel_op, root_paras,
                               dfs_type=None):
    params = _select_para_under_guidance_unchecked(
        file_tree, parallel_op, root_paras, dfs_type)
    if params and not all(_valid_test_path(file_tree, p) for p in params):
        return []
    return params


def get_random_string(length):
    # choose from all lowercase letter
    letters = string.ascii_lowercase
    result_str = ''.join(random.choice(letters) for i in range(length))
    return result_str

def remap_path(path_str, origin_top, new_top):
    """Map a path under one mount prefix to the same relative path under
    another mount prefix.  Unlike the old split()-based helper this never
    raises when the prefix is absent."""
    origin = os.path.normpath(origin_top)
    new = os.path.normpath(new_top)
    path_norm = os.path.normpath(path_str)
    if path_norm == origin:
        return new
    prefix = origin + os.sep
    if path_norm.startswith(prefix):
        return os.path.join(new, os.path.relpath(path_norm, origin))
    raise ValueError("path %r is not under %r" % (path_str, origin_top))


def should_update_guidance(round_was_dirty, confirm_period, max_period):
    """Reproduce Horcrux's global high-water-mark update rule.

    Dirty-baseline rounds are an artifact of this port (the original had no
    restore loop), so they are excluded.  Failed clean rounds are *not*
    excluded: the original updater runs after the oracle loop regardless of
    whether the final check passed or found a bug.
    """
    return (not round_was_dirty) and confirm_period >= max_period


def startup_oracle_settings(config, baseline_dirty):
    """Pick retry/settle settings for the startup consistency check.

    A resumed dirty baseline is the same condition the main loop handles,
    so it must use the baseline oracle budget instead of the clean-start
    budget.
    """
    if baseline_dirty:
        return (config.baseline_oracle_retries,
                config.baseline_settle_sec,
                config.baseline_settle_sec)
    return (config.oracle_retries,
            config.oracle_retry_sec,
            config.oracle_settle_sec)


def _startup_continue_dirty(baseline_dirty, startup_error):
    """Continue a resumed dirty baseline after a clean-check diff.

    A hard error (dead mount, oracle exception) is still fatal; only a
    completed check that found differences is allowed to continue.
    """
    return bool(baseline_dirty and startup_error is None)


def _atomic_write_json(path: str, payload: dict) -> None:
    if not path:
        return
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_stop_marker(path: str, payload: dict) -> None:
    """Atomically write the campaign recovery marker before exiting."""
    _atomic_write_json(path, payload)


def _write_started_marker(run_dir: str) -> None:
    """Record that the startup consistency check allowed fuzzing to start."""
    _atomic_write_json(
        os.path.join(run_dir, "fuzzer_started.json"),
        {"pid": os.getpid(), "started_at": time.time()},
    )


class MetaDataVariant:
    def __init__(self):
        self.max_delta_width = 0
        self.max_delta_depth = 0
        self.max_delta_meta = 0
        
        self.cur_width = 0
        self.cur_depth = 0
        self.cur_meta = 0
    
    def get_max_delta_width(self):
        return self.max_delta_width
    
    def get_max_delta_depth(self):
        return self.max_delta_depth

    def get_max_delta_meta(self):
        return self.max_delta_meta

    def set_max_delta_width(self, width):
        self.max_delta_width = width
    
    def set_max_delta_depth(self, depth):
        self.max_delta_depth = depth

    def set_max_delta_meta(self, meta):
        self.max_delta_meta = meta

    # setter and getter for cur values
    def get_cur_width(self):
        return self.cur_width
    
    def get_cur_depth(self):
        return self.cur_depth

    def get_cur_meta(self):
        return self.cur_meta

    def set_cur_width(self, width):
        self.cur_width = width
    
    def set_cur_depth(self, depth):
        self.cur_depth = depth

    def set_cur_meta(self, meta):
        self.cur_meta = meta

    # get the latest delta_width
    def update_delta_width(self, tree):
        tree.update_tree()
        new_width = tree.get_cur_width()
        delta_width = abs(new_width - self.cur_width)
        return delta_width

    # get the latest delta_depth
    def update_delta_depth(self, tree):
        tree.update_tree()
        new_depth = tree.get_cur_depth()
        delta_depth = abs(new_depth - self.cur_depth)
        return delta_depth

def _run_processes(processes, config):
    """Start the per-client processes and return True if a round aborted."""
    aborted = False
    if config.serial:
        for process in processes:
            if aborted:
                break
            process.start()
            process.join(config.operation_timeout_sec)
            if process.is_alive():
                aborted = True
                process.terminate()
                process.join(5)
                if process.is_alive():
                    process.kill()
                    process.join(5)
            elif process.exitcode != 0:
                aborted = True
    else:
        for process in processes:
            process.start()
        if config.start_delay_sec > 0:
            time.sleep(config.start_delay_sec)
        for process in processes:
            process.join(config.operation_timeout_sec)
            if process.is_alive():
                aborted = True
        for process in processes:
            if not process.is_alive() and process.exitcode != 0:
                aborted = True
        if aborted:
            for process in processes:
                if process.is_alive():
                    process.terminate()
            for process in processes:
                if process.is_alive():
                    process.join(5)
                if process.is_alive():
                    process.kill()
                    process.join(5)
    return aborted


def _verify_oracle(config, mounts, settle_sec):
    """One post-restore verification pass.  Returns (ok, snapshots, diags)."""
    if config.dfs_type == "ceph":
        return check_ceph_oracle(), None, []
    ok, snaps, _diffs, diags = check_round(
        mounts, config.dfs_type,
        retries=1,
        retry_sec=0.0,
        settle_sec=settle_sec,
        skip_root=config.skip_root)
    return ok, snaps, diags


def _adopt_restored_tree(config, mounts, seed_tree, runtime_tree, driver_log,
                         snapshots=None):
    """After a successful restore verification, use the seed tree only if
    the observed tree actually matches it; otherwise use the observed tree."""
    if snapshots:
        actual = TreeState()
        actual.rebuild_from_union(snapshots, config.dfs_type)
    else:
        actual = TreeState.from_mounts(mounts)
    if actual.files == seed_tree.files and actual.dirs == seed_tree.dirs:
        runtime_tree.replace_with(seed_tree)
    else:
        driver_log.warning(
            "restore tree differs from seed; using the observed tree")
        runtime_tree.replace_with(actual)


def _preprocess_horcrux(fuzzers, mounts, runtime_tree, driver_log, config):
    for mount in mounts:
        if config.top_marker and config.top_marker not in mount:
            raise RuntimeError(
                "cleanup refused: %s does not contain marker %r"
                % (mount, config.top_marker))
    driver_log.info("pre-processing: cleanup + 200 dirs + 200 files")
    for fuzzer in fuzzers:
        fuzzer.cleanup_files()
    runtime_tree.clear()
    runtime_tree.rebuild_from_mounts(mounts)
    if runtime_tree.files or runtime_tree.dirs:
        raise RuntimeError("cleanup incomplete; refusing to pre-process")

    for phase, op, count in (("directories", "mkdir", 200), ("files", "create", 200)):
        for index in range(count):
            try:
                params = select_para(fuzzers[0].invok.file_tree, op,
                                     config.dfs_type)
            except (IndexError, ValueError):
                params = []
            if not params:
                driver_log.warning(
                    "pre-process stopped early at %s %d" % (phase, index))
                break
            fuzzers[0].runTest(op, params)
            runtime_tree.add_abs_path(params[0], mounts[0])
        driver_log.info("pre-process %s done" % phase)


def _write_aborted_row(csv_file, iteration, exec_start, exec_end,
                       exec_period, result, max_period, update_count,
                       dirty_start, oracle_sec=0.0, confirm_period=0.0):
    """Write a 14-column row for an aborted round or an oracle error."""
    csv_file.write(
        "%d,%.6f,%.6f,%.6f,%.6f,%s,,,1,%.6f,"
        "%.6f,0,%d,%d\n" % (
            iteration, exec_start, exec_end, exec_period, oracle_sec,
            result, confirm_period, max_period, update_count,
            dirty_start))


def _open_run_csv(path: str, header: str, resume: bool):
    append = bool(resume and os.path.exists(path) and
                  os.path.getsize(path) > 0)
    handle = open(path, "a" if append else "w", encoding="utf-8")
    if not append:
        handle.write(header)
    return handle


def _load_consistency_signatures(path: str) -> set:
    signatures = set()
    try:
        with open(path, "r", encoding="utf-8", errors="replace",
                  newline="") as handle:
            for row in csv.DictReader(handle):
                signature = row.get("signature") or ""
                if signature:
                    signatures.add(signature)
    except (OSError, UnicodeDecodeError, csv.Error):
        pass
    return signatures


def _resume_progress(feedback_session):
    """Return (loop iteration, executed rounds, bugs) for a resumed run."""
    return (feedback_session.next_round - 1,
            feedback_session.resume_executed,
            feedback_session.resume_bugs)


def run_fuzzing(config):
    if config.dry_run:
        print_dry_run(config)
        return

    mounts = list(config.mounts)
    num_clients = len(mounts)
    os.makedirs(config.run_dir, exist_ok=True)
    driver_log = DriverLog(config.run_dir)
    if getattr(config, "collect_feedback", False):
        dag_bin = getattr(config, "dag_bin", "")
        if (getattr(config, "feedback_keep", "raw") == "summary"
                and not dag_bin):
            driver_log.error(
                "--feedback-keep summary requires --dag-bin")
            raise SystemExit(2)
        if dag_bin:
            resolved = resolve_executable(dag_bin)
            if not resolved:
                driver_log.error(
                    "--dag-bin not found or not executable: %s" % dag_bin)
                raise SystemExit(2)
            config.dag_bin = resolved
    feedback_root = getattr(config, "feedback_dir", "") or config.run_dir
    guidance_file = guidance_path(config.run_dir)
    if (not getattr(config, "resume_feedback", False)
            and os.path.exists(guidance_file)):
        driver_log.error(
            "guidance state already exists at %s; use --resume-feedback "
            "or a new --run-dir" % guidance_file)
        raise SystemExit(2)
    if (getattr(config, "collect_feedback", False)
            and not getattr(config, "resume_feedback", False)):
        try:
            check_feedback_root(feedback_root)
        except RuntimeError as exc:
            driver_log.error(str(exc))
            raise SystemExit(2)
    write_json(os.path.join(config.run_dir, "config.json"), config)
    try:
        feedback_session = FeedbackSession(
            feedback_root,
            config.dfs_type,
            mounts,
            enabled=bool(getattr(config, "collect_feedback", False)),
            feedback_keep=getattr(config, "feedback_keep", "raw"),
            feedback_stats_interval_sec=getattr(
                config, "feedback_stats_interval_sec", 10.0),
            resume_feedback=getattr(config, "resume_feedback", False),
            dag_bin=getattr(config, "dag_bin", ""),
            trace_bin=getattr(config, "trace_bin", ""),
            server_cov_bin=getattr(config, "server_cov_bin", ""),
            server_cov_socket=getattr(config, "server_cov_socket", ""),
            trace_bpf=getattr(config, "trace_bpf", ""),
            glusterfs_fuse_so=getattr(config, "glusterfs_fuse_so", ""),
            glusterfs_trace_root=getattr(config, "glusterfs_trace_root", ""),
            orangefs_fuse_bin=getattr(config, "orangefs_fuse_bin", ""),
            orangefs_ucov_so=getattr(config, "orangefs_ucov_so", ""),
            orangefs_libfuse_so=getattr(config, "orangefs_libfuse_so", ""),
            orangefs_trace_root=getattr(config, "orangefs_trace_root", ""),
            trace_drain_ms=getattr(config, "trace_drain_ms", 100),
            skip_root=config.skip_root,
            warn=driver_log.warning,
        )
    except Exception as exc:
        driver_log.error("feedback session unavailable: %s" % exc)
        raise SystemExit(2)
    driver_log.info("starting: %s" % config.as_dict())
    random.seed(config.seed)
    configure_commands(config.dfs_type)

    # Guidance state must be restored before any code path that consumes the
    # process-global random stream (including --initial-tree horcrux's
    # pre-processing), and before the main fuzzing loop starts.
    command_map = CommandMap()
    try:
        guidance = load_or_reconstruct_guidance(
            config.run_dir, config, command_map)
        apply_sparse_weights(command_map, guidance.weights)
    except GuidanceError as exc:
        driver_log.error("guidance state unavailable: %s" % exc)
        raise SystemExit(2)
    guidance_resumed = bool(
        getattr(config, "resume_feedback", False)
        and os.path.isfile(guidance_file))
    guidance_fallback = bool(
        getattr(config, "resume_feedback", False)
        and not os.path.isfile(guidance_file))
    guidance_save_error = ""
    guidance_random_restored = False
    guidance_iteration = guidance.iteration
    max_period = guidance.max_period
    last_confirm_period = guidance.last_confirm_period
    update_count = guidance.update_count
    last_update_iteration = guidance.last_update_iteration
    baseline_dirty = guidance.baseline_dirty
    baseline_dirty_since_iteration = guidance.baseline_dirty_since_iteration
    if baseline_dirty and baseline_dirty_since_iteration < 0:
        baseline_dirty_since_iteration = max(0, guidance_iteration)
    if guidance.random_state is not None:
        try:
            random.setstate(random_state_from_json(guidance.random_state))
            guidance_random_restored = True
        except GuidanceError as exc:
            driver_log.warning("guidance random state ignored: %s" % exc)
    for message in guidance.diag:
        driver_log.warning(message)

    runtime_tree = TreeState()
    if config.initial_tree != "horcrux":
        # Scan before constructing the FileTree views so their cached
        # tree_json is populated, exactly like reset_top() did originally.
        runtime_tree.rebuild_from_mounts(mounts)
        if not runtime_tree.files and not runtime_tree.dirs:
            raise RuntimeError(
                "initial tree is empty; provision it or use "
                "--initial-tree horcrux")

    fuzzers = []
    for n in range(num_clients):
        fuzzer = Fuzzer()
        fuzzer.setUp(config, n)
        fuzzer.reset_top(mounts[n], runtime_tree)
        fuzzers.append(fuzzer)

    if config.initial_tree == "horcrux":
        _preprocess_horcrux(fuzzers, mounts, runtime_tree, driver_log, config)

    seed_tree = runtime_tree.clone()
    write_json(os.path.join(config.run_dir, "seed_tree.json"), seed_tree.to_dict())
    driver_log.info("initial tree: %d files, %d dirs" % (
        len(seed_tree.files), len(seed_tree.dirs)))

    startup_ok = True
    startup_allowed = True
    startup_error = None
    startup_dirty_continued = False
    if not config.skip_initial_check:
        driver_log.info("startup consistency check (%s)" % config.dfs_type)
        startup_start = time.time()
        retries, retry_sec, settle_sec = startup_oracle_settings(
            config, baseline_dirty)
        try:
            if config.dfs_type == "ceph":
                startup_ok = check_ceph_oracle()
                startup_diffs = [] if startup_ok else ["ceph oracle failed"]
                startup_diags = []
            else:
                startup_ok, startup_snaps, startup_diffs, startup_diags = check_round(
                    mounts, config.dfs_type,
                    retries=retries,
                    retry_sec=retry_sec,
                    settle_sec=settle_sec,
                    skip_root=config.skip_root)
        except Exception as exc:
            driver_log.error("startup consistency check failed: %s" % exc)
            driver_log.error(traceback.format_exc())
            startup_ok = False
            startup_error = exc
            startup_diffs = [str(exc)]
            startup_diags = []
        startup_sec = time.time() - startup_start
        for item in startup_diags:
            driver_log.warning("startup diag: %s" % item)
        if not startup_ok:
            write_json(os.path.join(config.run_dir, "startup_diffs.json"),
                       startup_diffs)
            with open(os.path.join(config.run_dir, "startup_diff.txt"),
                      "w", encoding="utf-8") as handle:
                for item in startup_diffs:
                    handle.write(str(item) + "\n")
            if _startup_continue_dirty(baseline_dirty, startup_error):
                startup_dirty_continued = True
                # Keep startup_ok false: the check did find differences.
                # startup_allowed is the "fuzzing may continue" flag.
                driver_log.warning(
                    "startup tree is inconsistent; continuing with the "
                    "restored dirty baseline (see startup_diff.txt)")
            else:
                failure_summary = {
                    "startup_ok": False,
                    "startup_allowed": False,
                    "iterations": 0,
                    "rounds_executed": 0,
                    "bugs": 0,
                    "baseline_dirty": False,
                    "max_period": 0.0,
                    "update_count": 0,
                    "last_update_iteration": -1,
                    "updated_cells": 0,
                    "total_cells": 0,
                    "elapsed_sec": startup_sec,
                    "seed": config.seed,
                    "dfs_type": config.dfs_type,
                    "mounts": mounts,
                    "initial_files": len(seed_tree.files),
                    "initial_dirs": len(seed_tree.dirs),
                    "final_files": len(seed_tree.files),
                    "final_dirs": len(seed_tree.dirs),
                    "serial": config.serial,
                }
                write_json(os.path.join(config.run_dir, "summary.json"),
                           failure_summary)
                driver_log.error(
                    "startup tree is inconsistent; refusing to fuzz "
                    "(see startup_diff.txt)")
                feedback_session.close()
                raise SystemExit(2)
        if not startup_dirty_continued:
            driver_log.info("startup consistency check passed (%.1fs)" %
                            startup_sec)
    else:
        driver_log.info("startup consistency check skipped")

    commands_per_program = 1
    program_pool = []
    consecutive_oracle_errors = 0
    iteration, completed_rounds, bug_count = _resume_progress(
        feedback_session)
    if getattr(config, "resume_feedback", False) and \
            guidance_iteration > iteration:
        driver_log.warning(
            "guidance iteration %d is newer than feedback iteration %d; "
            "clamping guidance iteration" %
            (guidance_iteration, iteration))
        guidance_iteration = iteration
    recorded_signatures = set()
    cap_warned = set()
    start_time = time.time()
    deadline = start_time + config.duration_sec if config.duration_sec > 0 else None
    active_processes = []
    stop_reason = "initial"

    def save_guidance_state() -> None:
        nonlocal guidance_save_error
        try:
            save_guidance(
                guidance_file,
                config=config,
                iteration=guidance_iteration,
                command_map=command_map,
                max_period=max_period,
                last_confirm_period=last_confirm_period,
                update_count=update_count,
                last_update_iteration=last_update_iteration,
                baseline_dirty=baseline_dirty,
                baseline_dirty_since_iteration=baseline_dirty_since_iteration,
                random_state=random.getstate(),
            )
            guidance_save_error = ""
        except Exception as exc:
            guidance_save_error = str(exc)
            driver_log.error("guidance save failed: %s" % exc)

    # Create/refresh the checkpoint after the startup check.  If the startup
    # check fails we intentionally leave any existing guidance file untouched.
    save_guidance_state()

    csv_path = os.path.join(config.run_dir, "consistency.csv")
    diag_path = os.path.join(config.run_dir, "diagnostics.csv")
    if config.resume_feedback:
        recorded_signatures = _load_consistency_signatures(csv_path)
    csv_file = _open_run_csv(
        csv_path,
        "iteration,start,end,period,oracle_sec,result,bug_id,signature,"
        "aborted,confirm_period,max_period,updated,update_count,"
        "dirty_start\n",
        config.resume_feedback)
    diag_file = _open_run_csv(
        diag_path, "iteration,message\n", config.resume_feedback)

    if not guidance_save_error:
        try:
            _write_started_marker(config.run_dir)
        except Exception as exc:
            driver_log.warning("could not write started marker: %s" % exc)

    try:
        while True:
            if deadline is not None and time.time() >= deadline:
                driver_log.info("duration reached")
                stop_reason = "duration"
                break
            if config.max_iterations and iteration >= config.max_iterations:
                driver_log.info("max iterations reached")
                stop_reason = "max_iterations"
                break

            iteration += 1

            cur_program = generate_cur_program(commands_per_program, program_pool)
            each_command = cur_program[0]

            # Soft size caps.  Only the root command is gated; parallel
            # creates are rare and the cap is a safety valve, not a semantic
            # change to the command distribution.
            if (each_command == "create" and config.max_files > 0 and
                    len(runtime_tree.files) >= config.max_files):
                if "files" not in cap_warned:
                    driver_log.warning(
                        "max_files reached; root create will be skipped "
                        "until the tree shrinks")
                    cap_warned.add("files")
                time.sleep(0.05)
                continue
            if (each_command == "mkdir" and config.max_dirs > 0 and
                    len(runtime_tree.dirs) >= config.max_dirs):
                if "dirs" not in cap_warned:
                    driver_log.warning(
                        "max_dirs reached; root mkdir will be skipped "
                        "until the tree shrinks")
                    cap_warned.add("dirs")
                time.sleep(0.05)
                continue

            ano = random.choice(list(Ano))
            root_operation = generate_root_command(each_command, ano)
            try:
                cur_params = select_para(fuzzers[0].invok.file_tree,
                                         each_command, config.dfs_type)
            except (IndexError, ValueError):
                cur_params = []
            if not cur_params:
                driver_log.warning("no root params for %s; skip" % each_command)
                continue

            forbid_father = top_level_param_indices(
                cur_params, fuzzers[0].invok.file_tree.get_path())
            parallel_ops = command_map.select_parallel_ops(
                root_operation, num_clients - 1,
                forbid_father=forbid_father)
            if num_clients > 1 and not parallel_ops:
                driver_log.warning(
                    "no parallel ops after FATHER filter; skip round")
                continue

            client_ops = []
            skip_round = False
            for n in range(num_clients):
                if n == 0:
                    client_ops.append((n, each_command, cur_params, ano))
                    continue
                parallel_op = parallel_ops[n - 1]
                try:
                    mapped = [remap_path(p, mounts[0], mounts[n])
                              for p in cur_params]
                except ValueError as exc:
                    driver_log.warning(
                        "cannot remap params for client %d %s: %s; skip round"
                        % (n + 1, parallel_op.opcode, exc))
                    skip_round = True
                    break
                try:
                    new_params = select_para_under_guidance(
                        fuzzers[n].invok.file_tree, parallel_op, mapped,
                        config.dfs_type)
                except (IndexError, ValueError):
                    new_params = []
                if not new_params:
                    driver_log.warning(
                        "no params for client %d %s; skip round"
                        % (n + 1, parallel_op.opcode))
                    skip_round = True
                    break
                client_ops.append((n, parallel_op.opcode, new_params,
                                   parallel_op.ano))
            if skip_round:
                continue

            # Reseed the per-client file-size/chmod RNG for this round.  The
            # global random state already advances for op/path selection.
            round_seed = (config.seed + iteration * 1000003) & 0x7FFFFFFF
            for n in range(num_clients):
                fuzzers[n].invok.randstate.seed(round_seed + n * 7919)

            round_was_dirty = baseline_dirty

            feedback_session.begin_round(iteration)
            processes = []
            for n, op, params, op_ano in client_ops:
                processes.append(Execute_Program(
                    fuzzers[n], op, params, op_ano, config.ano_delay_sec))

            # Match the original T_issued: start the clock after the process
            # objects are built and immediately before they are started.
            exec_start = time.time()
            active_processes = processes
            aborted = _run_processes(processes, config)
            active_processes = []
            exec_end = time.time()
            exec_period = exec_end - exec_start

            # Close the execution-side collection window before the
            # consistency oracle: oracle/metadata traffic must not enter the
            # trace or server coverage.  The optional drain covers async
            # write-behind/I/O tail from the workload only.
            feedback_session.end_exec(collect=not aborted)
            completed_rounds += 1
            feedback_session.set_progress(completed_rounds, bug_count)

            if aborted:
                driver_log.warning("round %d aborted (timeout/exception)" % iteration)
                feedback_session.discard_round("aborted")
                try:
                    runtime_tree.rebuild_from_mounts(mounts)
                except Exception as exc:
                    driver_log.error("runtime tree rebuild failed: %s" % exc)
                    driver_log.error(traceback.format_exc())
                _write_aborted_row(
                    csv_file, iteration, exec_start, exec_end, exec_period,
                    "ABORTED", max_period, update_count,
                    int(round_was_dirty))
                csv_file.flush()
                consecutive_oracle_errors = 0
                continue

            oracle_start = time.time()
            try:
                if config.dfs_type == "ceph":
                    passed = check_ceph_oracle()
                    snaps = None
                    diffs = [] if passed else ["ceph oracle failed"]
                    diags = []
                else:
                    if baseline_dirty:
                        retries = config.baseline_oracle_retries
                        settle_sec = config.baseline_settle_sec
                        retry_sec = config.baseline_settle_sec
                    else:
                        retries = config.oracle_retries
                        settle_sec = config.oracle_settle_sec
                        retry_sec = config.oracle_retry_sec
                    passed, snaps, diffs, diags = check_round(
                        mounts, config.dfs_type,
                        retries=retries,
                        retry_sec=retry_sec,
                        settle_sec=settle_sec,
                        skip_root=config.skip_root)
            except Exception as exc:
                error_time = time.time()
                consecutive_oracle_errors += 1
                feedback_session.discard_round("oracle_error")
                driver_log.error(
                    "round %d oracle failed: %s" % (iteration, exc))
                driver_log.error(traceback.format_exc())
                diag_file.write("%d,oracle_error: %s\n" % (
                    iteration, str(exc).replace(",", ";")))
                diag_file.flush()
                try:
                    runtime_tree.rebuild_from_mounts(mounts)
                except Exception as rebuild_exc:
                    driver_log.error(
                        "runtime tree rebuild failed: %s" % rebuild_exc)
                    driver_log.error(traceback.format_exc())
                _write_aborted_row(
                    csv_file, iteration, exec_start, exec_end, exec_period,
                    "ORACLE_ERROR", max_period, update_count,
                    int(round_was_dirty),
                    oracle_sec=error_time - oracle_start,
                    confirm_period=error_time - exec_start)
                csv_file.flush()
                if consecutive_oracle_errors >= 3:
                    driver_log.error(
                        "stopping after %d consecutive oracle errors"
                        % consecutive_oracle_errors)
                    stop_reason = "oracle_errors"
                    break
                continue
            consecutive_oracle_errors = 0

            if diags:
                for item in diags:
                    diag_file.write("%d,%s\n" % (
                        iteration, str(item).replace(",", ";")))
                diag_file.flush()

            bug_id = ""
            signature = ""
            result = "PASS"
            stop_after_bug = False

            # A diff found while the baseline is already dirty: confirm a
            # genuinely new path/field after 10s before recording/restoring.
            # Known baseline diffs are not retried and do not trigger rsync.
            if not passed and baseline_dirty:
                signature = diff_signature(diffs)
                if signature not in recorded_signatures:
                    driver_log.info(
                        "new diff while baseline dirty; confirming after %.1fs"
                        % config.baseline_confirm_sec)
                    try:
                        (confirm_ok, confirm_snaps, confirm_diffs,
                         confirm_diags) = check_round(
                            mounts, config.dfs_type,
                            retries=1,
                            retry_sec=0.0,
                            settle_sec=config.baseline_confirm_sec,
                            skip_root=config.skip_root)
                    except Exception as exc:
                        driver_log.error(
                            "new-diff confirmation failed: %s" % exc)
                        confirm_ok, confirm_snaps, confirm_diffs, confirm_diags = (
                            False, snaps, diffs, [])
                    if confirm_diags:
                        for item in confirm_diags:
                            diag_file.write("%d,confirm: %s\n" % (
                                iteration, str(item).replace(",", ";")))
                        diag_file.flush()
                    if confirm_ok:
                        passed = True
                        snaps = confirm_snaps
                        diffs = []
                        baseline_dirty = False
                        baseline_dirty_since_iteration = -1
                        signature = ""
                    else:
                        snaps = confirm_snaps or snaps
                        diffs = confirm_diffs or diffs
                        signature = diff_signature(diffs)

            # Include the optional confirmation wait in the oracle time and
            # in Horcrux's feedback clock, but exclude restore/recheck below.
            confirm_end = time.time()
            oracle_sec = confirm_end - oracle_start
            confirm_period = confirm_end - exec_start
            last_confirm_period = confirm_period
            feedback_session.finish_round(
                passed, snaps or [],
                exec_start=exec_start, exec_end=exec_end)

            if passed:
                if snaps:
                    runtime_tree.rebuild_from_union(snaps, config.dfs_type)
                else:
                    runtime_tree.rebuild_from_mounts(mounts)
                baseline_dirty = False
                baseline_dirty_since_iteration = -1
                result = "PASS"
            else:
                result = "FAIL"
                signature = diff_signature(diffs)
                is_new = signature not in recorded_signatures
                if is_new:
                    bug_id = "bug_%06d_%s" % (iteration, signature[:8])
                    record_bug(config.run_dir, bug_id, iteration, cur_program,
                               root_operation, client_ops, diffs, snaps, config)
                    recorded_signatures.add(signature)
                    bug_count += 1
                    feedback_session.set_progress(
                        completed_rounds, bug_count)
                    driver_log.warning("BUG %s: %s" % (bug_id, diffs[:3]))
                else:
                    driver_log.info("known diff %s; not recorded" % signature[:8])

                # Campaign mode: the parent recovers the server and the
                # initial tree.  Persist the bug/signature/guidance first,
                # then stop without a second in-fuzzer rsync.
                skip_restore = bool(config.stop_on_bug and is_new)
                if skip_restore:
                    baseline_dirty = True
                    if baseline_dirty_since_iteration < 0:
                        baseline_dirty_since_iteration = iteration
                    result = "FAIL_DIRTY"
                    stop_after_bug = True

                # Only a new bug, or a failure while the baseline is clean,
                # triggers restore.  A known baseline diff waits for the
                # periodic recheck; otherwise every dirty round would rsync.
                if not skip_restore and config.restore_cmd and \
                        (is_new or not baseline_dirty):
                    restored = False
                    last_snaps2 = snaps
                    for attempt in range(2):
                        restore_settle = (config.restore_settle_sec
                                          if attempt == 0
                                          else config.restore_retry_settle_sec)
                        try:
                            run_restore(config, config.run_dir)
                            ok2, snaps2, diags2 = _verify_oracle(
                                config, mounts, restore_settle)
                        except Exception as exc:
                            driver_log.error(
                                "restore/verify attempt %d failed: %s"
                                % (attempt + 1, exc))
                            continue
                        if diags2:
                            for item in diags2:
                                diag_file.write("%d,restore: %s\n" % (
                                    iteration, str(item).replace(",", ";")))
                            diag_file.flush()
                        if ok2:
                            _adopt_restored_tree(
                                config, mounts, seed_tree, runtime_tree,
                                driver_log, snaps2)
                            baseline_dirty = False
                            baseline_dirty_since_iteration = -1
                            result = "FAIL_RESTORED"
                            restored = True
                            break
                        if snaps2:
                            last_snaps2 = snaps2
                        driver_log.warning(
                            "restore attempt %d did not clean the tree"
                            % (attempt + 1))
                    if not restored:
                        baseline_dirty = True
                        if baseline_dirty_since_iteration < 0:
                            baseline_dirty_since_iteration = iteration
                        if last_snaps2:
                            runtime_tree.rebuild_from_union(
                                last_snaps2, config.dfs_type)
                        else:
                            runtime_tree.rebuild_from_mounts(mounts)
                        result = "FAIL_DIRTY"
                elif not skip_restore:
                    baseline_dirty = True
                    if baseline_dirty_since_iteration < 0:
                        baseline_dirty_since_iteration = iteration
                    if snaps:
                        runtime_tree.rebuild_from_union(snaps, config.dfs_type)
                    else:
                        runtime_tree.rebuild_from_mounts(mounts)
                    result = "FAIL_DIRTY"

                # While the baseline is dirty, retry a full restore only
                # occasionally; otherwise every round pays the retry cost.
                if (not skip_restore and baseline_dirty and config.restore_cmd and
                        config.baseline_recheck_every > 0 and
                        iteration % config.baseline_recheck_every == 0):
                    try:
                        run_restore(config, config.run_dir)
                        ok3, snaps3, _diags3 = _verify_oracle(
                            config, mounts, config.restore_settle_sec)
                        if ok3:
                            _adopt_restored_tree(
                                config, mounts, seed_tree, runtime_tree,
                                driver_log, snaps3)
                            baseline_dirty = False
                            baseline_dirty_since_iteration = -1
                            driver_log.info("baseline healed")
                    except Exception as exc:
                        driver_log.error("baseline recheck failed: %s" % exc)

            updated = False
            if should_update_guidance(round_was_dirty, confirm_period,
                                      max_period):
                max_period = confirm_period
                command_map.update(root_operation, parallel_ops)
                updated = True
                update_count += 1
                last_update_iteration = iteration

            csv_file.write(
                "%d,%.6f,%.6f,%.6f,%.6f,%s,%s,%s,0,%.6f,%.6f,%d,%d,%d\n" % (
                    iteration, exec_start, exec_end, exec_period, oracle_sec,
                    result, bug_id, signature, confirm_period, max_period,
                    1 if updated else 0, update_count,
                    int(round_was_dirty)))
            csv_file.flush()
            guidance_iteration = iteration
            save_guidance_state()
            feedback_session.set_progress(completed_rounds, bug_count)
            driver_log.info(
                "iter %d %s exec=%.3fs oracle=%.3fs confirm=%.3fs "
                "max=%.3fs updated=%d %s"
                % (iteration, each_command, exec_period, oracle_sec,
                   confirm_period, max_period, 1 if updated else 0, result))

            if stop_after_bug:
                stop_reason = "stop_on_bug"
                marker = config.stop_marker or os.path.join(
                    config.run_dir, "recovery_pending.json")
                try:
                    _write_stop_marker(marker, {
                        "reason": "bug",
                        "bug_id": bug_id,
                        "iteration": iteration,
                        "run_dir": config.run_dir,
                        "recorded_at": time.time(),
                    })
                except Exception as exc:
                    driver_log.error(
                        "could not write recovery marker %s: %s"
                        % (marker, exc))
                driver_log.warning(
                    "stop-on-bug: recorded %s; exiting for campaign recovery"
                    % bug_id)
                break

    except KeyboardInterrupt:
        stop_reason = "interrupted"
        driver_log.warning("interrupted")
    finally:
        for process in active_processes:
            if process.pid is None:
                continue
            if process.is_alive():
                process.terminate()
        for process in active_processes:
            if process.pid is None:
                continue
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join(5)

        save_guidance_state()
        feedback_session.close()
        elapsed = time.time() - start_time
        updated_cells = sum(
            1 for row in command_map.map.values()
            for weight in row.values() if weight > 1)
        total_cells = sum(len(row) for row in command_map.map.values())
        summary = {
            "startup_ok": startup_ok,
            "startup_allowed": startup_allowed,
            "startup_dirty_continued": startup_dirty_continued,
            "stop_reason": stop_reason,
            "iterations": iteration,
            "rounds_executed": completed_rounds,
            "bugs": bug_count,
            "baseline_dirty": baseline_dirty,
            "max_period": max_period,
            "update_count": update_count,
            "last_update_iteration": last_update_iteration,
            "updated_cells": updated_cells,
            "total_cells": total_cells,
            "elapsed_sec": elapsed,
            "start": start_time,
            "end": time.time(),
            "seed": config.seed,
            "dfs_type": config.dfs_type,
            "mounts": mounts,
            "initial_files": len(seed_tree.files),
            "initial_dirs": len(seed_tree.dirs),
            "final_files": len(runtime_tree.files),
            "final_dirs": len(runtime_tree.dirs),
            "serial": config.serial,
            "resumed": bool(getattr(config, "resume_feedback", False)),
            "resume_from_round": (
                feedback_session.next_round
                if getattr(config, "resume_feedback", False) else 0),
            "prior_rounds_executed": (
                feedback_session.resume_executed
                if getattr(config, "resume_feedback", False) else 0),
            "guidance_resumed": guidance_resumed,
            "guidance_fallback": guidance_fallback,
            "guidance_last_iteration": guidance_iteration,
            "guidance_nondefault_weights": sparse_weight_count(
                sparse_weights(command_map)),
            "guidance_random_state_restored": guidance_random_restored,
            "guidance_save_error": guidance_save_error,
            "last_confirm_period": last_confirm_period,
            "baseline_dirty_since_iteration": baseline_dirty_since_iteration,
        }
        summary.update(feedback_session.summary())
        write_json(os.path.join(config.run_dir, "summary.json"), summary)
        driver_log.info("finished: %s" % summary)
        csv_file.close()
        diag_file.close()


if __name__ == "__main__":
    parsed_config = parse_args()
    run_fuzzing(parsed_config)
    
