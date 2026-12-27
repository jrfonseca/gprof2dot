# Contributing to gprof2dot

gprof2dot is in maintenance mode (see the README's "Status"): bug fixes and
support for newer profiler versions are welcome, but new features are unlikely
to be implemented unless you send a pull request, and reviews may be slow.

## Reporting bugs

Please include:

- the gprof2dot version (from `pip show gprof2dot`, or the git commit if you
  run it from a checkout),
- the Python version and operating system,
- the profiler and its version (e.g. `perf --version`, `valgrind --version`),
- the exact command line you ran and the full error output,
- **the input profile file** (attach it, compressed if large). Most bugs are
  impossible to reproduce without it.

## Pull requests

- Keep gprof2dot a single, standard-library-only module (`gprof2dot.py`) that
  supports Python 3.10 and newer. No third-party imports.
- One change per pull request, with a test where possible.
- Don't send hardening against malicious or hand-crafted profiles: gprof2dot
  trusts its input (see [SECURITY.md](SECURITY.md)). A robustness fix should
  come with output from a real profiler that triggers the problem.
- For a parser fix or a new profiler version, add a small input profile to
  `tests/<format>/`, with the format name as its extension (e.g.
  `tests/perf/myprogram.perf`). It is picked up automatically: the first
  run of `./test.sh` records its reference output as
  `tests/perf/myprogram.orig.dot`, which you commit too.
- If your change alters the output for existing tests on purpose, regenerate
  the references with `./test.sh --force-refs` and commit them, so the diff
  shows what changed.
- Run the test suite and the lint/format checks before submitting:

  ```sh
  ./test.sh
  uvx pre-commit run --all-files
  ```

  It needs [uv](https://docs.astral.sh/uv/), which installs the test
  dependencies on demand, and optionally Graphviz `dot`. See
  [AGENTS.md](AGENTS.md) for more on how the tests work.
