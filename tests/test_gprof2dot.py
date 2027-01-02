# Copyright 2013-2017 Jose Fonseca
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

"""Regression tests: run gprof2dot on sample profiles and diff the output
against reference files.

References (*.orig.dot, *.orig.txt) are committed next to the inputs.  A
missing reference is recorded from the current output and the test is
skipped, so a new test case only needs its input file; commit the recorded
reference with it.  On CI (the CI environment variable is set) a missing
reference fails instead.  Pass --force-refs to regenerate references after
an intended output change, and review the diff before committing.

Rendered *.orig.png files depend on the Graphviz version, so they are only
for local viewing and are not committed.

Generated outputs are written to per-test temporary directories, so the
tests can run in parallel (pytest -n auto).
"""

import difflib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import gprof2dot

TESTS_DIR = Path(__file__).resolve().parent

FORMATS = [
    "axe",
    "bpftrace",
    "callgrind",
    "collapse",
    "json",
    "perf",
    "prof",
    "pstats",
    "sleepy",
    "dtrace",
]

FORMATS_COMPARE = [
    "axe",
    "callgrind",
    "json",
    "pstats",
]

HAVE_DOT = shutil.which('dot') is not None

ON_CI = os.environ.get('CI', '').lower() not in ('', '0', 'false', 'no')


def run_gprof2dot(*args):
    try:
        gprof2dot.main([str(arg) for arg in args])
    except SystemExit as ex:
        if ex.code == gprof2dot.EXIT_UNSUPPORTED:
            pytest.skip('input not supported by Python %u.%u' % sys.version_info[:2])
        if ex.code not in (None, 0):
            pytest.fail('gprof2dot exited with status %r' % (ex.code,), pytrace=False)


def render(dot, png):
    if HAVE_DOT:
        subprocess.run(['dot', '-Tpng', '-o', str(png), str(dot)], check=True)


def check_reference(actual, ref, force_refs):
    """Diff actual against ref, recording ref when missing or forced."""
    if not force_refs and not ref.exists() and ON_CI:
        pytest.fail(
            'missing reference: %s (run the tests locally and commit it)'
            % ref.relative_to(TESTS_DIR),
            pytrace=False,
        )
    if force_refs or not ref.exists():
        shutil.copy(actual, ref)
        pytest.skip('reference recorded: %s' % ref.relative_to(TESTS_DIR))

    ref_lines = ref.read_text(encoding='UTF-8').splitlines(keepends=True)
    actual_lines = actual.read_text(encoding='UTF-8').splitlines(keepends=True)
    if ref_lines != actual_lines:
        diff = ''.join(
            difflib.unified_diff(
                ref_lines, actual_lines, fromfile=str(ref), tofile=str(actual)
            )
        )
        pytest.fail('output differs from reference:\n' + diff, pytrace=False)


def check_graph(dot, ref_dot, force_refs):
    """Render the generated graph, and check it against the reference."""
    png = dot.with_suffix('.png')
    render(dot, png)
    if (force_refs or not ref_dot.exists()) and png.exists():
        shutil.copy(png, ref_dot.with_suffix('.png'))
    check_reference(dot, ref_dot, force_refs)


# Sorted, so that every pytest-xdist worker collects the same tests in the
# same order.
FORMAT_CASES = sorted(
    (fmt, profile) for fmt in FORMATS for profile in (TESTS_DIR / fmt).glob('*.' + fmt)
)


@pytest.mark.parametrize(
    'fmt,profile',
    FORMAT_CASES,
    ids=['%s-%s' % (fmt, profile.stem) for fmt, profile in FORMAT_CASES],
)
def test_format(fmt, profile, tmp_path, force_refs):
    dot = tmp_path / (profile.stem + '.dot')
    run_gprof2dot('-f', fmt, '-o', dot, profile)
    check_graph(dot, profile.with_name(profile.stem + '.orig.dot'), force_refs)


COMPARE_CASES = sorted(
    (fmt, case_dir)
    for fmt in FORMATS_COMPARE
    for case_dir in (TESTS_DIR / 'compare' / fmt).iterdir()
    if case_dir.is_dir()
)


@pytest.mark.parametrize(
    'fmt,case_dir',
    COMPARE_CASES,
    ids=['%s-%s' % (fmt, case_dir.name) for fmt, case_dir in COMPARE_CASES],
)
def test_compare(fmt, case_dir, tmp_path, force_refs):
    ext = '.' + fmt
    name1 = case_dir.name + '1'
    name2 = case_dir.name + '2'
    dot = tmp_path / (name1 + '.dot')
    run_gprof2dot(
        '-f',
        fmt,
        '-o',
        dot,
        '--compare',
        case_dir / (name1 + ext),
        case_dir / (name2 + ext),
    )
    check_graph(dot, case_dir / (name1 + '.orig.dot'), force_refs)


