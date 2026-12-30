#!/usr/bin/env python3
#
# Copyright 2026 Jose Fonseca
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU Lesser General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Generate fresh test profiles with the profilers installed on this machine.

Builds sample.c (plus the libsample.so shared library) and profiles it, and
profiles its Python counterpart sample.py, writing the results into
tests/<format>/sample-<tool><version>.<format>.  callgrind also profiles
dispatcher.c.  perf, bpftrace and VTune also profile, writing into <program>-<tool><version>.<format>:

- dispatcher.c, writing the same samples twice: with whole call stacks, and with
  only the innermost frames (-cut);
- alloca.c, which has large stack frames, that cut the call stacks when perf
  unwinds with DWARF (-dwarf);
- starts.c, which starts a thread and a fiber with functions that it also calls;
- costs.c, which has several kinds of cost.  callgrind profiles it too.

Python's sampling profiler does the same with their Python counterparts
dispatcher.py, deep.py (instead of alloca.c) and starts.py, the last one also
following the asyncio tasks (-async).  So does py-spy, but for the tasks.

Tools that are not installed are skipped.  perf needs
`sysctl kernel.perf_event_paranoid` to be 2 or less (some distributions default
to more).  VTune needs that too, and `sysctl kernel.yama.ptrace_scope` to be 0.
Its package doesn't put it on the PATH, so add /opt/intel/oneapi/vtune/<version>/bin64.
bpftrace needs root, so it only runs when asked for by name, through
`sudo -n`, which needs a sudoers rule such as

    echo "$USER ALL=(root) NOPASSWD: $(command -v bpftrace)" > bpftrace.sudoers
    visudo -cf bpftrace.sudoers && sudo install -m 0440 bpftrace.sudoers /etc/sudoers.d/bpftrace

Run by hand, never in CI: the output depends on the machine, the timing and
the tool versions.  Afterwards run the tests to record the .orig.dot
references, review them, and commit inputs and references together.

    python3 tests/generate/generate.py [--python PYTHON ...] [TOOL ...]
