CLANG ?= clang
CC ?= cc
CXX ?= c++
BPF_CFLAGS ?= -g -O2 -target bpf -D__TARGET_ARCH_x86
HERE := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))

.PHONY: all bpf trace gfs ofs cov ucov usp-gcc clean

all: bpf trace gfs ofs cov ucov

bpf: \
	$(HERE)bpf/hmdfs/hmdfs_trace.bpf.o \
	$(HERE)bpf/glusterfs_nfs/nfs_trace.bpf.o \
	$(HERE)bpf/glusterfs_nfs/glusterfs_trace.bpf.o \
	$(HERE)bpf/orangefs/orangefs_trace.bpf.o

$(HERE)bpf/hmdfs/hmdfs_trace.bpf.o: \
		$(HERE)bpf/hmdfs/hmdfs_trace.bpf.c \
		$(HERE)bpf/hmdfs/hmdfs_trace.h \
		$(HERE)bpf/hmdfs/vmlinux.h
	$(CLANG) $(BPF_CFLAGS) -I$(HERE)bpf/hmdfs -c $< -o $@

$(HERE)bpf/glusterfs_nfs/nfs_trace.bpf.o: \
		$(HERE)bpf/glusterfs_nfs/nfs_trace.bpf.c \
		$(HERE)bpf/glusterfs_nfs/nfs_trace.h \
		$(HERE)bpf/glusterfs_nfs/vmlinux.h
	$(CLANG) $(BPF_CFLAGS) -I$(HERE)bpf/glusterfs_nfs -c $< -o $@

$(HERE)bpf/glusterfs_nfs/glusterfs_trace.bpf.o: \
		$(HERE)bpf/glusterfs_nfs/glusterfs_trace.bpf.c \
		$(HERE)bpf/glusterfs_nfs/glusterfs_trace.h \
		$(HERE)bpf/glusterfs_nfs/vmlinux.h
	$(CLANG) $(BPF_CFLAGS) -I$(HERE)bpf/glusterfs_nfs -c $< -o $@

$(HERE)bpf/orangefs/orangefs_trace.bpf.o: \
		$(HERE)bpf/orangefs/orangefs_trace.bpf.c \
		$(HERE)bpf/orangefs/orangefs_trace.h \
		$(HERE)bpf/glusterfs_nfs/vmlinux.h
	$(CLANG) $(BPF_CFLAGS) -I$(HERE)bpf/orangefs -I$(HERE)bpf/glusterfs_nfs -c $< -o $@

trace: $(HERE)trace/horcrux-trace

$(HERE)trace/horcrux-trace: $(HERE)trace/horcrux-trace.c
	$(CC) -O2 -Wall -o $@ $< -lbpf -lelf -lz

gfs: $(HERE)trace/horcrux-trace-gfs

$(HERE)trace/horcrux-trace-gfs: \
		$(HERE)trace/horcrux-trace-gfs.cc \
		$(HERE)bpf/glusterfs_nfs/glusterfs_trace.h
	$(CXX) -O2 -Wall -std=c++17 -I$(HERE)bpf/glusterfs_nfs \
		-o $@ $< -lbpf -lelf -lz

ofs: $(HERE)trace/horcrux-trace-ofs

$(HERE)trace/horcrux-trace-ofs: \
		$(HERE)trace/horcrux-trace-ofs.cc \
		$(HERE)bpf/orangefs/orangefs_trace.h
	$(CXX) -O2 -Wall -std=c++17 -I$(HERE)bpf/orangefs \
		-o $@ $< -lbpf -lelf -lz

cov: $(HERE)cov/horcrux-cov-server

$(HERE)cov/horcrux-cov-server: $(HERE)cov/horcrux-cov-server.c
	$(CC) -O2 -Wall -pthread -o $@ $<

ucov: $(HERE)ucov/libucov.so

$(HERE)ucov/libucov.so: $(HERE)ucov/userspace-kcov.c \
		$(HERE)ucov/userspace-kcov.h $(HERE)ucov/Makefile
	$(MAKE) -C $(HERE)ucov

usp-gcc: $(HERE)ucov/dfs-usp-gcc

$(HERE)ucov/dfs-usp-gcc: $(HERE)ucov/dfs-usp-gcc.cc
	$(CXX) -O2 -std=c++17 -o $@ $<

clean:
	rm -f $(HERE)bpf/hmdfs/*.o $(HERE)bpf/glusterfs_nfs/*.o $(HERE)bpf/orangefs/*.o
	rm -f $(HERE)trace/horcrux-trace $(HERE)trace/horcrux-trace-gfs $(HERE)trace/horcrux-trace-ofs $(HERE)cov/horcrux-cov-server
	$(MAKE) -C $(HERE)ucov clean
	rm -f $(HERE)ucov/dfs-usp-gcc