# Command line option variants, checked against <stem>.<name>.orig.dot next to
# the (first) input.
OPTION_CASES = sorted(
    [
        ('callgrind', 'xapian', 'strip-wrap', ['-s', '-w']),
        ('collapse', 'synapse', 'raw-stacks', ['--raw-stacks']),
        ('json', 'costs', 'memory', ['--cost=Memory', '--node-label=total-cost']),
        # Two threads with the same name.
        ('json', 'threads', 'name', ['--thread=work*']),
        # The missing callers only show in another thread.
        ('json', 'threads', 'id', ['--thread=1002']),
        ('perf', 'threads', 'thread', ['--thread=1002']),
        ('bpftrace', 'threads', 'thread', ['--thread=1002']),
        ('collapse', 'starts-sampling3.15', 'thread', ['--thread=23']),
        ('json', 'dispatcher', 'root', ['-z', 'caller_a']),
        ('json', 'dispatcher', 'leaf', ['-l', 'callee_a', '--color-nodes-by-selfcost']),
        ('json', 'dispatcher', 'root-leaf', ['-z', 'dispatch', '-l', 'callee_b']),
        ('json', 'dispatcher-reentrant', 'root', ['-z', 'callee_a']),
        ('json', 'dispatcher-reentrant', 'root-depth', ['-z', 'caller_a', '--depth=2']),
        ('json', 'dispatcher-reentrant', 'leaf', ['-l', 'dispatch']),
        ('json', 'incomplete', 'raw-stacks', ['--raw-stacks']),
        ('json', 'memtrail.leaked', 'path-callees', ['-p', 'sample', '--path-callees']),
        ('axe', 'costs-vtune2026.8', 'wait', ['--cost=Wait Time']),
        ('bpftrace', 'costs-bpftrace0.25', 'offcpu', ['--cost=@offcpu']),
        ('callgrind', 'costs-callgrind3.26', 'bcm', ['--cost=Bcm']),
        ('perf', 'costs-perf7.0', 'branch-misses', ['--cost=branch-misses:u']),
        ('perf', 'dispatcher-perf7.0', 'root', ['-z', 'caller_b']),
        ('bpftrace', 'dispatcher-bpftrace0.25', 'root', ['-z', 'caller_b']),
        ('perf', 'glxgears', 'path', ['-p', 'libgl']),
        ('perf', 'glxgears', 'print-skew', ['-c', 'print', '--skew=0.5']),
        ('perf', 'glxgears', 'selftime', ['--color-nodes-by-selfcost']),
        (
            'pstats',
            'memtrail',
            'labels',
            [
                '--node-label=self-cost',
                '--node-label=total-cost',
                '--cost-format=%.3fs',
                '--show-samples',
            ],
        ),
        ('pstats', 'memtrail', 'full-path', ['--full-path']),
        ('pstats', 'memtrail', 'leaf', ['-l', '*read_fmt', '--depth=2']),
        ('pstats', 'memtrail', 'path', ['-p', 'memtrail']),
        ('pstats', 'memtrail', 'path-callees', ['-p', 'memtrail', '--path-callees']),
        ('pstats', 'memtrail', 'root-depth', ['-z', '*:main', '--depth=1']),
        # The same directory with a different case.
        ('pstats', 'windows-paths', 'path', ['-p', r'C:\Project']),
    ]
)


@pytest.mark.parametrize(
    'fmt,stem,name,args',
    OPTION_CASES,
    ids=['%s-%s-%s' % case[:3] for case in OPTION_CASES],
)
def test_options(fmt, stem, name, args, tmp_path, force_refs):
    profile = TESTS_DIR / fmt / (stem + '.' + fmt)
    dot = tmp_path / ('%s.%s.dot' % (stem, name))
    run_gprof2dot('-f', fmt, '-o', dot, *args, profile)
    check_graph(dot, profile.with_name('%s.%s.orig.dot' % (stem, name)), force_refs)


@pytest.mark.parametrize(
    'old,new',
    [
        (['--color-nodes-by-selftime'], ['--color-nodes-by-selfcost']),
        (['--colour-nodes-by-selftime'], ['--color-nodes-by-selfcost']),
        (
            ['--node-label=self-time', '--time-format=%.2fs'],
            ['--node-label=self-cost', '--cost-format=%.2fs'],
        ),
        (['--node-label=total-time'], ['--node-label=total-cost']),
        (
            ['--node-label=self-time-percentage'],
            ['--node-label=self-cost-percentage'],
        ),
        (
            ['--node-label=total-time-percentage'],
            ['--node-label=total-cost-percentage'],
        ),
    ],
    ids=lambda args: args[0].lstrip('-'),
)
def test_old_options(old, new, tmp_path):
    """The options were named after time, before supporting other costs."""
    profile = TESTS_DIR / 'pstats' / 'memtrail.pstats'
    outputs = []
    for args in (old, new, []):
        output = tmp_path / ('%u.dot' % len(outputs))
        run_gprof2dot('-f', 'pstats', '-o', output, *args, profile)
        outputs.append(output.read_text(encoding='UTF-8'))
    assert outputs[0] == outputs[1]
    assert outputs[0] != outputs[2]


