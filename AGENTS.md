# AGENTS.md

Guidance for coding agents (and humans) working in this repository.

## Overview

gprof2dot converts output from many profilers (perf, callgrind, gprof, pstats, VTune/axe, sleepy, dtrace, bpftrace, stackcollapse, JSON) into a Graphviz dot call graph. The entire tool is a single, dependency-free, standard-library-only module: `gprof2dot.py`. It is also distributed as a standalone script, so keep it self-contained (no new third-party imports, no splitting into a package). Supports Python >= 3.10 (CI tests 3.10 and 3.15 on an `ubuntu-24.04` runner). The CLI uses `argparse`. Tests use pytest (+ pytest-xdist, pytest-cov), configured in `pyproject.toml`.

The project is in maintenance mode (see README "Status").

## Commands

Test dependencies (the tool itself has none) are the `dev` dependency group in `pyproject.toml`; uv installs them on demand, both locally and in CI.

```sh
# Run the regression test suite in parallel, as CI does (Graphviz `dot` on PATH renders PNGs; skipped if absent).
# Extra arguments go to pytest; UV_PYTHON=3.10 picks the interpreter.
./test.sh

# Or directly
uv run python -m pytest -n auto

# Test only specific formats / cases (test ids are <format>-<profile stem>)
uv run python -m pytest -k "perf or callgrind"

# With coverage (what CI runs, with --cov-report=xml); opens an HTML report when interactive
./coverage.sh

# Regenerate reference outputs
uv run python -m pytest --force-refs

# Run the tool manually
python3 gprof2dot.py -f perf tests/perf/glxgears.perf | dot -Tpng -o out.png

# Lint and format checks (ruff, codespell, actionlint, whitespace, ...), as CI runs them
uvx pre-commit run --all-files

# Build sdist/wheel
uv build

# Validate JSON profiles against schema.json (the -f json format); tests do this for tests/json/
uv run ./validate-schema.py profile.json...
```

### How the tests work (important caveats)

- `tests/test_gprof2dot.py` calls `gprof2dot.main(argv)` **in-process** (so pytest-cov measures it directly) for every `tests/<format>/*.<format>` file (`test_format`), writes the output to the test's `tmp_path`, renders it with `dot`, and diffs it against `<name>.orig.dot` next to the input. It also runs `--compare` cases from `tests/compare/<format>/<dir>/` (`test_compare`: `<dir>1.<ext>` vs `<dir>2.<ext>`, reference `<dir>1.orig.dot`), a `--list-functions` test checked against the tracked `tests/pstats/function-list.orig.txt`, and duplicate-name `--root`/`--compare` tests (`dupnames-*.orig.txt`).
- `*.orig.dot` / `*.orig.txt` references are **committed**; the rendered `*.orig.png` files are gitignored (they depend on the Graphviz version). A missing reference is recorded from the current output and the test is **skipped** ("reference recorded") locally, but **fails on CI** (when the `CI` environment variable is set). So a new test case needs its recorded reference committed too.
- If a change alters output on purpose, regenerate with `--force-refs`, review the `git diff` of the references, and commit them with the change. Any unintended diff is a regression.
- Because tests run in-process and in parallel, `main()` must not leak state between calls (it resets the `rawStacks`/`costFormat` globals each call), must close its output, and must look up `sys.stderr` at call time rather than binding it as a default argument. Test parametrizations are sorted so all xdist workers collect the same order.
- Command-line option variants are listed in `OPTION_CASES` (references at `<stem>.<name>.orig.dot` next to the input) and `COMPARE_OPTION_CASES` (`<dir>1.<name>.orig.dot`).
- Prefer testing through input files and the command line, which are stable interfaces: add a profile under `tests/<format>/` (a hand-written `tests/json/*.json` profile is the easiest way to build a specific call graph), or an `OPTION_CASES` entry for an option. Avoid tests that build or inspect internal objects (`Profile`, `Function`, `Call`, …) directly, since those can change at any time. The exception is a targeted unit test aimed squarely at a particular class or function.
- To add a test case, drop a profile file into `tests/<format>/` with the format name as its extension. A new format also has to be added to `FORMATS` in `tests/test_gprof2dot.py`, and its extension to `MANIFEST.in` (test data ships in the sdist).

### Generating fresh profiles

