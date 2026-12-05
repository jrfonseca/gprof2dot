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
tests/<format>/sample-<tool><version>.<format>.  Tools that are not
installed are skipped.  bpftrace needs root, so it only runs when asked for
by name, through `sudo -n`, which needs a sudoers rule such as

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
SCALE_GPROF = 10000
SCALE_CPROFILE = 100
SCALE_SAMPLING = 200
# bpftrace samples for BPFTRACE_SECONDS while the program runs, and stops before
# it exits, because the stacks are symbolized when bpftrace prints them.
SCALE_BPFTRACE = 100000
BPFTRACE_SECONDS = 1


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

    def write(self, fmt, tool, text):
        path = TESTS_DIR / fmt / ('sample-%s.%s' % (tool, fmt))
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

    def perf(self):
        version = first_version(output(['perf', '--version']))
        exe = self.build('sample')
        data = self.build_dir / 'perf.data'
        run(
            ['perf', 'record', '-q', '-g', '-F', '997', '-o', data, exe, SCALE_PERF],
            stdout=subprocess.DEVNULL,
        )
        text = output(['perf', 'script', '-i', data])
        self.write('perf', 'perf' + version, text)

    def callgrind(self):
        version = first_version(output(['valgrind', '--version']))
        exe = self.build('sample')
        out = self.build_dir / 'callgrind.out'
        run(
            [
                'valgrind',
                '-q',
                '--tool=callgrind',
                '--callgrind-out-file=%s' % out,
                exe,
                SCALE_CALLGRIND,
            ],
            stdout=subprocess.DEVNULL,
        )
        text = out.read_text()
        self.write('callgrind', 'callgrind' + version, text)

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
        for suffix, key in [('', 'ustack'), ('-perf', 'kstack, ustack(perf)')]:
            self.write(
                'bpftrace',
                'bpftrace' + version + suffix,
                self.run_bpftrace(exe, '@[%s] = count();' % key),
            )

    def run_bpftrace(self, exe, action):
        proc = subprocess.Popen(
            [exe, str(SCALE_BPFTRACE)], cwd=self.build_dir, stdout=subprocess.DEVNULL
        )
        try:
            script = 'profile:hz:997 /pid == %u/ { %s } interval:s:%u { exit(); }' % (
                proc.pid,
                action,
                BPFTRACE_SECONDS,
            )
            args = ['sudo', '-n', 'bpftrace', '-p', str(proc.pid), '-e', script]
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
        help='also profile sample.py with this interpreter (e.g. a Python 3.15 for its sampling profiler)',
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
                getattr(gen, tool)()


if __name__ == '__main__':
    main()