def test_cost_values(tmp_path):
    """Large costs are shown without an exponent."""
    profile = TESTS_DIR / 'callgrind' / 'sample-callgrind3.26.callgrind'
    dot = tmp_path / 'out.dot'
    run_gprof2dot('-f', 'callgrind', '--node-label=total-cost', '-o', dot, profile)
    assert re.search(r'main\\n1[0-9]{7}\\n', dot.read_text(encoding='UTF-8'))


def read_totals(dot):
    """Read the total time percentage of each function from a graph."""
    node_re = re.compile(r'label="(?:.*\\n)?(?P<name>.+?)\\n(?P<total>[0-9.]+)%\\n\(')
    return {
        mo.group('name'): float(mo.group('total'))
        for mo in node_re.finditer(dot.read_text(encoding='UTF-8'))
    }


# Linux perf and bpftrace profile the same programs, whose actual figures are
# known (see tests/generate/), and must pass the same tests.
def sampled_cases(pattern, formats=('perf', 'bpftrace')):
    return [
        pytest.param(fmt, profile, id='%s-%s' % (fmt, profile.stem))
        for fmt in formats
        for profile in sorted((TESTS_DIR / fmt).glob('%s.%s' % (pattern, fmt)))
    ]


def get_totals(fmt, profile, tmp_path, *args):
    """Get the total time percentage of every function in a profile."""
    dot = tmp_path / 'totals.dot'
    run_gprof2dot('-f', fmt, '-n0', '-e0', '-o', dot, *args, profile)
    return read_totals(dot)


# Python's sampling profiler has its own versions of the programs.
SAMPLED_PROGRAMS = [
    (fmt, program)
    for fmt, large in [
        ('perf', 'alloca'),
        ('bpftrace', 'alloca'),
        ('axe', 'alloca'),
        ('collapse', 'deep'),
    ]
    for program in ('sample', 'dispatcher', large, 'starts')
]


@pytest.mark.parametrize('fmt,program', SAMPLED_PROGRAMS)
def test_sampled_profiles(fmt, program):
    """No tool is left out."""
    assert sampled_cases(program + '-*[0-9]', [fmt])


ALL_SAMPLED = ('perf', 'bpftrace', 'axe', 'collapse')


@pytest.mark.parametrize(
    'fmt,profile',
    # callgrind doesn't sample, but its costs are enough to tell the callers apart.
    sampled_cases('dispatcher-*[0-9]', (*ALL_SAMPLED, 'callgrind')),
)
def test_dispatcher(fmt, profile, tmp_path):
    """The dispatcher doesn't mix up the time of its callers."""
    totals = get_totals(fmt, profile, tmp_path)
    # From the number of iterations in each function.
    assert totals['main'] == pytest.approx(100, abs=2)
    assert totals['caller_a'] == pytest.approx(100 * 42 / 52, abs=5)
    assert totals['callee_a'] == pytest.approx(100 * 42 / 52, abs=5)
    assert totals['visit'] == pytest.approx(100 * 36 / 52, abs=5)


@pytest.mark.parametrize('fmt,cut', sampled_cases('dispatcher-*-cut'))
def test_incomplete_stacks(fmt, cut, tmp_path):
    """The figures from incomplete call stacks are close to those from the same
    samples with whole call stacks."""
    whole_profile = cut.with_name(cut.name.replace('-cut.', '.'))
    whole = get_totals(fmt, whole_profile, tmp_path)
    assert {'main', 'caller_a', 'dispatch', 'callee_a', 'visit'} <= whole.keys()
    assert get_totals(fmt, cut, tmp_path) == pytest.approx(whole, abs=2)
    # Otherwise there was nothing to fix.
    assert get_totals(fmt, cut, tmp_path, '--raw-stacks')['main'] < 60


# The function where each kind of cost comes from.
COST_CASES = [
    ('perf', 'costs-*', 'cache-misses:u', 'chase'),
    ('perf', 'costs-*', 'branch-misses:u', 'guess'),
    ('bpftrace', 'costs-*', '@ioctls', 'query'),
    ('bpftrace', 'costs-*', '@offcpu', 'nap'),
    ('axe', 'costs-*[0-9]', 'Wait Time', 'nap'),
    ('axe', 'costs-*[0-9]', 'Wait Count', 'nap'),
    (
        'axe',
        'costs-*-events',
        'Hardware Event Count:CYCLE_ACTIVITY.STALLS_TOTAL',
        'chase',
    ),
    (
        'axe',
        'costs-*-events',
        'Hardware Event Count:MEM_LOAD_RETIRED.L3_MISS',
        'chase',
    ),
    ('callgrind', 'costs-*', 'D1mr', 'chase'),
    ('callgrind', 'costs-*', 'Bcm', 'guess'),
    ('callgrind', 'costs-*', 'sysCount', 'query'),
]


@pytest.mark.parametrize(
    'fmt,pattern,cost,function', COST_CASES, ids=['%s-%s' % c[::2] for c in COST_CASES]
)
def test_costs(fmt, pattern, cost, function, tmp_path):
    """Each cost is told from the others in the same profile."""
    profiles = [case.values[1] for case in sampled_cases(pattern, [fmt])]
    assert profiles
    for profile in profiles:
        totals = get_totals(fmt, profile, tmp_path, '--cost=' + cost)
        assert totals['main'] == pytest.approx(100, abs=3)
        assert totals[function] == pytest.approx(100, abs=12)
        assert totals['heavy'] == pytest.approx(75, abs=5)
        assert totals['light'] == pytest.approx(25, abs=5)


