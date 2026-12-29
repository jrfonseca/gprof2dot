"""Program with deep call stacks, for tests/generate/generate.py.

Python counterpart of alloca.c, with the same calls and shares.  The size of
the stack frames doesn't matter here, so it recurses instead, beyond the 127
frames that Linux perf and bpftrace record by default.
"""

import sys

SMALL = 0
LARGE = 200


def spin(h):
    for i in range(20000):
        h = (h * 31 + i) & 0xFFFFFFFF
    return h


def even(depth, h):
    return even(depth - 1, h) if depth else spin(h)


def skew(depth, h):
    return skew(depth - 1, h) if depth else spin(h)


def even_a(depth, h):
    return even(depth, h)


def even_b(depth, h):
    return even(depth, h)


def small(h):
    return skew(SMALL, h)


def large(h):
    return skew(LARGE, h)


def main():
    scale = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    h = 0
    for s in range(scale):
        depth = LARGE if s % 2 else SMALL
        h = even_a(depth, h)
        h = even_a(depth, h)
        h = even_a(depth, h)
        h = even_b(depth, h)
        h = small(h)
        h = large(h)
    print('%08x' % h)


if __name__ == '__main__':
    main()
