"""Python counterpart of sample.c, for tests/generate/generate.py."""

import sys

N = 512


def mix(a, b):
    h = a ^ 0x9E3779B9
    for _ in range(8):
        h = ((h ^ b) * 0x01000193 + (h >> 13)) & 0xFFFFFFFF
    return h


def fill(buf, seed):
    for i in range(N):
        buf[i] = mix(buf[i] + seed, i)


def digest(buf):
    h = 0
    for x in buf:
        h = mix(h, x)
    return h


def ping(n, h):
    for i in range(256):
        h = (h * 31 + i) & 0xFFFFFFFF
    return pong(n - 1, h) if n else h


def pong(n, h):
    for i in range(256):
        h = (h ^ (h >> 7)) + i
    return ping(n - 1, h) if n else h


def run(scale):
    buf = [0] * N
    h = 0
    for s in range(scale):
        fill(buf, s)
        h ^= digest(buf)
        h ^= ping(12, s)
    return h


def main():
    scale = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    print('%08x' % run(scale))


if __name__ == '__main__':
    main()