# Some profile of each format, and the costs in it.
COST_NAMES = [
    ('axe', 'top-down', ['CPU Time']),
    ('bpftrace', 'threads', ['@']),
    ('callgrind', 'comments', ['Ir', 'Dr']),
    ('collapse', 'python-gc', ['Samples']),
    ('dtrace', '*', ['Samples']),
    ('json', 'costs', ['Allocations', 'Memory', '#3']),
    ('perf', 'periods', ['cache-misses']),
    ('perf', 'inlined', ['cycles:P']),
    ('prof', '*', ['Time']),
    ('pstats', 'memtrail', ['Time']),
    ('sleepy', '*', ['Samples']),
]


@pytest.mark.parametrize(
    'fmt,stem,names', COST_NAMES, ids=['%s-%s' % c[:2] for c in COST_NAMES]
)
def test_cost_names(fmt, stem, names, capfd, tmp_path):
    profile = min((TESTS_DIR / fmt).glob('%s.%s' % (stem, fmt)))
    dot = tmp_path / 'out.dot'
    args = ['-f', fmt, '-o', str(dot), str(profile)]
    capfd.readouterr()

    with pytest.raises(SystemExit) as excinfo:
        gprof2dot.main(['--cost=help', *args])
    assert excinfo.value.code == 0
    out, err = capfd.readouterr()
    assert out.splitlines() == [names[0] + ' (default)', *names[1:]]
    assert err == ''
    assert not dot.exists()

    # There is only something to say when there are others.
    gprof2dot.main(args)
    err = capfd.readouterr().err
    if len(names) > 1:
        assert 'using the first cost, %s;' % names[0] in err
        assert ': %s\n' % ', '.join(names[1:]) in err
    else:
        assert '--cost' not in err
    default = dot.read_text(encoding='UTF-8')
    gprof2dot.main(['--cost', names[0], *args])
    assert '--cost' not in capfd.readouterr().err
    assert dot.read_text(encoding='UTF-8') == default

    with pytest.raises(SystemExit) as excinfo:
        gprof2dot.main(['--cost=nothing', *args])
    assert excinfo.value.code == 1
    err = capfd.readouterr().err
    assert 'no cost named nothing; the profile has: %s\n' % ', '.join(names) in err


def test_axe_costs(capfd, tmp_path):
    """The parts of a cost are only mentioned when asked for."""
    profile = TESTS_DIR / 'axe' / 'starts-vtune2026.8.axe'
    args = ['-f', 'axe', '-o', str(tmp_path / 'out.dot'), str(profile)]
    capfd.readouterr()
    gprof2dot.main(args)
    assert 'to choose another: Instructions Retired\n' in capfd.readouterr().err
    with pytest.raises(SystemExit):
        gprof2dot.main(['--cost=help', *args])
    out = capfd.readouterr().out.splitlines()
    assert 'CPU Time:Spin Time' in out
    # Percentages and rates can't be added up.
    assert not [name for name in out if name.startswith('Microarchitecture Usage')]


def test_axe_without_costs(capfd, tmp_path):
    profile = tmp_path / 'columns.axe'
    profile.write_text('Function Stack,CPU Time:Total,Module\nTotal,100.0,[Unknown]\n')
    with pytest.raises(SystemExit) as excinfo:
        gprof2dot.main(['-f', 'axe', str(profile)])
    assert excinfo.value.code == 1
    assert 'no columns with costs' in capfd.readouterr().err


def test_compare_costs(capfd, tmp_path):
    costs = TESTS_DIR / 'json' / 'costs.json'
    dot = tmp_path / 'out.dot'
    args = ['-f', 'json', '-o', dot, '--compare', costs]
    run_gprof2dot('--cost=Memory', *args, costs)
    assert r'large\n90.00%' in dot.read_text(encoding='UTF-8')
    assert capfd.readouterr().err == ''

    # Without --cost each profile has its own default.
    run_gprof2dot(*args, TESTS_DIR / 'json' / 'memtrail.leaked.json')
    err = capfd.readouterr().err
    assert 'warning: comparing different costs, Allocations and Memory\n' in err


# The threads of some profiles, largest first.
THREADS = [
    ('bpftrace', 'threads', ['1001  50.00%', '1002  50.00%']),
    (
        'json',
        'threads',
        [
            '1000  55.00% app',
            '1001  21.00% worker',
            '1003  15.00%',
            '1002   4.00% worker',
        ],
    ),
    # Started with another name.
    ('perf', 'glxgears', ['1326 100.00% glxgears']),
    ('perf', 'threads', ['1001  50.00% demo', '1002  50.00% demo']),
]


