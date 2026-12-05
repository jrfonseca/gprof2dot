/*
 * Sample program for tests/generate/generate.py.
 *
 * Call graph:
 *
 *   main -> run -> fill   -> mix (libsample.so)
 *               -> digest -> mix (libsample.so)
 *               -> ping <-> pong   (mutual recursion, a cycle)
 *
 * The first argument scales the amount of work, so slow profilers
 * (callgrind) can run a shorter workload.
 */

#include <stdio.h>
#include <stdlib.h>

#include "libsample.h"

#define N 4096

static unsigned buf[N];

static void fill(unsigned seed, unsigned rounds)
{
	for (unsigned r = 0; r < rounds; ++r)
		for (unsigned i = 0; i < N; ++i)
			buf[i] = mix(buf[i] + seed, i);
}

static unsigned digest(unsigned rounds)
{
	unsigned h = 0;
	for (unsigned r = 0; r < rounds; ++r)
		for (unsigned i = 0; i < N; ++i)
			h = mix(h, buf[i]);
	return h;
}

static unsigned pong(unsigned n, unsigned h);

static unsigned ping(unsigned n, unsigned h)
{
	for (unsigned i = 0; i < 4096; ++i)
		h = h * 31 + i;
	return n ? pong(n - 1, h) : h;
}

static unsigned pong(unsigned n, unsigned h)
{
	for (unsigned i = 0; i < 4096; ++i)
		h = (h ^ (h >> 7)) + i;
	return n ? ping(n - 1, h) : h;
}

static unsigned run(unsigned scale)
{
	unsigned h = 0;
	for (unsigned s = 0; s < scale; ++s) {
		fill(s, 2);
		h ^= digest(3);
		h ^= ping(16, s);
	}
	return h;
}

int main(int argc, char **argv)
{
	unsigned scale = argc > 1 ? (unsigned)atoi(argv[1]) : 100;
	printf("%08x\n", run(scale));
	return 0;
}
