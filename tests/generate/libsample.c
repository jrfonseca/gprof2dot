/*
 * Shared library part of the sample program (see sample.c).
 *
 * GCC (13 at least) doesn't set up a frame pointer in leaf functions that
 * don't touch the stack, even with -fno-omit-frame-pointer, so perf's frame
 * pointer unwinding skips mix()'s caller and attributes it to run().  That's
 * what users see too, so it's left as is.
 */

#include "libsample.h"

unsigned mix(unsigned a, unsigned b)
{
	unsigned h = a ^ 0x9e3779b9u;
	for (unsigned i = 0; i < 8; ++i)
		h = (h ^ b) * 0x01000193u + (h >> 13);
	return h;
}