@pytest.mark.parametrize(
    'fmt,stem,lines', THREADS, ids=['%s-%s' % c[:2] for c in THREADS]
)
def test_list_threads(fmt, stem, lines, capfd, tmp_path):
    profile = TESTS_DIR / fmt / (stem + '.' + fmt)
    dot = tmp_path / 'out.dot'
    capfd.readouterr()
    with pytest.raises(SystemExit) as excinfo:
        gprof2dot.main(['-f', fmt, '--thread=help', '-o', str(dot), str(profile)])
    assert excinfo.value.code == 0
    assert capfd.readouterr().out.splitlines() == lines
    assert not dot.exists()


def test_list_threads_collapse(capfd):
    profile = TESTS_DIR / 'collapse' / 'starts-sampling3.15.collapse'
    capfd.readouterr()
    with pytest.raises(SystemExit):
        gprof2dot.main(['-f', 'collapse', '--thread=help', str(profile)])
    lines = capfd.readouterr().out.splitlines()
    ids = set(
        re.findall('^tid:([0-9]+);', profile.read_text(encoding='UTF-8'), re.MULTILINE)
    )
    assert {line.split()[0] for line in lines} == ids
    assert lines[0].split()[0] == '23'


# Hand-written profiles, and the actual figures of some of the threads.
THREAD_CASES = [
    ('perf', 'threads', '1002', {'clone3': 100, 'worker': 100, 'helper': 100}),
    ('bpftrace', 'threads', '1002', {'clone3': 100, 'worker': 100, 'helper': 100}),
    ('json', 'threads', '1002', {'clone3': 100, 'worker': 75, 'read': 75}),
    ('json', 'threads', 'worker', {'clone3': 100, 'worker': 96, 'read': 36}),
    ('json', 'threads', '1003', {'clone3': 100, 'logger': 100}),
    ('json', 'threads', 'app', {'main': 100, 'clone3': 45}),
]


@pytest.mark.parametrize(
    'fmt,stem,thread,totals',
    THREAD_CASES,
    ids=['%s-%s-%s' % c[:3] for c in THREAD_CASES],
)
def test_threads(fmt, stem, thread, totals, tmp_path):
    """The figures are relative to the cost of the threads chosen."""
    profile = TESTS_DIR / fmt / (stem + '.' + fmt)
    actual = get_totals(fmt, profile, tmp_path, '--thread=' + thread)
    assert {name: actual[name] for name in totals} == pytest.approx(totals, abs=1)
    # Functions of the other threads are left out.
    assert ('main' in actual) == ('main' in totals)


def test_all_threads(tmp_path):
    """Choosing all of the threads is the same as choosing none."""
    profile = TESTS_DIR / 'perf' / 'starts-perf7.0.perf'
    assert get_totals('perf', profile, tmp_path, '--thread=*') == get_totals(
        'perf', profile, tmp_path
    )


@pytest.mark.parametrize(
    'fmt,name,status,message',
    [
        ('perf', 'threads.perf', 1, 'error: no thread matches 1; use --thread=help'),
        ('bpftrace', 'dd-kernel.bpftrace', 1, "doesn't tell the threads apart"),
        ('json', 'costs.json', 1, "doesn't tell the threads apart"),
        ('axe', 'top-down.axe', 2, '--thread does not apply to the axe format'),
    ],
    ids=['no-match', 'bpftrace', 'json', 'axe'],
)
def test_thread_errors(fmt, name, status, message, capfd, tmp_path):
    args = ['-f', fmt, '--thread=1', '-o', str(tmp_path / 'out.dot')]
    capfd.readouterr()
    with pytest.raises(SystemExit) as excinfo:
        gprof2dot.main([*args, str(TESTS_DIR / fmt / name)])
    assert excinfo.value.code == status
    assert message in capfd.readouterr().err


def test_compare_threads(tmp_path):
    """The same threads are chosen in both profiles."""
    profile = TESTS_DIR / 'json' / 'threads.json'
    dot = tmp_path / 'out.dot'
    args = ['-f', 'json', '-o', dot, '--thread=worker', '--compare']
    run_gprof2dot(*args, profile, profile)
    text = dot.read_text(encoding='UTF-8')
    assert r'worker\n96.00%' in text
    assert 'main' not in text


@pytest.mark.parametrize('args', [[], ['--raw-stacks']], ids=['extended', 'raw'])
@pytest.mark.parametrize(
    'fmt,profile',
    sampled_cases('alloca-*[0-9]', ('perf', 'bpftrace', 'axe'))
    + sampled_cases('deep-*', ['collapse']),
)
def test_large_frames(fmt, profile, args, tmp_path):
    """Large stack frames don't matter when unwinding with frame pointers, nor do
    deep call stacks to Python's sampling profiler."""
    totals = get_totals(fmt, profile, tmp_path, *args)
    assert totals['main'] == pytest.approx(100, abs=2)
    assert totals['even_a'] == pytest.approx(100 * 3 / 6, abs=8)
    for name in ('even_b', 'small', 'large'):
        assert totals[name] == pytest.approx(100 * 1 / 6, abs=8)


