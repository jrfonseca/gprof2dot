/*
 * Dispatcher program for tests/generate/generate.py.
 *
 * Several callers go through the same function, which dispatches on its
 * argument, as in interpreters and event loops:
 *
 *   main -> caller_a -> dispatch(A) -> callee_a -> visit -> dispatch(...)
 *        -> caller_b -> dispatch(B) -> callee_b
 *        -> caller_c -> dispatch(C) -> callee_c
 *        -> caller_d -> dispatch(D) -> callee_d
 *
 * callee_a dominates, and goes through the dispatcher again for its children,
 * so dispatch, callee_a and visit form a cycle.
 *
 * The first argument scales the amount of work.
 */

#include <stdio.h>
#include <stdlib.h>

enum kind { A, B, C, D };

/*
 * GCC doesn't set up a frame pointer in leaf functions that don't touch the
 * stack (see libsample.c), so profilers would skip their caller, dispatch.
 * Asking for the frame address forces it.
 */
#define NEED_FRAME() __asm__ volatile("" : : "r"(__builtin_frame_address(0)))

static unsigned dispatch(enum kind kind, unsigned depth, unsigned h);

static unsigned visit(unsigned depth, unsigned h)
{
	if (depth) {
		h = dispatch(A, depth - 1, h);
		h = dispatch(B, 0, h);
		h = dispatch(D, 0, h);
	}
	return h;
}

static unsigned callee_a(unsigned depth, unsigned h)
{
	for (unsigned i = 0; i < 6000; ++i)
		h = h * 31 + i;
	return visit(depth, h);
}

static unsigned callee_b(unsigned h)
{
	NEED_FRAME();
	for (unsigned i = 0; i < 4000; ++i)
		h = (h ^ (h >> 7)) + i;
	return h;
}

static unsigned callee_c(unsigned h)
{
	NEED_FRAME();
	for (unsigned i = 0; i < 4000; ++i)
		h = (h ^ (h << 5)) + i;
	return h;
}

static unsigned callee_d(unsigned h)
{
	NEED_FRAME();
	for (unsigned i = 0; i < 2000; ++i)
		h = (h ^ (h >> 3)) * 33;
	return h;
}

static unsigned dispatch(enum kind kind, unsigned depth, unsigned h)
{
	switch (kind) {
	case A:
		return callee_a(depth, h);
	case B:
		return callee_b(h);
	case C:
		return callee_c(h);
	case D:
		return callee_d(h);
	}
	return h;
}

static unsigned caller_a(unsigned h)
{
	return dispatch(A, 3, h);
}

static unsigned caller_b(unsigned h)
{
	return dispatch(B, 0, h);
}

static unsigned caller_c(unsigned h)
{
	return dispatch(C, 0, h);
}

static unsigned caller_d(unsigned h)
{
	return dispatch(D, 0, h);
}

int main(int argc, char **argv)
{
	unsigned scale = argc > 1 ? (unsigned)atoi(argv[1]) : 100;
	unsigned h = 0;
	for (unsigned s = 0; s < scale; ++s) {
		h = caller_a(h);
		h = caller_b(h);
		h = caller_c(h);
		h = caller_d(h);
	}
	printf("%08x\n", h);
	return 0;
}
