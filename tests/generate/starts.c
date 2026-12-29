/*
 * Program with functions that are both starting points and called by others, for
 * tests/generate/generate.py.
 *
 *   thread start -> worker -> step ... -> spin
 *   main         -> worker -> step ... -> spin
 *   fiber start  -> fiber  -> step ... -> spin
 *   main         -> fiber  -> step ... -> spin
 *
 * Each of these takes the same time.  They take turns, so that this also holds
 * for profiles of just a part of the run, but each turn is much longer than the
 * time between samples, so that these don't keep missing some of them.
 *
 * main is in the call stacks of half of the samples when unwinding with DWARF.
 * With frame pointers it is in 3/4, because makecontext() leaves the frame
 * pointer as it was, so the call stacks of the fiber go on to main.
 *
 * The first argument scales the amount of work.
 */

#define _GNU_SOURCE
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <ucontext.h>

static volatile unsigned sink;

static ucontext_t main_context, fiber_context;
static char fiber_stack[65536];

static void spin(void)
{
	volatile unsigned h = 1;
	for (unsigned i = 0; i < 10000; ++i)
		h = h * 31 + i;
	sink += h;
}

static void step(unsigned depth)
{
	if (depth)
		step(depth - 1);
	else
		spin();
	sink++;
}

static void *worker(void *arg)
{
	for (unsigned i = 0; i < 500; ++i)
		step(2);
	sink++;
	return arg;
}

static void fiber(void)
{
	for (unsigned i = 0; i < 500; ++i)
		step(1);
	sink++;
}

static int turn(void)
{
	pthread_t thread;
	if (pthread_create(&thread, NULL, worker, NULL))
		return 1;
	pthread_join(thread, NULL);
	worker(NULL);

	getcontext(&fiber_context);
	fiber_context.uc_stack.ss_sp = fiber_stack;
	fiber_context.uc_stack.ss_size = sizeof fiber_stack;
	fiber_context.uc_link = &main_context;
	makecontext(&fiber_context, fiber, 0);
	swapcontext(&main_context, &fiber_context);
	fiber();
	return 0;
}

int main(int argc, char **argv)
{
	unsigned scale = argc > 1 ? (unsigned)atoi(argv[1]) : 100;

	/* Stay on this CPU, as others may be slower. */
	cpu_set_t cpus;
	CPU_ZERO(&cpus);
	CPU_SET(sched_getcpu(), &cpus);
	if (sched_setaffinity(0, sizeof cpus, &cpus))
		return 1;

	for (unsigned s = 0; s < scale; ++s)
		if (turn())
			return 1;

	printf("%08x\n", sink);
	return 0;
}