# bpftrace can't unwind with DWARF.
@pytest.mark.parametrize('fmt,profile', sampled_cases('alloca-*-dwarf', ['perf']))
def test_large_frames_dwarf(fmt, profile, tmp_path):
    """Large stack frames hide the callers in some of the samples."""
    totals = get_totals(fmt, profile, tmp_path)
    assert totals['main'] == pytest.approx(100, abs=2)
    assert totals['even_a'] == pytest.approx(100 * 3 / 6, abs=8)
    assert totals['even_b'] == pytest.approx(100 * 1 / 6, abs=8)
    # large never shows, so small wrongly gets its time.  Nothing in the profile
    # tells otherwise.
    assert 'large' not in totals
    assert totals['small'] == pytest.approx(100 * 2 / 6, abs=8)

    raw = get_totals(fmt, profile, tmp_path, '--raw-stacks')
    assert raw['main'] < 60
    assert raw['even_a'] < 40


@pytest.mark.parametrize('args', [[], ['--raw-stacks']], ids=['extended', 'raw'])
@pytest.mark.parametrize(
    'fmt,profile',
    sampled_cases('starts-*') + sampled_cases('starts-*[0-9]', ['axe', 'collapse']),
)
def test_starting_points(fmt, profile, args, tmp_path):
    """Functions that start a thread or a fiber, and are also called by main.

    The call stacks show what started the thread or the fiber, so they aren't
    taken for incomplete ones, and main doesn't get their time.
    """
    totals = get_totals(fmt, profile, tmp_path, *args)
    assert totals['worker'] == pytest.approx(50, abs=8)
    assert totals['fiber'] == pytest.approx(50, abs=8)
    # Frame pointers lead from the fiber to what started it.
    main = 50 if fmt == 'axe' or profile.stem.endswith('-dwarf') else 75
    assert totals['main'] == pytest.approx(main, abs=8)


@pytest.mark.parametrize('fmt,profile', sampled_cases('starts-*-async', ['collapse']))
def test_tasks(fmt, profile, tmp_path):
    """Tasks without a name go to the same node."""
    totals = get_totals(fmt, profile, tmp_path)
    assert totals['fiber'] == pytest.approx(100, abs=2)
    assert totals['parent'] == pytest.approx(50, abs=8)
    assert totals['parent task'] == totals['parent']
    assert totals['Task'] == pytest.approx(100, abs=2)
    assert not [name for name in totals if re.search(r'-(0x)?[0-9]', name)]


# Hand-written profiles, and their actual figures.
STACK_CASES = [
    # clone3 is called by main nearly as often as it starts the other thread, and
    # helper is mostly the outermost function, so just the thread ids help.
    ('perf', 'threads', {'main': 50, 'clone3': 70, 'worker': 50, 'helper': 50}),
    ('bpftrace', 'threads', {'main': 50, 'clone3': 70, 'worker': 50, 'helper': 50}),
    # The last of the four samples stands for more events than the others together.
    ('perf', 'periods', {'main': 100, 'lookup': 30, 'scan': 70}),
    # Even more often, more than the samples of the other thread.  For bpftrace the
    # thread id comes after the stack.
    ('perf', 'threads-short', {'main': 58, 'clone3': 75, 'worker': 42, 'helper': 42}),
    (
        'bpftrace',
        'threads-short',
        {'main': 58, 'clone3': 75, 'worker': 42, 'helper': 42},
    ),
    # VTune tells which call stacks are incomplete, so clone3 isn't one, even though
    # it's called more often than in the example above.
    ('axe', 'top-down', {'main': 70, '__clone3': 35, 'worker': 30, 'compare': 20}),
    # <GC> alone is from when the interpreter exits, not an incomplete stack.
    ('collapse', 'python-gc', {'work': 80, '_run_module_as_main': 80, '<GC>': 80}),
    ('collapse', 'python-tasks', {'Task': 90, 'Future': 20, 'load page: 1': 30}),
    ('json', 'thread-start', {'main': 50, 'clone3': 51, 'start_thread': 50}),
    # The same, but clone3 is called more often than it starts the other threads, so
    # just the thread ids help.
    (
        'json',
        'threads',
        {'main': 60, 'clone3': 65, 'start_thread': 40, 'worker': 24, 'logger': 15},
    ),
    ('json', 'incomplete-recursion', {'main': 100, 'walk': 100}),
    ('json', 'incomplete-syscall', {'main': 100, 'poll': 90, 'syscall': 30}),
    (
        'json',
        'incomplete-recursive-root',
        {'main': 50, 'loop': 50, 'poll': 50, 'parse': 100},
    ),
]


@pytest.mark.parametrize(
    'fmt,stem,totals', STACK_CASES, ids=['%s-%s' % c[:2] for c in STACK_CASES]
)
def test_extended_stacks(fmt, stem, totals, tmp_path):
    profile = TESTS_DIR / fmt / (stem + '.' + fmt)
    actual = get_totals(fmt, profile, tmp_path)
    assert {name: actual[name] for name in totals} == pytest.approx(totals, abs=1)


