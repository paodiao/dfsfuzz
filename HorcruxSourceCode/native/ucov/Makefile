CC ?= cc

all: libucov.so

libucov.so: userspace-kcov.c userspace-kcov.h
	$(CC) -O2 -fPIC -shared -Wno-implicit-function-declaration \
		-o $@ userspace-kcov.c -lpthread

clean:
	rm -f libucov.so
