/*
 * Sample program with several kinds of cost, to check that they don't get mixed
 * up.
 *
 * Each kind comes from a different function:
 * - chase misses the caches;
 * - guess mispredicts branches;
 * - spin only takes CPU time;
 * - query makes ioctls;
 * - nap waits.
 *
 * All of them are called three times by heavy for each time by light, so heavy
 * has 75% of every cost.
 */

#define _GNU_SOURCE
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

/* Much larger than the caches. */
#define LINE_SIZE 64
#define NUM_LINES (1u << 20)

static unsigned char lines[NUM_LINES][LINE_SIZE];

static volatile unsigned sink;

static int fds[2];

/* gcc leaves out the frame pointer of functions that call no others, even with
 * -fno-omit-frame-pointer, and the profilers then miss their callers. */
#define KEEP_FRAME() __asm__ volatile("" : : "r"(__builtin_frame_address(0)))

/* Every access depends on the one before. */
static void chase(void)
{
	KEEP_FRAME();
	static unsigned pos;
	unsigned p = pos;
	for (unsigned i = 0; i < 2000; ++i)
		p = (p * 1664525 + 1013904223 + lines[(p >> 8) % NUM_LINES][0]);
	pos = p;
	sink++;
}

static void guess(void)
{
	KEEP_FRAME();
	static unsigned state = 1;
	unsigned x = state;
	for (unsigned i = 0; i < 10000; ++i) {
		x ^= x << 13;
		x ^= x >> 17;
		x ^= x << 5;
		if (x & 0x100)
			sink += 3;
		else
			sink ^= 5;
	}
	state = x;
}

static void spin(void)
{
	KEEP_FRAME();
	unsigned h = sink;
	for (unsigned i = 0; i < 100000; ++i)
		h = h * 31 + i;
	sink += h;
}

static void query(void)
{
	KEEP_FRAME();
	int available;
	for (unsigned i = 0; i < 20; ++i) {
		if (ioctl(fds[0], FIONREAD, &available))
			abort();
		sink += available;
	}
}

static void nap(void)
{
	KEEP_FRAME();
	struct timespec duration = { 0, 200000 };
	nanosleep(&duration, NULL);
	sink++;
}

static void heavy(void)
{
	for (unsigned i = 0; i < 3; ++i) {
		chase();
		guess();
		spin();
		query();
		nap();
	}
	sink++;
}

static void light(void)
{
	chase();
	guess();
	spin();
	query();
	nap();
	sink++;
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

	if (pipe(fds))
		return 1;
	/* Memory that was never written may share a single page. */
	memset(lines, 1, sizeof lines);

	for (unsigned s = 0; s < scale; ++s) {
		heavy();
		light();
	}

	printf("%08x\n", sink);
	return 0;
}