# Profiles without call stacks, and the actual figures of some functions in cycles.
CYCLE_CASES = [
    # In every program, the (below main) from ld.so calls __libc_start_main, which
    # calls the one from libc.so.
    ('callgrind', 'sample-callgrind3.22', {'main': 99, '(below main)': 99}),
    # a and b call each other a thousand times: only the figures of the cycle as a
    # whole matter.
    ('callgrind', 'deep-recursion', {'main': 100, 'a': 100, 'b': 100, 'leaf': 33}),
    # The same, called by three functions.  Getting out of a deep recursion must leave
    # each with its share.
    (
        'callgrind',
        'deep-recursion-callers',
        {'main': 100, 'x': 60, 'y': 30, 'z': 10, 'a': 100, 'b': 100, 'leaf': 33},
    ),
    # gprof itself gives 79.6% to main, which is in a cycle that nothing else calls.
    ('prof', 'dan.skorupski', {'main': 80, 'S9xMainLoop': 80}),
]


@pytest.mark.parametrize(
    'fmt,stem,totals', CYCLE_CASES, ids=['%s-%s' % c[:2] for c in CYCLE_CASES]
)
def test_cycles(fmt, stem, totals, tmp_path):
    profile = TESTS_DIR / fmt / (stem + '.' + fmt)
    actual = get_totals(fmt, profile, tmp_path)
    assert {name: actual[name] for name in totals} == pytest.approx(totals, abs=1)


def test_axe_gprof_cc(capfd, tmp_path):
    """VTune's gprof-cc reports are refused, saying which one to use."""
    profile = tmp_path / 'gprof-cc.axe'
    profile.write_text(
        'Index  % CPU Time:Total  CPU Time:Self  CPU Time:Children  Name\n'
    )
    with pytest.raises(SystemExit) as excinfo:
        gprof2dot.main(['-f', 'axe', str(profile)])
    assert excinfo.value.code == 1
    assert 'vtune -report top-down' in capfd.readouterr().err


def test_total_option(capfd, tmp_path):
    """The default of --total is still accepted, now that there is no other."""
    profile = TESTS_DIR / 'json' / 'cycle.json'
    output = tmp_path / 'out.dot'
    gprof2dot.main(
        ['-f', 'json', '--total=callstacks', '-o', str(output), str(profile)]
    )
    assert output.read_text() == profile.with_suffix('.orig.dot').read_text()
    with pytest.raises(SystemExit):
        gprof2dot.main(['-f', 'json', '--total=callratios', str(profile)])
    assert 'callratios' in capfd.readouterr().err


# --compare option variants, checked against <dir>1.<name>.orig.dot.
COMPARE_OPTION_CASES = [
    ('callgrind', 'test', 'color-by-difference', ['--compare-color-by-difference']),
    ('callgrind', 'test', 'only-slower', ['--compare-only-slower']),
    ('callgrind', 'module', 'color-by-difference', ['--compare-color-by-difference']),
    ('callgrind', 'unmatched', 'strip-wrap', ['-s', '-w']),
    # Every matched function differs by the same amount: rescaling the
    # differences must not divide by zero.
    (
        'json',
        'equal-difference',
        'color-by-difference',
        ['--compare-color-by-difference'],
    ),
    # The functions are in a different order in the second profile, so the
    # differences must be paired up by name, not by id order.
    ('json', 'reordered', 'color-by-difference', ['--compare-color-by-difference']),
    # Both functions differ by 20 points, but not exactly, due to rounding.
    ('json', 'rounding', 'color-by-difference', ['--compare-color-by-difference']),
    # A function is missing from the second profile, and all others differ: the
    # smallest difference must not look like no difference.
    ('json', 'missing', 'color-by-difference', ['--compare-color-by-difference']),
]


@pytest.mark.parametrize(
    'fmt,case,name,args',
    COMPARE_OPTION_CASES,
    ids=['%s-%s-%s' % case[:3] for case in COMPARE_OPTION_CASES],
)
def test_compare_options(fmt, case, name, args, tmp_path, force_refs):
    case_dir = TESTS_DIR / 'compare' / fmt / case
    ext = '.' + fmt
    dot = tmp_path / ('%s1.%s.dot' % (case, name))
    run_gprof2dot(
        '-f',
        fmt,
        '-o',
        dot,
        '--compare',
        *args,
        case_dir / (case + '1' + ext),
        case_dir / (case + '2' + ext),
    )
    check_graph(dot, case_dir / ('%s1.%s.orig.dot' % (case, name)), force_refs)


def test_list_functions_dump(capfd):
    # The dump includes object addresses, so only smoke test it.
    profile = TESTS_DIR / 'pstats' / 'memtrail.pstats'
    capfd.readouterr()
    run_gprof2dot('-f', 'pstats', '--list-functions=%*:main', profile)
    err = capfd.readouterr().err
    assert re.search(r'^memtrail:950:main\t\(\d+\)\t', err, re.MULTILINE)
    assert 'called:=' in err


def test_sampled_pstats(capfd, tmp_path):
    """There is a better format for Python's sampling profiler."""

    def get_stderr(stem):
        profile = TESTS_DIR / 'pstats' / (stem + '.pstats')
        try:
            gprof2dot.main(
                ['-f', 'pstats', '-o', str(tmp_path / 'out.dot'), str(profile)]
            )
        except SystemExit as ex:
            # pstats can't read it before Python 3.15.
            assert ex.code == gprof2dot.EXIT_UNSUPPORTED
        return capfd.readouterr().err

    assert '--collapsed' in get_stderr('sample-sampling3.15')
    assert get_stderr('sample-cprofile3.12') == ''