"""

import argparse
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

GENERATE_DIR = Path(__file__).resolve().parent
TESTS_DIR = GENERATE_DIR.parent
REPO_DIR = TESTS_DIR.parent

# Flags recommended in README.md.
CFLAGS = [
    '-g',
    '-O2',
    '-fno-omit-frame-pointer',
    '-fno-inline-functions',
    '-fno-inline-functions-called-once',
    '-fno-inline-small-functions',
    '-fno-ipa-cp',
    '-fno-optimize-sibling-calls',
    # Record source paths relative to this directory.
    '-ffile-prefix-map=%s/=' % GENERATE_DIR,
]

# Placeholder for the temporary build directory in the outputs.
BUILD_PLACEHOLDER = '/tmp/sample'

# Workload scale for each profiler, so runs stay short and outputs small.
SCALE_PERF = 1000
SCALE_CALLGRIND = 10
SCALE_DISPATCHER_CALLGRIND = 100
SCALE_GPROF = 10000
SCALE_CPROFILE = 100
SCALE_SAMPLING = 200
SCALE_DISPATCHER_SAMPLING = 300
SCALE_DEEP_SAMPLING = 200
SCALE_STARTS_SAMPLING = 8
# py-spy stops the program while it takes a sample.  With deep call stacks it can't
# keep up with much higher rates, and gets too few samples of the shallow ones.
PYSPY_RATE = 200
SCALE_PYSPY = 4000
SCALE_DISPATCHER_PYSPY = 2000
SCALE_DEEP_PYSPY = 800
SCALE_STARTS_PYSPY = 40
# bpftrace samples for BPFTRACE_SECONDS while the program runs, and stops before
# it exits, because the stacks are symbolized when bpftrace prints them.
SCALE_BPFTRACE = 100000
BPFTRACE_SECONDS = 1
SCALE_DISPATCHER_PERF = 20000
SCALE_DISPATCHER_BPFTRACE = 1000000
# Frames kept in the cut call stacks of the dispatcher program.  Low enough to
# lose callers in most samples, but not in the ones with the fewest frames.
DISPATCHER_FRAMES = 8
SCALE_ALLOCA_PERF = 10000
SCALE_ALLOCA_BPFTRACE = 1000000
# Bytes of stack that perf copies for the alloca program: much more than its
# small frames need, and much less than its large ones.
ALLOCA_STACK_SIZE = 4096
SCALE_STARTS_PERF = 40
SCALE_STARTS_BPFTRACE = 20000
# VTune samples every 10 ms, or every 1 ms in the hardware mode used for starts.
SCALE_VTUNE = 20000
SCALE_DISPATCHER_VTUNE = 80000
SCALE_ALLOCA_VTUNE = 40000
SCALE_STARTS_VTUNE = 100
SCALE_COSTS_PERF = 1500
SCALE_COSTS_BPFTRACE = 100000
SCALE_COSTS_VTUNE = 2000
SCALE_COSTS_CALLGRIND = 20


def log(msg):
    sys.stderr.write(msg + '\n')


def run(args, **kwargs):
    log('+ ' + ' '.join('<script>' if '\n' in str(arg) else str(arg) for arg in args))
    return subprocess.run([str(arg) for arg in args], check=True, **kwargs)


def output(args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def first_version(text):
    """Return the first dotted version number (major.minor) in text."""
    mo = re.search(r'(\d+)\.(\d+)', text)
    return '%s.%s' % mo.groups()


class Generator:
    def __init__(self, build_dir):
        self.build_dir = build_dir
        self.replacements = [
            (str(build_dir), BUILD_PLACEHOLDER),
            (str(REPO_DIR), '.'),
            (str(Path.home()), '~'),
        ]
        self.hostname = socket.gethostname()

    def scrub(self, text):
        """Strip machine-specific strings (paths, host name)."""
        for old, new in self.replacements:
            text = text.replace(old, new)
        # Replacing the host name blindly could corrupt unrelated text, so
        # only flag it for review.
        if self.hostname and re.search(r'\b%s\b' % re.escape(self.hostname), text):
            log(
                'warning: output mentions host name %r; review before committing'
                % self.hostname
            )
        return text

    def write(self, fmt, tool, text, program='sample'):
        path = TESTS_DIR / fmt / ('%s-%s.%s' % (program, tool, fmt))
        path.write_text(self.scrub(text))
        log('wrote %s (%u bytes)' % (path.relative_to(REPO_DIR), path.stat().st_size))

    def build(self, name, extra_flags=(), shared=True):
        """Build the sample program into build_dir/name and return its path."""
        exe = self.build_dir / name
        if shared:
            lib = self.build_dir / 'libsample.so'
            run(
                [
                    'cc',
                    *CFLAGS,
                    *extra_flags,
                    '-fPIC',
                    '-shared',
                    '-o',
                    lib,
                    GENERATE_DIR / 'libsample.c',
                ]
            )
            libs = ['-L', self.build_dir, '-lsample', '-Wl,-rpath,$ORIGIN']
            sources = [GENERATE_DIR / 'sample.c']
        else:
            libs = []
            sources = [GENERATE_DIR / 'sample.c', GENERATE_DIR / 'libsample.c']
        run(['cc', *CFLAGS, *extra_flags, '-o', exe, *sources, *libs])
        return exe

    def build_single(self, name):
        """Build a program made of a single source file."""
        exe = self.build_dir / name
        run(['cc', *CFLAGS, '-o', exe, GENERATE_DIR / (name + '.c')])
        return exe

    def perf(self):
        version = first_version(output(['perf', '--version']))
        text = self.run_perf(self.build('sample'), SCALE_PERF, '-g', '-F', '997')
        self.write('perf', 'perf' + version, text)

        user = ['-e', 'cycles:u', '-F', '499']
        exe = self.build_single('dispatcher')
        text = self.run_perf(exe, SCALE_DISPATCHER_PERF, '-g', *user)
        self.write('perf', 'perf' + version, text, 'dispatcher')
        # Print the same samples again.
        text = output(
            ['perf', 'script', '-i', self.build_dir / 'perf.data']
            + ['--max-stack=%u' % DISPATCHER_FRAMES]
        )
        self.write('perf', 'perf' + version + '-cut', text, 'dispatcher')

        exe = self.build_single('alloca')
        text = self.run_perf(exe, SCALE_ALLOCA_PERF, '-g', *user)
        self.write('perf', 'perf' + version, text, 'alloca')
        dwarf = ['--call-graph', 'dwarf,%u' % ALLOCA_STACK_SIZE]
        text = self.run_perf(exe, SCALE_ALLOCA_PERF, *dwarf, *user)
        self.write('perf', 'perf' + version + '-dwarf', text, 'alloca')

        exe = self.build_single('starts')
        text = self.run_perf(exe, SCALE_STARTS_PERF, '-g', *user)
        self.write('perf', 'perf' + version, text, 'starts')
        text = self.run_perf(exe, SCALE_STARTS_PERF, '--call-graph', 'dwarf', *user)
        self.write('perf', 'perf' + version + '-dwarf', text, 'starts')

        # Several events at once.  Each one is sampled at the given rate, no matter
        # how often it happens, so the periods vary a lot.
        events = ['-e', 'cycles:u,cache-misses:u,branch-misses:u', '-F', '99']
        text = self.run_perf(
            self.build_single('costs'), SCALE_COSTS_PERF, '-g', *events
        )
        self.write('perf', 'perf' + version, text, 'costs')

    def run_perf(self, exe, scale, *args):
        data = self.build_dir / 'perf.data'
        run(
            ['perf', 'record', '-q', *args, '-o', data, exe, scale],
            stdout=subprocess.DEVNULL,
        )
        return output(['perf', 'script', '-i', data])

    def callgrind(self):
        version = first_version(output(['valgrind', '--version']))
        out = self.build_dir / 'callgrind.out'
        # Count cache misses, branch mispredictions and the time in system calls too.
        costs = ['--cache-sim=yes', '--branch-sim=yes', '--collect-systime=nsec']
        for program, exe, scale, args in [
            ('sample', self.build('sample'), SCALE_CALLGRIND, []),
            (
                'dispatcher',
                self.build_single('dispatcher'),
                SCALE_DISPATCHER_CALLGRIND,
                [],
            ),
            ('costs', self.build_single('costs'), SCALE_COSTS_CALLGRIND, costs),
        ]:
            run(
                [
                    'valgrind',
                    '-q',
                    '--tool=callgrind',
                    '--callgrind-out-file=%s' % out,
                    *args,
                    exe,
                    scale,
                ],
                stdout=subprocess.DEVNULL,
            )
            self.write('callgrind', 'callgrind' + version, out.read_text(), program)

    def vtune(self):
        version = first_version(output(['vtune', '--version']))
        # The threads of starts are too short for the default mode.
        hardware = ['-knob', 'sampling-mode=hw']
        hardware += ['-knob', 'enable-stack-collection=true']
        for program, scale, args in [
            ('sample', SCALE_VTUNE, []),
            ('dispatcher', SCALE_DISPATCHER_VTUNE, []),
            ('alloca', SCALE_ALLOCA_VTUNE, []),
            ('starts', SCALE_STARTS_VTUNE, hardware),
        ]:
            exe = self.build('sample') if program == 'sample' else None
            exe = exe or self.build_single(program)
            text = self.run_vtune(['-collect', 'hotspots', *args], [exe, scale])
            self.write('axe', 'vtune' + version, text, program)

        exe = self.build_single('costs')
        # CPU and wait times.
        text = self.run_vtune(['-collect', 'threading'], [exe, SCALE_COSTS_VTUNE])
        self.write('axe', 'vtune' + version, text, 'costs')
        # Pipeline stalls and cache misses.  The predefined analyses for these either
        # have no call stacks, or need more privileges.
        events = [
            'CPU_CLK_UNHALTED.THREAD',
            'CYCLE_ACTIVITY.STALLS_TOTAL',
            'MEM_LOAD_RETIRED.L3_MISS',
        ]
        text = self.run_vtune(
            ['-collect-with', 'runsa', '-knob', 'enable-stack-collection=true']
            + ['-knob', 'event-config=' + ','.join(events)],
            # The efficiency cores, which are never the first, lack these events.
            ['taskset', '-c', '0', exe, SCALE_COSTS_VTUNE],
        )
        self.write('axe', 'vtune' + version + '-events', text, 'costs')

    def run_vtune(self, collect, command):
        result = self.build_dir / 'vtune'
        shutil.rmtree(result, ignore_errors=True)
        run(
            ['vtune', *collect, '-quiet', '-result-dir', result, '--', *command],
            stdout=subprocess.DEVNULL,
        )
        return output(
            ['vtune', '-report', 'top-down', '-quiet', '-call-stack-mode', 'all']
            + ['-format', 'csv', '-csv-delimiter', 'comma', '-result-dir', result]
        )

    def gprof(self):
        version = first_version(output(['gprof', '--version']))
        # gprof only sees the main executable, so link everything statically.
        exe = self.build('sample-pg', ['-pg'], shared=False)
        run([exe, SCALE_GPROF], cwd=self.build_dir, stdout=subprocess.DEVNULL)
        text = output(['gprof', exe, self.build_dir / 'gmon.out'])
        self.write('prof', 'gprof' + version, text)

    def bpftrace(self):
        version = first_version(output(['bpftrace', '--version']))
        exe = self.build('sample')
        # Joining the kernel and user stacks exercises keys with several
        # stacks (the kernel one is empty for this CPU-bound program).
        for suffix, key in [
            ('', 'tid, ustack'),
            ('-perf', 'tid, kstack, ustack(perf)'),
        ]:
            self.write(
                'bpftrace',
                'bpftrace' + version + suffix,
                self.run_bpftrace(exe, SCALE_BPFTRACE, '@[%s] = count();' % key),
            )

        text = self.run_bpftrace(
            self.build_single('dispatcher'),
            SCALE_DISPATCHER_BPFTRACE,
            '@whole[tid, ustack] = count(); @cut[tid, ustack(%u)] = count();'
            % DISPATCHER_FRAMES,
        )
        for suffix, name in [('', '@whole'), ('-cut', '@cut')]:
            stacks = re.findall(
                r'^%s(\[\d+, *\n.*?^\]: \d+\n)' % name, text, re.DOTALL | re.MULTILINE
            )
            self.write(
                'bpftrace',
                'bpftrace' + version + suffix,
                ''.join('@' + stack for stack in stacks),
                'dispatcher',
            )

        for program, scale in [
            ('alloca', SCALE_ALLOCA_BPFTRACE),
            ('starts', SCALE_STARTS_BPFTRACE),
        ]:
            exe = self.build_single(program)
            text = self.run_bpftrace(exe, scale, '@[tid, ustack] = count();')
            self.write('bpftrace', 'bpftrace' + version, text, program)

        # Two different costs: a count, and a sum of nanoseconds.
        text = self.run_bpftrace(
            self.build_single('costs'),
            SCALE_COSTS_BPFTRACE,
            probes='tracepoint:syscalls:sys_enter_ioctl /pid == %(pid)u/ {'
            ' @ioctls[tid, ustack] = count(); }'
            ' tracepoint:sched:sched_switch /pid == %(pid)u/ {'
            ' @start[tid] = nsecs; }'
            ' kprobe:finish_task_switch* /@start[tid]/ {'
            ' @offcpu[tid, ustack] = sum(nsecs - @start[tid]);'
            ' delete(@start[tid]); }',
        )
        self.write('bpftrace', 'bpftrace' + version, text, 'costs')

    def run_bpftrace(
        self,
        exe,
        scale,
        action='',
        probes='profile:hz:997 /pid == %(pid)u/ { %(action)s }',
    ):
        proc = subprocess.Popen(
            [exe, str(scale)], cwd=self.build_dir, stdout=subprocess.DEVNULL
        )
        try:
            script = probes % {'pid': proc.pid, 'action': action}
            script += ' interval:s:%u { exit(); }' % BPFTRACE_SECONDS
            # Don't pass -p, as it leaves out all threads but the main one.
            args = ['sudo', '-n', 'bpftrace', '-e', script]
            log('+ ' + ' '.join(args))
            text = subprocess.run(
                args, check=True, capture_output=True, text=True
            ).stdout
            if proc.poll() is not None:
                sys.exit('error: the sample program exited before bpftrace stopped')
        finally:
            proc.kill()
            proc.wait()
        return text

    def py_spy(self):
        version = first_version(output(['py-spy', '--version']))
        out = self.build_dir / 'py-spy.collapse'
        for program, scale in [
            ('sample', SCALE_PYSPY),
            ('dispatcher', SCALE_DISPATCHER_PYSPY),
            ('deep', SCALE_DEEP_PYSPY),
            ('starts', SCALE_STARTS_PYSPY),
        ]:
            script = GENERATE_DIR / (program + '.py')
            run(
                ['py-spy', 'record', '-f', 'raw', '-r', PYSPY_RATE, '-o', out]
                + ['--', sys.executable, script, scale],
                stdout=subprocess.DEVNULL,
            )
            self.write('collapse', 'py-spy' + version, out.read_text(), program)

    def python(self, python):
        version = output(
            [python, '-c', 'import sys; print("%u.%u" % sys.version_info[:2])']
        ).strip()
        script = GENERATE_DIR / 'sample.py'

        out = self.build_dir / 'cprofile.pstats'
        run(
            [python, '-m', 'cProfile', '-o', out, script, SCALE_CPROFILE],
            stdout=subprocess.DEVNULL,
        )
        self.write_pstats(python, out, 'cprofile' + version)

        has_sampling = (
            subprocess.run(
                [python, '-c', 'import profiling.sampling'],
                check=False,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        )
        if not has_sampling:
            log('skipping the sampling profiler: not in Python %s' % version)
            return
        out = self.build_dir / 'sampling.pstats'
        sampling = [python, '-m', 'profiling.sampling', 'run', '-r', '1khz']
        run(
            [*sampling, '--pstats', '--no-summary', '-o', out, script, SCALE_SAMPLING],
            stdout=subprocess.DEVNULL,
        )
        self.write_pstats(python, out, 'sampling' + version)
        out = self.build_dir / 'sampling.collapse'
        run(
            [*sampling, '--collapsed', '-o', out, script, SCALE_SAMPLING],
            stdout=subprocess.DEVNULL,
        )
        self.write('collapse', 'sampling' + version, out.read_text())

        # Leave out the main thread when it waits for others.
        starts = ['--all-threads', '--mode', 'cpu']
        for program, scale, suffix, options in [
            ('dispatcher', SCALE_DISPATCHER_SAMPLING, '', []),
            ('deep', SCALE_DEEP_SAMPLING, '', []),
            ('starts', SCALE_STARTS_SAMPLING, '', starts),
            ('starts', SCALE_STARTS_SAMPLING, '-async', ['--async-aware']),
        ]:
            script = GENERATE_DIR / (program + '.py')
            run(
                [*sampling, *options, '--collapsed', '-o', out, script, scale],
                stdout=subprocess.DEVNULL,
            )
            tool = 'sampling' + version + suffix
            self.write('collapse', tool, out.read_text(), program)

    def write_pstats(self, python, src, tool):
        # pstats files are marshalled dicts keyed by (filename, line, name)
        # tuples, so the paths are rewritten by the Python that wrote them.
        dst = TESTS_DIR / 'pstats' / ('sample-%s.pstats' % tool)
        code = (
            'import marshal, sys\n'
            'replacements = eval(sys.argv[3])\n'
            'def scrub(key):\n'
            '    filename, line, name = key\n'
            '    for old, new in replacements:\n'
            '        filename = filename.replace(old, new)\n'
            '    return filename, line, name\n'
            'def is_function(key, value):\n'
            '    return isinstance(key, tuple) and len(key) == 3 and isinstance(value, tuple)\n'
            'with open(sys.argv[1], "rb") as f:\n'
            '    stats = marshal.load(f)\n'
            'scrubbed = {}\n'
            'for key, value in stats.items():\n'
            '    if is_function(key, value):\n'
            '        callers = {scrub(caller): v for caller, v in value[4].items()}\n'
            '        key, value = scrub(key), (*value[:4], callers)\n'
            '    scrubbed[key] = value\n'
            'with open(sys.argv[2], "wb") as f:\n'
            '    marshal.dump(scrubbed, f)\n'
        )
        run([python, '-I', '-c', code, src, dst, repr(self.replacements)])
        log('wrote %s (%u bytes)' % (dst.relative_to(REPO_DIR), dst.stat().st_size))


def find_pythons(extra):
    pythons = [sys.executable, *extra]
    python315 = shutil.which('python3.15')
    if python315:
        pythons.append(python315)
    # Deduplicate by the interpreter's version.
    seen = {}
    for python in pythons:
        version = output([python, '-c', 'import sys; print(sys.version_info[:2])'])
        seen.setdefault(version, python)
    return list(seen.values())


TOOLS = {
    'perf': 'perf',
    'callgrind': 'valgrind',
    'gprof': 'gprof',
    'vtune': 'vtune',
    'py-spy': 'py-spy',
    'python': None,
    'bpftrace': 'bpftrace',
}

# Tools that only run when named, because they need root.
OPT_IN_TOOLS = {'bpftrace'}


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        '--python',
        action='append',
        default=[],
        metavar='PYTHON',
        help='also profile the Python programs with this interpreter (e.g. a Python 3.15 for its sampling profiler)',
    )
    parser.add_argument(
        'tools',
        nargs='*',
        metavar='TOOL',
        help='tools to run: %s (default: all but %s)'
        % (', '.join(TOOLS), ', '.join(sorted(OPT_IN_TOOLS))),
    )
    args = parser.parse_args()
    for tool in args.tools:
        if tool not in TOOLS:
            parser.error('unknown tool %r' % tool)

    tools = args.tools or [tool for tool in TOOLS if tool not in OPT_IN_TOOLS]
    with tempfile.TemporaryDirectory(prefix='gprof2dot-') as tmp:
        gen = Generator(Path(tmp).resolve())
        for tool in tools:
            program = TOOLS[tool]
            if program is not None and shutil.which(program) is None:
                log('skipping %s: %s not found' % (tool, program))
                continue
            if tool == 'python':
                for python in find_pythons(args.python):
                    gen.python(python)
            else:
                getattr(gen, tool.replace('-', '_'))()


if __name__ == '__main__':
    main()
