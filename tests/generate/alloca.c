/*
 * Program with large stack frames for tests/generate/generate.py.
 *
 * `perf record --call-graph dwarf` copies a fixed number of bytes from the
 * stack, so functions that use much of the stack hide their callers.
 *
 *   main -> even_a -> even -> spin   3/4 of the calls
 *        -> even_b -> even -> spin   1/4 of the calls
 *        -> small  -> skew -> spin
 *        -> large  -> skew -> spin
 *
 * even() needs a large buffer in half of the calls, no matter the caller, so
 * the other half tells how its time splits between the callers.  skew() needs
 * it only when called from large(), which therefore never shows.
 *
 * Each call does the same amount of work, so the shares are known: 3/6 for
 * even_a, and 1/6 for each of even_b, small and large.  The functions add
 * different constants so that GCC doesn't merge them.
 *
 * The first argument scales the amount of work.
 */

#include <alloca.h>
#include <stdio.h>
#include <stdlib.h>

#define SMALL 64
#define LARGE 32768

static unsigned spin(volatile char *buf, unsigned h)
{
	buf[0] = (char)h;
	for (unsigned i = 0; i < 20000; ++i)
		h = h * 31 + i;
	return h + (unsigned)buf[0];
}

static unsigned even(unsigned size, unsigned h)
{
	return spin(alloca(size), h) + 1;
}

static unsigned skew(unsigned size, unsigned h)
{
	return spin(alloca(size), h) + 2;
}

static unsigned even_a(unsigned size, unsigned h)
{
	return even(size, h) + 3;
}

static unsigned even_b(unsigned size, unsigned h)
{
	return even(size, h) + 4;
}

static unsigned small(unsigned h)
{
	return skew(SMALL, h) + 5;
}

static unsigned large(unsigned h)
{
	return skew(LARGE, h) + 6;
}

int main(int argc, char **argv)
{
	unsigned scale = argc > 1 ? (unsigned)atoi(argv[1]) : 100;
	unsigned h = 0;
	for (unsigned s = 0; s < scale; ++s) {
		unsigned size = s % 2 ? LARGE : SMALL;
		h = even_a(size, h);
		h = even_a(size, h);
		h = even_a(size, h);
		h = even_b(size, h);
		h = small(h);
		h = large(h);
	}
	printf("%08x\n", h);
	return 0;
}