def test_perf_without_callchains(capfd, tmp_path):
    # Without `perf record -g`, each sample is a single line.
    profile = tmp_path / 'flat.perf'
    profile.write_text(
        'demo  1000 100.000001:     100000 cycles:  5555000010a0 work+0x10 (/tmp/demo)\n'
        'demo  1000 100.000002:     100000 cycles:  5555000010a4 work+0x14 (/tmp/demo)\n',
        encoding='UTF-8',
    )
    capfd.readouterr()
    with pytest.raises(SystemExit) as excinfo:
        gprof2dot.main(['-f', 'perf', '-o', str(tmp_path / 'flat.dot'), str(profile)])
    assert excinfo.value.code == 1
    err = capfd.readouterr().err
    assert 'error: unexpected perf script line' in err
    assert 'perf record -g' in err


def test_root_leaf_without_samples(capfd, tmp_path):
    # caller_a leads to dispatch, and dispatch to callee_b, but never in the
    # same sample.
    profile = TESTS_DIR / 'json' / 'dispatcher.json'
    args = ['-f', 'json', '-o', str(tmp_path / 'out.dot')]
    capfd.readouterr()
    with pytest.raises(SystemExit) as excinfo:
        gprof2dot.main([*args, '-z', 'caller_a', '-l', 'callee_b', str(profile)])
    assert excinfo.value.code == 1
    assert 'leaf node callee_b below root node caller_a' in capfd.readouterr().err


def test_stdin(monkeypatch, tmp_path):
    profile = TESTS_DIR / 'collapse' / 'synapse.collapse'
    expected = tmp_path / 'file.dot'
    run_gprof2dot('-f', 'collapse', '-o', expected, profile)
    actual = tmp_path / 'stdin.dot'
    with open(profile, encoding='utf-8-sig') as stdin:
        monkeypatch.setattr(sys, 'stdin', stdin)
        run_gprof2dot('-f', 'collapse', '-o', actual)
    assert actual.read_text(encoding='UTF-8') == expected.read_text(encoding='UTF-8')


def test_list_functions(capfd, tmp_path, force_refs):
    profile = TESTS_DIR / 'pstats' / 'memtrail.pstats'
    capfd.readouterr()
    for selector in ("+", "execfile", "*execfile", "*:execfile", "*parse", "*parse_*"):
        run_gprof2dot('-f', 'pstats', '--list-functions=' + selector, profile)
    actual = tmp_path / 'function-list.txt'
    actual.write_text(capfd.readouterr().err, encoding='UTF-8')
    check_reference(actual, TESTS_DIR / 'pstats' / 'function-list.orig.txt', force_refs)


# Functions sharing a name (foo in a.c and b.c) must be kept apart, both when
# selected by --root and when matched up by --compare.
DUPNAMES_DIR = TESTS_DIR / 'collapse'
DUPNAMES_CASES = [
    ('dupnames-root', ['--root=foo', DUPNAMES_DIR / 'dupnames.collapse']),
    (
        'dupnames-compare-root',
        [
            '--compare',
            '--root=foo',
            DUPNAMES_DIR / 'dupnames.collapse',
            DUPNAMES_DIR / 'dupnames2.collapse',
        ],
    ),
]


@pytest.mark.parametrize(
    'name,args', DUPNAMES_CASES, ids=[name for name, args in DUPNAMES_CASES]
)
def test_dupnames(name, args, tmp_path, force_refs):
    actual = tmp_path / (name + '.txt')
    run_gprof2dot('-f', 'collapse', '-e0', '-n0', '-o', actual, *args)
    check_reference(actual, DUPNAMES_DIR / (name + '.orig.txt'), force_refs)


@pytest.mark.parametrize(
    'args,message',
    [
        (['--path-callees'], '--path-callees requires --path'),
        (
            ['--path-callees', '-p', 'memtrail', '--compare'],
            '--path-callees does not apply to --compare',
        ),
    ],
    ids=['no-path', 'compare'],
)
def test_path_callees_errors(args, message, capsys):
    profile = TESTS_DIR / 'pstats' / 'memtrail.pstats'
    with pytest.raises(SystemExit):
        gprof2dot.main(['-f', 'pstats', *args, str(profile)])
    assert message in capsys.readouterr().err


JSON_PROFILES = sorted((TESTS_DIR / 'json').glob('*.json'))


@pytest.mark.parametrize(
    'profile', JSON_PROFILES, ids=[profile.stem for profile in JSON_PROFILES]
)
def test_json_schema(profile):
    # The JSON test inputs must conform to the documented schema.
    jsonschema = pytest.importorskip('jsonschema')
    schema = json.loads((TESTS_DIR.parent / 'schema.json').read_text(encoding='utf-8'))
    instance = json.loads(profile.read_text(encoding='utf-8-sig'))
    jsonschema.Draft7Validator(schema).validate(instance)