`tests/generate/generate.py` builds a small sample program (`sample.c` plus the `libsample.so` shared library: a few call levels, a function with two callers, and a `ping`/`pong` cycle), profiles it with whichever of perf, callgrind and gprof are installed, and profiles its Python counterpart `sample.py` with cProfile and, on Python >= 3.15, the sampling profiler (pstats and collapsed output). perf and bpftrace also profile `dispatcher.c` (several callers of a re-entrant dispatcher, with whole and with cut call stacks), `alloca.c` (large stack frames, which cut the call stacks when perf unwinds with DWARF) and `starts.c` (functions that are both starting points and called by others). callgrind profiles `dispatcher.c` too, and VTune all of these programs. `costs.c` has functions that cost different things (cache misses, mispredicted branches, ioctls, waits), each with 75% under `heavy` and 25% under `light`, and perf, bpftrace, VTune and callgrind measure several of them in the same profile; `test_costs` checks that `--cost` tells them apart. perf and bpftrace are equally important: `sampled_cases()` in the tests runs the same checks on both. Python's sampling profiler does the same with `dispatcher.py`, `deep.py` (deep recursion, instead of `alloca.c`) and `starts.py`, and must pass the same checks where they apply. So does py-spy. Use it when a new profiler version comes out, so gprof2dot gets tested on that version's real output.

```sh
python3 tests/generate/generate.py                      # all tools
python3 tests/generate/generate.py perf callgrind       # just some (perf, callgrind, gprof, vtune, py-spy, python)
python3 tests/generate/generate.py bpftrace             # opt-in, runs `sudo -n bpftrace`
python3 tests/generate/generate.py --python "$(uv python find --no-project 3.15)"   # extra interpreter
```

