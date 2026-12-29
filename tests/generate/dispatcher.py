"""Python counterpart of dispatcher.c, for tests/generate/generate.py."""

import sys


def visit(depth, h):
    if depth:
        h = dispatch('A', depth - 1, h)
        h = dispatch('B', 0, h)
        h = dispatch('D', 0, h)
    return h


def callee_a(depth, h):
    for i in range(6000):
        h = (h * 31 + i) & 0xFFFFFFFF
    return visit(depth, h)


def callee_b(depth, h):
    for i in range(4000):
        h = (h * 33 + i) & 0xFFFFFFFF
    return h


def callee_c(depth, h):
    for i in range(4000):
        h = (h * 35 + i) & 0xFFFFFFFF
    return h


def callee_d(depth, h):
    for i in range(2000):
        h = (h * 37 + i) & 0xFFFFFFFF
    return h


CALLEES = {'A': callee_a, 'B': callee_b, 'C': callee_c, 'D': callee_d}


def dispatch(kind, depth, h):
    return CALLEES[kind](depth, h)


def caller_a(h):
    return dispatch('A', 3, h)


def caller_b(h):
    return dispatch('B', 0, h)


def caller_c(h):
    return dispatch('C', 0, h)


def caller_d(h):
    return dispatch('D', 0, h)


def main():
    scale = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    h = 0
    for _ in range(scale):
        h = caller_a(h)
        h = caller_b(h)
        h = caller_c(h)
        h = caller_d(h)
    print('%08x' % h)


if __name__ == '__main__':
    main()
