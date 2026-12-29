"""Python counterpart of starts.c, for tests/generate/generate.py.

    thread start -> worker -> step ... -> spin
    main         -> worker -> step ... -> spin
    task start   -> fiber  -> step ... -> spin
    task start   -> parent -> fiber -> step ... -> spin

Each of these takes the same time.  The event loop runs in the main thread, so
main is in 3/4 of the call stacks, unless the profiler follows the tasks.
"""

import asyncio
import sys
import threading


def spin():
    h = 1
    for i in range(10000):
        h = (h * 31 + i) & 0xFFFFFFFF
    return h


def step(depth):
    return step(depth - 1) if depth else spin()


def worker():
    for _ in range(50):
        step(2)


async def fiber():
    for _ in range(50):
        step(1)


async def parent():
    await fiber()


async def both():
    await asyncio.gather(
        asyncio.create_task(fiber()), asyncio.create_task(parent(), name='parent task')
    )


def turn():
    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    worker()
    asyncio.run(both())


def main():
    scale = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    for _ in range(scale):
        turn()


if __name__ == '__main__':
    main()