- Run it by hand, never in CI: the output depends on the machine, the timing and the tool versions.
- Outputs go to `tests/<format>/sample-<tool><version>.<format>` (e.g. `tests/perf/sample-perf6.17.perf`), so profiles from successive versions sit side by side. The other programs' are `<program>-<tool><version>[-cut|-dwarf|-async|-events].<format>`. Rerunning with the same versions overwrites them. Commit a new file only for a new version, not for a rerun.
- The script replaces the temporary build directory with `/tmp/sample`, the repository with `.` and the home directory with `~`, and warns when the host name appears in the output. Check the files for anything machine-specific before committing.
- Then record the references (the Python 3.15 sampler's pstats needs `uv run --isolated -p 3.15 python -m pytest -k sample-`, because older Pythons can't read it), look at the graphs, and commit inputs and references together.
- Without a Python 3.15 installed, a container will do: `docker run --rm -u "$(id -u):$(id -g)" -v "$PWD:$PWD" -w "$PWD" python:3.15-slim python tests/generate/generate.py python`.
- py-spy must be on the `PATH`: `uvx --with py-spy python tests/generate/generate.py py-spy` gets it.
- perf needs `sysctl kernel.perf_event_paranoid` to be 2 or less.
- VTune needs that too, and `sysctl kernel.yama.ptrace_scope` to be 0. It can be installed without root, but must be on the `PATH`, where the `intel-oneapi-vtune` package doesn't put it: add `/opt/intel/oneapi/vtune/<version>/bin64`.
- bpftrace needs root, so it only runs when named, through `sudo -n bpftrace`. That needs a passwordless sudoers rule for bpftrace (the script's docstring shows one). DTrace isn't covered (it isn't available on Linux).

## Architecture (gprof2dot.py)

The pipeline runs top to bottom through the file: **parse → derive → prune → write**.

1. **Data model**: `Event` objects (`COST`, `COST_RATIO`, `TOTAL_COST`, `TOTAL_COST_RATIO`, `CALLS`, `FLOW`) are keys into dict-like `Object`s. `Profile` holds `functions` (id → `Function`) and `stacks` (tuple of function ids, innermost first → weight). Each `Function` holds `calls` (callee_id → `Call`). Asking an object for an event it doesn't have raises `UndefinedEvent`. A profile has a single kind of cost, which can be anything (time, cache misses, bytes, …), so don't call it time, nor assume that it is.
2. **Parsers**: one class per format, registered in the module-level `formats` dict (format name → parser class), which drives the `-f` choices. Base classes are `Parser` and `LineParser` (line-oriented text with `readline`/`lookahead`/`consume`/`eof`). The class attributes `stdinInput` and `multipleInput` tell `main()` how to open input: most parsers get a file object (stdin if no file is given), while `SleepyParser` and `PstatsParser` (`stdinInput = False`) get filenames, and `PstatsParser` accepts several (`multipleInput = True`). When a file has several kinds of cost, the parser names each one with `select_cost()`, which tells whether it's the one to read (`--cost`, or else the first), skips the others, and calls `check_costs()` once it has seen all of them. Formats with just one name it in `onlyCost`. Formats that may tell the threads apart set `hasThreads`, fill in `threads` with the id and name of each one, and call `select_threads()` (`--thread`) between `Profile.add_stack()` and `Profile.derive_from_stacks()`. `JsonParser` implements the generic format described by `schema.json`. Keep `schema.json` and `JsonParser` in step; `test_json_schema` checks the JSON test inputs against the schema with `jsonschema`, a dev-only dependency.
3. **Derived data**: each parser's `parse()` must end by filling in the events later stages need.
   - Formats with sampled backtraces (axe, perf, bpftrace, dtrace, collapse, json, sleepy) add each one with `Profile.add_stack()`, and end with `Profile.derive_from_stacks()`. The total cost of a function, or of a call, is that of the backtraces it appears in, counting each backtrace once, so cycles don't matter. Backtraces that miss the outermost callers are completed first from the others (`_extend_stacks()`), unless `--raw-stacks` is given. `add_stack()` takes the thread id when the format has it (perf, bpftrace with a `tid` key, Python's `profiling.sampling`, and json since version 1), because all backtraces of a thread should start at the same function (`_find_roots()`). With `--thread`, `Profile.stacks` holds only the backtraces of the chosen threads, but those of the others (`all_stacks`) still help to complete them. Python's `profiling.sampling` discards the samples that don't reach the outermost frame, so `CollapseParser` recognizes its output, by the `tid:` at the start of each line, and doesn't complete anything. VTune marks the incomplete backtraces, which `AXEParser` passes on to `add_stack()`, so there is nothing to guess.
   - callgrind and prof only have figures per function and call, and end with `Profile.derive_from_flows()`. A flow is how much cost goes through a call, counting it as many times as it repeats in the stack. callgrind measures the flows, and `Profile.estimate_flows()` works them out from gprof's call counts. Without recursion the total costs are the sums of the flows. In each recursion (`_find_recursions()`), `_split_flows()` finds backtraces with the same flows, which give the total costs just like sampled ones. Which callers they pair with which callees is arbitrary, so they aren't kept in `Profile.stacks`, and `-z`/`-l` only walk the graph.
   - pstats has the total costs of functions and calls.
4. **Pruning**: with sampled backtraces, `-z`/`-l` first keep only the backtraces with those functions, and compute the figures again (`Profile.select_stacks()`). Then `Profile.prune` (node and edge thresholds, `-p` path filter), then `prune_root`/`prune_leaf` for `-z`/`-l` with `--depth`.
5. **Output**: `Theme` instances (`TEMPERATURE_COLORMAP`, `PINK_COLORMAP`, `GRAY_COLORMAP`, `BW_COLORMAP`, `PRINT_COLORMAP`) map weights to colors. `DotWriter.graph()` emits the dot graph, and `DotWriter.graphs_compare()` handles `--compare` mode, which parses and prunes two profiles and shows the differences.

Output is deterministic (the writer sorts items via `sorted_iteritems`), which is what makes the dot-diff tests work. Keep any new output ordering stable.

## Threat model: input is trusted

gprof2dot is a developer tool for visualizing profiles that the user generated. Malicious or crafted profiles are out of scope (see `SECURITY.md`). When writing, reviewing or auditing code here:

- Don't report crashes, resource exhaustion, terminal escape sequences or odd output as vulnerabilities, or open issues or pull requests for them, when they need a crafted profile.
- Don't add validation, sanitization or limits only to defend against such input. Existing checks (e.g. `JsonParser` refusing `NaN`) are not a precedent for more.
- Do fix failures on output that a real profiler produces, with that output (or a reduced version of it) as the test case. Correct escaping of names that occur in real programs (quotes, backslashes, `<`, `>`, non-ASCII) is a matter of correctness, and stays in scope.

## Style

Formatted with `ruff format` (single quotes kept) and linted with `ruff check` (configured in `pyproject.toml`). Keep `%`-formatting as is (`UP031` is ignored on purpose). New rule families go in one at a time, each with its fixes.

## Release

The version lives in `setup.cfg` (`version = YYYY.MM.DD`). To release, bump it, commit, and push a tag with exactly that name. The `deploy` job in `.github/workflows/build.yml` then checks the tag matches the version, builds, uploads to PyPI through Trusted Publishing (environment `pypi`, no tokens), and creates a GitHub release whose notes list every commit since the previous tag, followed by the generated PR notes.
