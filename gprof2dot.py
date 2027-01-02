#!/usr/bin/env python3
#
# Copyright 2008-2023 Jose Fonseca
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
#

"""Generate a dot graph from the output of several profilers."""

__author__ = "Jose Fonseca et al"


import argparse
import codecs
import collections
import contextlib
import csv
import fnmatch
import functools
import hashlib
import io
import itertools
import json
import math
import os.path
import re
import sys
import textwrap
from typing import ClassVar

assert sys.version_info >= (3, 10)

# Exit status for input this Python can't read (the automake convention for a
# skipped test, which the test suite relies on).
EXIT_UNSUPPORTED = 77


########################################################################
# Model


MULTIPLICATION_SIGN = chr(0xD7)

# opacity of the callees kept outside --path by --path-callees
OUTSIDE_PATHS_ALPHA = 0.25

costFormat = None
fullPath = False


def times(x):
    return "%u%s" % (x, MULTIPLICATION_SIGN)


def percentage(p):
    return "%.02f%%" % (p * 100.0,)


def fmtcost(cost):
    if costFormat is not None:
        return costFormat % cost
    if abs(cost) >= 1e7:
        # Such as event counts.  Don't resort to exponents.
        return "%.0f" % cost
    return "%.7g" % cost


def add(a, b):
    return a + b


def fail(a, b):  # pragma: no cover
    assert False


# To enhance readability, labels are rounded to the number of decimal
# places corresponding to the tolerance value.
def round_difference(difference, tolerance):
    n = -math.floor(math.log10(tolerance))
    return round(difference, n)


def rescale_difference(x, min_val, max_val):
    if max_val <= min_val:
        # Every matched function differs by the same amount, so each one is
        # as different as it gets.
        return 1.0
    return min(max((x - min_val) / (max_val - min_val), 0.0), 1.0)


def min_max_difference(profile1, functions2, function_key):
    # Pair functions up the same way graphs_compare() does, by name (and by
    # module for duplicate names): ids are not stable between profiles, so
    # pairing by id order compares unrelated functions whenever the order in
    # which they were found differs.
    differences = []
    for function1 in profile1.functions.values():
        function2 = functions2.get(function_key(function1))
        if function2 is None:
            continue
        if TOTAL_COST_RATIO not in function1.events:
            continue
        if TOTAL_COST_RATIO not in function2.events:
            continue
        differences.append(
            abs(function1[TOTAL_COST_RATIO] - function2[TOTAL_COST_RATIO]) * 100
        )

    if not differences:
        return 0.0, 0.0
    return min(differences), max(differences)


tol = 2**-23


def ratio(numerator, denominator):
    try:
        ratio = float(numerator) / float(denominator)
    except ZeroDivisionError:
        # 0/0 is undefined, but 1.0 yields more useful results
        return 1.0
    if ratio < 0.0:
        if ratio < -tol:  # pragma: no cover
            sys.stderr.write(
                'warning: negative ratio (%s/%s)\n' % (numerator, denominator)
            )
        return 0.0
    if ratio > 1.0:
        if ratio > 1.0 + tol:  # pragma: no cover
            sys.stderr.write(
                'warning: ratio greater than one (%s/%s)\n' % (numerator, denominator)
            )
        return 1.0
    return ratio


class UndefinedEvent(Exception):
    """Raised when attempting to get an event which is undefined."""

    def __init__(self, event):
        Exception.__init__(self)
        self.event = event

    def __str__(self):  # pragma: no cover
        return 'unspecified event %s' % self.event.name


class Event:
    """Describe a kind of event, and its basic operations."""

    def __init__(self, name, null, aggregator, formatter=str):
        self.name = name
        self._null = null
        self._aggregator = aggregator
        self._formatter = formatter

    def __repr__(self):
        return self.name

    def null(self):
        return self._null

    def aggregate(self, val1, val2):
        """Aggregate two event values."""
        assert val1 is not None
        assert val2 is not None
        return self._aggregator(val1, val2)

    def format(self, val):
        """Format an event value."""
        assert val is not None
        return self._formatter(val)


CALLS = Event("Calls", 0, add, times)

# Whatever the profile measures: time, samples, cache misses, bytes, ...  There is
# just one kind of cost in a profile.
#
# The cost of a function is what it costs by itself, and the total cost is what it
# costs together with everything it calls.  With sampled backtraces the latter is
# the cost of the backtraces where the function is, or where the call is.  This is
# the straightforward method described in Mike Dunlavey's answer to
# stackoverflow.com/questions/1777556/alternatives-to-gprof, item 4 (the myth
# "that recursion is a tricky confusing issue"), last edited 2012-08-30.
COST = Event("Cost", 0, add, lambda x: '(' + fmtcost(x) + ')')
COST_RATIO = Event("Cost ratio", 0.0, add, lambda x: '(' + percentage(x) + ')')
TOTAL_COST = Event("Total cost", 0, fail, fmtcost)
TOTAL_COST_RATIO = Event("Total cost ratio", 0.0, fail, percentage)

# How much cost goes through a call, counting it as many times as the call repeats
# in the stack.
FLOW = Event("Flow", 0, add, fmtcost)

labels = {
    'self-cost': COST,
    'self-cost-percentage': COST_RATIO,
    'total-cost': TOTAL_COST,
    'total-cost-percentage': TOTAL_COST_RATIO,
}
defaultLabelNames = ['total-cost-percentage', 'self-cost-percentage']
# Former names, accepted for compatibility.
oldLabelNames = {name.replace('cost', 'time'): name for name in labels}

# Whether to leave incomplete backtraces as they are.
rawStacks = False


class Object:
    """Base class for all objects in profile which can store events."""

    def __init__(self):
        self.events = {}

    def __contains__(self, event):
        return event in self.events

    def __getitem__(self, event):
        try:
            return self.events[event]
        except KeyError:
            raise UndefinedEvent(event)

    def __setitem__(self, event, value):
        if value is None:
            if event in self.events:
                del self.events[event]
        else:
            self.events[event] = value


class Call(Object):
    """A call between functions.

    There should be at most one call object for every pair of functions.
    """

    def __init__(self, callee_id):
        Object.__init__(self)
        self.callee_id = callee_id
        self.weight = None


class Function(Object):
    """A function."""

    def __init__(self, id, name):
        Object.__init__(self)
        self.id = id
        self.name = name
        self.module = None
        self.process = None
        self.calls = {}
        self.called = None
        self.weight = None
        self.filename = None
        self.outside_paths = False

    def add_call(self, call):
        if call.callee_id in self.calls:  # pragma: no cover
            sys.stderr.write(
                'warning: overwriting call from function %s to %s\n'
                % (str(self.id), str(call.callee_id))
            )
        self.calls[call.callee_id] = call

    _parenthesis_re = re.compile(r'\([^()]*\)')
    _angles_re = re.compile(r'<[^<>]*>')
    _const_re = re.compile(r'\s+const$')

    def stripped_name(self):
        """Remove extraneous information from C++ demangled function names."""

        name = self.name

        # Strip function parameters from name by recursively removing paired parenthesis
        while True:
            name, n = self._parenthesis_re.subn('', name)
            if not n:
                break

        # Strip const qualifier
        name = self._const_re.sub('', name)

        # Strip template parameters from name by recursively removing paired angles
        while True:
            name, n = self._angles_re.subn('', name)
            if not n:
                break

        return name

    # TODO: write utility functions

    def dump(self, sep1=",\n\t", sep2=":=", sep3="\n"):
        """Returns as a string all information available in this Function object
        separators sep1:between entries
                   sep2:between attribute name and value,
                   sep3: inserted at end
        """
        return (
            sep1.join(
                sep2.join([k, str(v)]) for (k, v) in sorted(self.__dict__.items())
            )
            + sep3
        )


class Profile(Object):
    """The whole profile."""

    def __init__(self):
        Object.__init__(self)
        self.functions = {}
        # Sampled backtraces: tuple of function ids, innermost first -> weight.
        # Empty for the formats that only have figures per function and call.
        self.stacks = {}
        # The same, but of all threads even when only some of them are selected.
        self.all_stacks = self.stacks
        self.thread_stacks = {}
        # Selected threads, or None for all.
        self.selected_threads = None

    def add_function(self, function):
        if function.id in self.functions:  # pragma: no cover
            sys.stderr.write(
                'warning: overwriting function %s (id %s)\n'
                % (function.name, str(function.id))
            )
        self.functions[function.id] = function

    # Take the place of the thread when the profiler tells whether backtraces are
    # complete.
    _COMPLETE = object()
    _INCOMPLETE = object()

    def add_stack(self, functions, weight, thread=None, complete=None):
        """Add a sampled backtrace, given its functions, innermost first.

        The thread is anything that identifies it, or None when unknown.  It only
        helps to find the incomplete backtraces, so it doesn't matter when the
        profiler tells which ones are, through complete.
        """
        if complete is not None:
            thread = self._COMPLETE if complete else self._INCOMPLETE
        stack = tuple(function.id for function in functions)
        self.all_stacks[stack] = self.all_stacks.get(stack, 0) + weight
        stacks = self.thread_stacks.setdefault(thread, {})
        stacks[stack] = stacks.get(stack, 0) + weight

    def select_threads(self, threads):
        """Keep only the cost of these threads.

        To be called between add_stack() and derive_from_stacks().  The backtraces
        of the other threads only help to complete the ones of these.
        """
        self.selected_threads = set(threads)
        self.stacks = collections.Counter()
        for thread in threads:
            self.stacks.update(self.thread_stacks[thread])

    def derive_from_stacks(self, complete=False):
        """Compute the calls, and all the figures, from the backtraces.

        Pass complete=True when the profiler never misses the outermost callers.
        """

        self[COST] = 0
        for function in self.functions.values():
            function[COST] = 0
        for stack, weight in self.stacks.items():
            self[COST] += weight
            self.functions[stack[0]][COST] += weight
        self.ratio(COST_RATIO, COST)

        if not rawStacks and not complete:
            self._extend_stacks()
        if self.selected_threads is not None:
            self._drop_unused_functions()
        self._total_from_stacks()

    def _drop_unused_functions(self):
        """Drop the functions that aren't in any backtrace."""
        used = set(itertools.chain.from_iterable(self.stacks))
        self.functions = {
            function_id: function
            for function_id, function in self.functions.items()
            if function_id in used
        }

    # A function that starts a thread may be called as well, but not more often than
    # this.  It matters when nothing tells the threads apart.
    _MAX_CALLED_SHARE = 0.05
    # Share of the cost which a function may miss among its calls, when choosing
    # where a thread starts.
    _ROOT_MARGIN = 0.001
    # How many frames must match to tell the caller of an incomplete backtrace, at
    # most.
    _MAX_CONTEXT = 4
    # Fewer frames are matched when less than this share of the cost does.
    _MIN_CONTEXT_SHARE = 0.005
    # Backtraces are split between callers in parts of this share of the cost, at
    # most.
    _MAX_PART_SHARE = 0.001
    # Callers added to a backtrace before heading straight to the outermost
    # function.
    _MAX_EXTENSION = 256

    def _extend_stacks(self):
        """Add the missing callers to the incomplete backtraces.

        Profilers may record only so many frames, or fail to unwind the stack.
        Either way the outermost callers are missing, and would get less cost
        than they should.

        All the backtraces of a thread should have the same outermost function, so
        one is deemed incomplete when other backtraces of its thread show a caller
        for its outermost function.  What other threads show doesn't matter:
        clone() starts every thread, but is also called by whoever creates them.

        Callers are added one at a time, sharing the weight in the same proportion
        as in the backtraces, of any thread, with the same last few frames.  Those
        include incomplete ones: the complete ones alone are biased towards short
        backtraces.
        """

        stacks = {
            stack: weight for stack, weight in self.all_stacks.items() if weight > 0
        }

        called = collections.defaultdict(dict)
        for stack in stacks:
            for callee_id, caller_id in itertools.pairwise(stack):
                called[caller_id][callee_id] = True

        thread_roots = self._find_roots()
        all_roots = tuple(dict.fromkeys(itertools.chain(*thread_roots.values())))

        # Find the next caller in the shortest way to one of the roots.
        # Functions that don't lead there, as when the outermost function is
        # recursive, are left out.
        @functools.cache
        def find_next_callers(roots):
            next_caller = {root_id: None for root_id in roots}
            queue = collections.deque(roots)
            while queue:
                caller_id = queue.popleft()
                for callee_id in called[caller_id]:
                    if callee_id not in next_caller:
                        next_caller[callee_id] = caller_id
                        queue.append(callee_id)
            return next_caller

        # The incomplete backtraces, together with the next callers, and the others.
        incomplete = []
        extended = collections.Counter()
        for thread, thread_stacks in self.thread_stacks.items():
            if (
                self.selected_threads is not None
                and thread not in self.selected_threads
            ):
                continue
            next_caller = find_next_callers(thread_roots[thread] or all_roots)
            if thread is self._COMPLETE:
                next_caller = {}
            for stack, weight in thread_stacks.items():
                if weight > 0 and next_caller.get(stack[-1]) is not None:
                    incomplete.append((stack, weight, next_caller))
                else:
                    extended[stack] += weight
        if not incomplete:
            return

        total = sum(stacks.values())
        selected_total = sum(weight for weight in self.stacks.values() if weight > 0)
        sys.stderr.write(
            'note: %s of the cost has incomplete call stacks, which were extended using the others (use --raw-stacks to leave them as they are)\n'
            % percentage(sum(weight for _, weight, _ in incomplete) / selected_total)
        )

        # Weight of each caller, for every sequence of up to _MAX_CONTEXT frames.
        contexts = collections.defaultdict(collections.Counter)
        for stack, weight in stacks.items():
            for pos in range(1, len(stack)):
                for start in range(max(pos - self._MAX_CONTEXT, 0), pos):
                    contexts[stack[start:pos]][stack[pos]] += weight
        # None stands for the end, where threads start.  It matters when the
        # function where they start is recursive.
        for thread, thread_stacks in self.thread_stacks.items():
            for stack, weight in thread_stacks.items():
                if weight > 0 and stack[-1] in thread_roots[thread]:
                    for start in range(
                        max(len(stack) - self._MAX_CONTEXT, 0), len(stack)
                    ):
                        contexts[stack[start:]][None] += weight
        context_totals = {
            context: sum(weights.values()) for context, weights in contexts.items()
        }
        # Weight handed out so far to each caller.
        given = collections.defaultdict(collections.Counter)
        given_totals = collections.Counter()

        def choose_caller(stack, weight):
            frames = tuple(stack[-self._MAX_CONTEXT :])
            for start in range(len(frames)):
                context = frames[start:]
                context_total = context_totals.get(context, 0)
                # Two frames are enough, no matter how few samples match them.
                min_total = self._MIN_CONTEXT_SHARE * total if len(context) > 2 else 0
                if context_total > min_total:
                    break
            # Choose the caller that lags its share the most.  This gives the
            # right proportions without resorting to random numbers.
            given_totals[context] += weight
            scale = given_totals[context] / context_total
            weights = contexts[context]
            context_given = given[context]
            caller_id = max(
                weights, key=lambda id: weights[id] * scale - context_given[id]
            )
            context_given[caller_id] += weight
            return caller_id

        max_len = max(self._MAX_EXTENSION, 2 * max(map(len, stacks)))

        for stack, weight, next_caller in incomplete:
            for part in self._split_weight(
                weight, self._MAX_PART_SHARE * selected_total
            ):
                part_stack = list(stack)
                while True:
                    caller_id = next_caller[part_stack[-1]]
                    if len(part_stack) < len(stack) + max_len:
                        chosen_id = choose_caller(part_stack, part)
                        # Don't leave the way to the roots.
                        if chosen_id in next_caller:
                            caller_id = chosen_id
                    if caller_id is None:
                        break
                    part_stack.append(caller_id)
                extended[tuple(part_stack)] += part
        self.stacks = extended

    def _find_roots(self):
        """Find the functions where the threads start."""
        outermost = collections.Counter()
        called = collections.Counter()
        candidates = {}
        for thread, stacks in self.thread_stacks.items():
            thread_called = set()
            for stack, weight in stacks.items():
                outermost[stack[-1]] += weight
                # Recursive calls don't count.
                callees = set(stack) - {stack[-1]}
                thread_called |= callees
                for function_id in callees:
                    called[function_id] += weight
            candidates[thread] = {stack[-1]: True for stack in stacks}
            if thread not in (None, self._COMPLETE):
                for function_id in thread_called:
                    candidates[thread].pop(function_id, None)

        total = sum(outermost.values())

        # Functions rarely seen may be called too.
        margin = self._ROOT_MARGIN * total

        roots = {}
        for thread, function_ids in candidates.items():
            function_ids = [id for id in function_ids if outermost[id] > 0]
            if thread is self._COMPLETE:
                max_share = math.inf
            elif thread is self._INCOMPLETE:
                function_ids = []
            elif thread is None:
                # There may be several threads.
                max_share = self._MAX_CALLED_SHARE
            else:
                # The samples of a thread may be too few to show that a function
                # is called, so look at all threads to choose the best ones.  Don't
                # rule out all of them, though: creating threads may take more
                # samples than what they do.
                max_share = min(
                    [(called[id] + margin) / outermost[id] for id in function_ids],
                    default=0,
                )
            roots[thread] = tuple(
                id for id in function_ids if called[id] <= max_share * outermost[id]
            )
        return roots

    @staticmethod
    def _split_weight(weight, max_part):
        """Split in parts no larger than max_part, or than 1 for integers, so
        that sample counts stay whole."""
        count = math.ceil(weight / max_part)
        if isinstance(weight, int):
            count = min(count, weight)
            part, remainder = divmod(weight, count)
            return [part + 1] * remainder + [part] * (count - remainder)
        return [weight / count] * count

    def select_stacks(self, roots, leafs):
        """Keep only the backtraces with one of the root functions, and/or with
        one of the leaf functions below, without the callers of the root nor the
        callees of the leaf.

        The ratios are still relative to the whole cost.
        """

        stacks = collections.Counter()
        costs = collections.Counter()
        for stack, weight in self.stacks.items():
            if roots:
                matches = [pos for pos, id in enumerate(stack) if id in roots]
                if not matches:
                    continue
                stack = stack[: matches[-1] + 1]
            self_id = stack[0]
            if leafs:
                matches = [pos for pos, id in enumerate(stack) if id in leafs]
                if not matches:
                    continue
                stack = stack[matches[0] :]
            stacks[stack] += weight
            # The function that was running may be among the dropped callees.  Count
            # it if it's still shown, i.e., when it's also one of the callers of the
            # leaf, as self cost is all that a function costs by itself.
            if self_id in stack:
                costs[self_id] += weight
        self.stacks = stacks

        # Start over, but for the whole cost.
        self._drop_unused_functions()
        for function in self.functions.values():
            function.events = {COST: costs[function.id]}
            function.calls = {}
        self.events = {COST: self[COST]}
        self.ratio(COST_RATIO, COST)
        self._total_from_stacks()

    def _total_from_stacks(self):
        """Count the backtraces where each function, and each call, appears.

        A backtrace counts only once, no matter how many times the function or
        the call repeats in it, so recursion needs no special care.
        """

        self[TOTAL_COST] = self[COST]
        for function in self.functions.values():
            function[TOTAL_COST] = 0
        for stack, weight in self.stacks.items():
            for function_id in set(stack):
                self.functions[function_id][TOTAL_COST] += weight
            for callee_id, caller_id in set(itertools.pairwise(stack)):
                call = self._get_call(caller_id, callee_id, TOTAL_COST)
                call[TOTAL_COST] += weight
        self.ratio(TOTAL_COST_RATIO, TOTAL_COST)

    # Weights below this share of the total are round-off errors.
    _FLOW_TOLERANCE = 1e-9
    # Callers in a backtrace before heading straight out of a recursion.
    _MAX_FLOW_STACK = 512

    def derive_from_flows(self, flows):
        """Compute the total costs from how much cost goes through each call.

        flows has the weight of every caller for each function: how much of the
        cost was incurred with that call on the stack, counting it as many times as
        it repeats in the stack.

        Without recursion the total costs are just the sums of the flows.  In a
        recursion, find backtraces that have the same flows, and count each of
        these once.  There are many such sets of backtraces, so don't keep them:
        they are good for the figures of a function, or of a call, but don't tell
        which callers lead to which callees.
        """

        self[TOTAL_COST] = self[COST]
        tolerance = self._FLOW_TOLERANCE * self[COST]

        # Whatever comes into a function, and what doesn't go to its callers, which
        # is because threads start there.
        through = {id: function[COST] for id, function in self.functions.items()}
        started = dict(through)
        for function in self.functions.values():
            for call in function.calls.values():
                if call.callee_id != function.id:
                    # Calls that never happened have no flow.
                    call[TOTAL_COST] = TOTAL_COST.null()
        for callee_id, callers in flows.items():
            for caller_id, weight in callers.items():
                if caller_id != callee_id:
                    through[caller_id] += weight
                    started[caller_id] += weight
                    started[callee_id] -= weight
                    call = self.functions[caller_id].calls[callee_id]
                    call[TOTAL_COST] = min(weight, self[COST])
        for function in self.functions.values():
            # The figures of the profiler don't always add up.
            function[TOTAL_COST] = min(through[function.id], self[COST])

        for members in self._find_recursions():
            # What comes from outside the recursion, or is spent in its functions,
            # and where it can go.  None stands for anywhere outside.
            entered = {id: self.functions[id][COST] for id in members}
            remaining = {id: collections.Counter() for id in members}
            for callee_id, callers in flows.items():
                for caller_id, weight in callers.items():
                    if caller_id == callee_id or weight <= tolerance:
                        continue
                    if callee_id not in members:
                        if caller_id in members:
                            entered[caller_id] += weight
                    elif caller_id in members:
                        remaining[callee_id][caller_id] = weight
                    else:
                        remaining[callee_id][None] += weight
            for function_id in members:
                if started[function_id] > tolerance:
                    remaining[function_id][None] += started[function_id]

            for function_id in members:
                function = self.functions[function_id]
                function[TOTAL_COST] = TOTAL_COST.null()
                for call in function.calls.values():
                    if call.callee_id in members and call.callee_id != function_id:
                        call[TOTAL_COST] = TOTAL_COST.null()
            for stack, weight in self._split_flows(
                entered, remaining, tolerance, self._MAX_PART_SHARE * self[COST]
            ):
                for function_id in set(stack):
                    self.functions[function_id][TOTAL_COST] += weight
                for callee_id, caller_id in set(itertools.pairwise(stack)):
                    self.functions[caller_id].calls[callee_id][TOTAL_COST] += weight

        self.ratio(TOTAL_COST_RATIO, TOTAL_COST)

    def _find_recursions(self):
        """Find the sets of functions that call each other, directly or not.

        That's Kosaraju's strongly connected components algorithm.
        """

        callers = collections.defaultdict(list)
        for function in self.functions.values():
            for callee_id in function.calls:
                callers[callee_id].append(function.id)
        recursions = []
        visited = set()
        for function_id in reversed(self._callees_first()):
            if function_id in visited:
                continue
            visited.add(function_id)
            members = {function_id: True}
            queue = collections.deque(members)
            while queue:
                for caller_id in callers[queue.popleft()]:
                    if caller_id not in visited:
                        visited.add(caller_id)
                        members[caller_id] = True
                        queue.append(caller_id)
            if len(members) > 1:
                recursions.append(members)
        return recursions

    def estimate_flows(self):
        """Estimate how much cost goes through each call, for derive_from_flows(),
        from the cost of each function alone and the number of calls.

        As gprof does, assume that the cost of a function is the same for all
        calls, so it goes to its callers in proportion to their calls.

        See also:
        - http://citeseer.ist.psu.edu/graham82gprof.html
        """

        callers = {function_id: {} for function_id in self.functions}
        for function in self.functions.values():
            for call in function.calls.values():
                if call.callee_id != function.id and call[CALLS] > 0:
                    callers[call.callee_id][function.id] = call[CALLS]
        for function in self.functions.values():
            for call in function.calls.values():
                # Never called, as far as the profiler knows.
                if call.callee_id != function.id and not callers[call.callee_id]:
                    callers[call.callee_id][function.id] = 1

        # Share of each caller.  None stands for where threads start.
        shares = {}
        for callee_id, counts in callers.items():
            total = sum(counts.values())
            shares[callee_id] = {id: count / total for id, count in counts.items()}
        for callers in shares.values():
            if not callers:
                callers[None] = 1.0

        through, starts = self._solve_shares(shares)
        if starts:
            # Nothing else calls these recursions, so the cost went round until
            # reaching an arbitrary function.  The one it goes through the most is
            # the most likely to be where they start.
            for function_id in starts:
                members = {function_id: True}
                queue = collections.deque(members)
                while queue:
                    for caller_id in shares[queue.popleft()]:
                        if caller_id not in members:
                            members[caller_id] = True
                            queue.append(caller_id)
                start_id = max(members, key=lambda id: through[id])
                shares[start_id] = {None: 1.0}
            through, _ = self._solve_shares(shares)

        return {
            callee_id: {
                caller_id: through[callee_id] * share
                for caller_id, share in callers.items()
                if caller_id is not None
            }
            for callee_id, callers in shares.items()
        }

    def _solve_shares(self, shares):
        """Compute how much cost goes through each function, given the share of
        each of its callers.

        That's its own cost, plus its share of the cost that goes through each of
        its callees.  Solve these equations by eliminating one function at a time.
        Going through the callees first there is little to do, but for recursion.

        Also return the functions chosen as the start of the recursions that
        nothing else calls.
        """

        through = {id: function[COST] for id, function in self.functions.items()}
        pending = {id: dict(callers) for id, callers in shares.items()}
        callees = collections.defaultdict(dict)
        for callee_id, callers in shares.items():
            for caller_id in callers:
                callees[caller_id][callee_id] = True
        starts = []
        eliminated = {}
        for function_id in self._callees_first():
            callers = pending.pop(function_id)
            # Whatever comes back to this function leaves it again.
            callers.pop(function_id, None)
            total = sum(callers.values())
            if not total:
                starts.append(function_id)
                for _, terms in eliminated.values():
                    terms.pop(function_id, None)
                callers = {None: 1.0}
                total = 1.0
            callers = {id: share / total for id, share in callers.items()}
            terms = {}
            for callee_id in callees[function_id]:
                if callee_id not in pending:
                    continue
                # Let the callee call this function's callers directly.
                callee_callers = pending[callee_id]
                share = terms[callee_id] = callee_callers.pop(function_id)
                for caller_id, caller_share in callers.items():
                    callee_callers[caller_id] = (
                        callee_callers.get(caller_id, 0.0) + share * caller_share
                    )
                    callees[caller_id][callee_id] = True
            for caller_id, share in callers.items():
                if caller_id is not None:
                    through[caller_id] += through[function_id] * share
            eliminated[function_id] = total, terms
        for function_id, (total, terms) in reversed(eliminated.items()):
            for callee_id, share in terms.items():
                through[function_id] += through[callee_id] * share
            through[function_id] /= total
        return through, starts

    def _callees_first(self):
        """List the functions, each after those it calls, except for recursion."""
        order = []
        visited = set()
        for root_id in self.functions:
            if root_id in visited:
                continue
            visited.add(root_id)
            stack = [(root_id, iter(self.functions[root_id].calls))]
            while stack:
                function_id, callee_ids = stack[-1]
                for callee_id in callee_ids:
                    if callee_id not in visited:
                        visited.add(callee_id)
                        stack.append((callee_id, iter(self.functions[callee_id].calls)))
                        break
                else:
                    stack.pop()
                    order.append(function_id)
        return order

    def _split_flows(self, entered, remaining, tolerance, max_part):
        """Split the flows of a recursion in backtraces.

        entered has the weight that comes into each function, and remaining the
        weight that each of its callers takes, which is used up.  No backtrace gets
        more weight than max_part, as otherwise it could all go to the few callers
        that can take it, and leave the others out.
        """

        def find_ways_out():
            """Find the next caller in the shortest way out, and its length."""
            callees = collections.defaultdict(list)
            for callee_id, callers in remaining.items():
                for caller_id in callers:
                    callees[caller_id].append(callee_id)
            next_caller = {}
            distance = {None: 0}
            queue = collections.deque([None])
            while queue:
                caller_id = queue.popleft()
                for callee_id in callees[caller_id]:
                    if callee_id not in next_caller:
                        next_caller[callee_id] = caller_id
                        distance[callee_id] = distance[caller_id] + 1
                        queue.append(callee_id)
            return next_caller, distance

        initial_next_caller, distance = find_ways_out()
        next_caller = initial_next_caller

        def choose_caller(callee_id, weight, used):
            """Choose the next caller of a backtrace, given its weight, and how
            many times it already went through each call."""
            best = None
            for caller_id, flow in remaining[callee_id].items():
                count = used[callee_id, caller_id]
                # Prefer the callers that can take all the weight.  Of these, don't
                # repeat any without need, and go through recursive calls before
                # leaving them, or nothing would be left to take them later.
                key = (
                    min(weight, flow / (count + 1)),
                    -count,
                    distance.get(caller_id, 0),
                )
                if best is None or key > best[0]:
                    best = key, caller_id
            return best[1]

        for function_id in sorted(entered, key=lambda id: -entered[id]):
            unassigned = entered[function_id]
            while unassigned > tolerance:
                stack = [function_id]
                used = collections.Counter()
                weight = min(unassigned, max_part)
                while True:
                    callee_id = stack[-1]
                    callers = remaining[callee_id]
                    if callers and len(stack) < self._MAX_FLOW_STACK:
                        caller_id = choose_caller(callee_id, weight, used)
                    else:
                        # Recursions may be very deep, so leave.
                        if callers and next_caller.get(callee_id) not in callers:
                            # Something in the way was used up.
                            next_caller, _ = find_ways_out()
                        # The figures don't always add up, so there may be none.
                        caller_id = next_caller.get(
                            callee_id, initial_next_caller.get(callee_id)
                        )
                    used[callee_id, caller_id] += 1
                    if caller_id in callers:
                        weight = min(
                            weight, callers[caller_id] / used[callee_id, caller_id]
                        )
                    if caller_id is None:
                        break
                    stack.append(caller_id)
                for (callee_id, caller_id), count in used.items():
                    callers = remaining[callee_id]
                    if caller_id in callers:
                        callers[caller_id] -= count * weight
                        if callers[caller_id] <= tolerance:
                            del callers[caller_id]
                yield stack, weight
                unassigned -= weight

    def _get_call(self, caller_id, callee_id, event):
        """Get the call between two functions, adding it when missing."""
        caller = self.functions[caller_id]
        try:
            return caller.calls[callee_id]
        except KeyError:
            call = Call(callee_id)
            call[event] = event.null()
            caller.add_call(call)
            return call

    def validate(self):
        """Validate the edges."""

        for function in self.functions.values():
            for callee_id in list(function.calls.keys()):
                assert function.calls[callee_id].callee_id == callee_id
                if callee_id not in self.functions:  # pragma: no cover
                    sys.stderr.write(
                        'warning: call to undefined function %s from function %s\n'
                        % (str(callee_id), function.name)
                    )
                    del function.calls[callee_id]

    def prune_root(self, roots, depth=-1):
        visited = set()
        frontier = {(root_node, depth) for root_node in roots}
        while len(frontier) > 0:
            node, node_depth = frontier.pop()
            visited.add(node)
            if node_depth == 0:
                continue
            f = self.functions[node]
            newNodes = set(f.calls.keys()) - visited
            frontier = frontier.union(
                {(new_node, node_depth - 1) for new_node in newNodes}
            )
        subtreeFunctions = {}
        for n in visited:
            f = self.functions[n]
            newCalls = {}
            for c in f.calls:
                if c in visited:
                    newCalls[c] = f.calls[c]
            f.calls = newCalls
            subtreeFunctions[n] = f
        self.functions = subtreeFunctions

    def prune_leaf(self, leafs, depth=-1):
        edgesUp = collections.defaultdict(set)
        for f in self.functions:
            for n in self.functions[f].calls:
                edgesUp[n].add(f)
        # build the tree up
        visited = set()
        frontier = {(leaf_node, depth) for leaf_node in leafs}
        while len(frontier) > 0:
            node, node_depth = frontier.pop()
            visited.add(node)
            if node_depth == 0:
                continue
            newNodes = edgesUp[node] - visited
            frontier = frontier.union(
                {(new_node, node_depth - 1) for new_node in newNodes}
            )
        downTree = set(self.functions.keys())
        upTree = visited
        path = downTree.intersection(upTree)
        pathFunctions = {}
        for n in path:
            f = self.functions[n]
            newCalls = {}
            for c in f.calls:
                if c in path:
                    newCalls[c] = f.calls[c]
            f.calls = newCalls
            pathFunctions[n] = f
        self.functions = pathFunctions

    def getFunctionIds(self, funcName):
        return [
            function_id
            for function_id, function in self.functions.items()
            if fnmatch.fnmatch(function.name, funcName)
        ]

    def printFunctionIds(self, selector=None, file=None):
        """Print to file function entries selected by fnmatch.fnmatch like in
        method getFunctionIds, with following extensions:
         - selector starts with "%": dump all information available
         - selector is '+' or '-': select all function entries
        """
        if file is None:
            file = sys.stderr
        if selector is None or selector in ("+", "*"):
            v = ",\n".join(
                "%s:\t%s" % (kf, self.functions[kf].name) for kf in self.functions
            )
        else:
            if selector[0] == "%":
                selector = selector[1:]
                function_info = {
                    k: v
                    for (k, v) in self.functions.items()
                    if fnmatch.fnmatch(v.name, selector)
                }
                v = ",\n".join(
                    f"{v.name}\t({k})\t({type(v)})::\n\t{v.dump()}"
                    for (k, v) in function_info.items()
                )

            else:
                function_names = (v.name for v in self.functions.values())
                v = ",\n".join(nm for nm in fnmatch.filter(function_names, selector))

        file.write(v + "\n")
        file.flush()

    def ratio(self, outevent, inevent):
        assert outevent not in self
        assert inevent in self
        for function in self.functions.values():
            assert outevent not in function
            assert inevent in function
            function[outevent] = ratio(function[inevent], self[inevent])
            for call in function.calls.values():
                assert outevent not in call
                if inevent in call:
                    call[outevent] = ratio(call[inevent], self[inevent])
        self[outevent] = 1.0

    def prune(
        self,
        node_thres,
        edge_thres,
        paths,
        color_nodes_by_selfcost,
        keep_path_callees=False,
    ):
        """Prune the profile

        With paths, keep_path_callees keeps the direct callees of the
        functions kept, marked as outside the paths, instead of dropping
        them; one level only: the callees of these callees are not kept.
        """

        # compute the prune ratios
        for function in self.functions.values():
            function.weight = function[TOTAL_COST_RATIO]

            for call in function.calls.values():
                callee = self.functions[call.callee_id]

                if TOTAL_COST_RATIO in call:
                    # handle exact cases first
                    call.weight = call[TOTAL_COST_RATIO]
                else:
                    # make a safe estimate
                    call.weight = min(
                        function[TOTAL_COST_RATIO], callee[TOTAL_COST_RATIO]
                    )

        # prune the nodes
        for function_id in list(self.functions.keys()):
            function = self.functions[function_id]
            if function.weight is not None and function.weight < node_thres:
                del self.functions[function_id]

        # prune file paths, ignoring the case, as a profile from Windows can have both
        # C:\ and c:\
        paths = [path.lower() for path in paths or ()]
        outside = []
        for function_id in list(self.functions.keys()):
            function = self.functions[function_id]
            if paths and (
                (
                    function.filename
                    and not any(
                        function.filename.lower().startswith(path) for path in paths
                    )
                )
                or (
                    function.module
                    and not any(path in function.module.lower() for path in paths)
                )
            ):
                outside.append(function_id)
        if keep_path_callees:
            # keep the direct callees of the functions kept, through calls
            # above the edge threshold, and mark them
            dropped = set(outside)
            kept_callees = set()
            for function_id, function in self.functions.items():
                if function_id not in dropped:
                    for callee_id, call in function.calls.items():
                        if callee_id in dropped and (
                            call.weight is None or call.weight >= edge_thres
                        ):
                            kept_callees.add(callee_id)
            for function_id in kept_callees:
                self.functions[function_id].outside_paths = True
            outside = [
                function_id
                for function_id in outside
                if function_id not in kept_callees
            ]
        for function_id in outside:
            del self.functions[function_id]

        # prune the edges
        for function in self.functions.values():
            for callee_id in list(function.calls.keys()):
                call = function.calls[callee_id]
                if (
                    callee_id not in self.functions
                    or call.weight is not None
                    and call.weight < edge_thres
                ):
                    del function.calls[callee_id]

        if color_nodes_by_selfcost:
            # There may be no functions, or, with --leaf, none with self cost.
            max_ratio = (
                max(
                    (function[COST_RATIO] for function in self.functions.values()),
                    default=0.0,
                )
                or 1.0
            )

            # apply rescaled weights for coloring
            for function in self.functions.values():
                function.weight = function[COST_RATIO] / max_ratio


########################################################################
# Parsers


class Struct:
    """Masquerade a dictionary with a structure-like behavior."""

    def __init__(self, attrs=None):
        if attrs is None:
            attrs = {}
        self.__dict__['_attrs'] = attrs

    def __getattr__(self, name):
        try:
            return self._attrs[name]
        except KeyError:  # pragma: no cover
            raise AttributeError(name)

    def __setattr__(self, name, value):
        self._attrs[name] = value


class ParseError(Exception):  # pragma: no cover
    """Raised when parsing to signal mismatches."""

    def __init__(self, msg, line):
        Exception.__init__(self)
        self.msg = msg
        # TODO: store more source line information
        self.line = line

    def __str__(self):
        return '%s: %r' % (self.msg, self.line)


class Parser:
    """Parser interface."""

    stdinInput = True
    multipleInput = False

    # Name of the cost, for the formats that always have the same one.
    onlyCost: ClassVar[str | None] = None

    # Name of the cost to read, 'help' to list them, or None for the first one.
    cost = None

    # Whether the format may tell the threads apart.
    hasThreads = False

    # Glob pattern for the id or the name of the threads to read, 'help' to list
    # them, or None for all.
    thread = None

    def __init__(self):
        # Names of the costs in the profile, and whether they are worth mentioning.
        self.costs = {}
        # Id and name, or None, of the threads given to Profile.add_stack().
        self.threads = {}
        if self.onlyCost is not None:
            self.costs[self.onlyCost] = True

    def select_cost(self, name, mention=True):
        """Add one of the costs in the profile, and return whether to read it."""
        self.costs.setdefault(name, mention)
        return name == self.get_cost()

    def get_cost(self):
        """Return the name of the cost to read."""
        return self.cost or next(iter(self.costs), None)

    def check_costs(self):
        """List the costs when asked to, or check that the chosen one was found.

        To be called once all of them are known.
        """
        first, *others = self.costs or [None]
        if self.cost == 'help':
            for name in self.costs:
                print(name + ' (default)' if name == first else name)
            sys.exit(0)
        if self.cost is None:
            others = [name for name in others if self.costs[name]]
            if others:
                sys.stderr.write(
                    'note: using the first cost, %s; use --cost to choose another: %s\n'
                    % (first, ', '.join(others))
                )
        elif self.cost not in self.costs:
            sys.stderr.write(
                'error: no cost named %s; the profile has: %s\n'
                % (self.cost, ', '.join(self.costs) or 'none')
            )
            sys.exit(1)

    def select_threads(self, profile):
        """List the threads when asked to, or select the chosen ones.

        To be called once all the backtraces were added to the profile, as the
        threads may change name.
        """
        if self.thread is None:
            return
        if not self.threads:
            sys.stderr.write("error: the profile doesn't tell the threads apart\n")
            sys.exit(1)
        if self.thread == 'help':
            self._list_threads(profile)
            sys.exit(0)
        threads = [
            thread
            for thread, names in self.threads.items()
            if thread in profile.thread_stacks
            and any(
                name and (name == self.thread or fnmatch.fnmatch(name, self.thread))
                for name in names
            )
        ]
        if not threads:
            sys.stderr.write(
                'error: no thread matches %s; use --thread=help to list them\n'
                % self.thread
            )
            sys.exit(1)
        profile.select_threads(threads)

    def _list_threads(self, profile):
        """List the threads, and their share of the cost, largest first."""
        costs = {
            thread: sum(stacks.values())
            for thread, stacks in profile.thread_stacks.items()
        }
        total = sum(costs.values())
        threads = sorted(
            (thread for thread in self.threads if thread in costs),
            key=lambda thread: costs[thread],
            reverse=True,
        )
        width = max((len(self.threads[thread][0]) for thread in threads), default=0)
        for thread in threads:
            id, name = self.threads[thread]
            share = percentage(costs[thread] / total if total else 0.0)
            print(' '.join(filter(None, (id.rjust(width), share.rjust(7), name))))

    def parse(self):  # pragma: no cover
        raise NotImplementedError


class JsonParser(Parser):
    """Parser for a custom JSON representation of profile data.

    See schema.json for details.
    """

    hasThreads = True

    def __init__(self, stream):
        Parser.__init__(self)
        self.stream = stream

    @staticmethod
    def _reject_constant(token):  # pragma: no cover
        # NaN/Infinity are not valid JSON (schema.json defines costs as finite
        # numbers), but Python's json module accepts them as an extension. A
        # non-finite cost poisons the COST total and every derived ratio, so
        # refuse the tokens instead of accepting them.
        raise ValueError('invalid JSON token %r' % token)

    def parse(self):

        try:
            obj = json.load(self.stream, parse_constant=self._reject_constant)
        except ValueError as ex:  # pragma: no cover
            sys.stderr.write('error: %s\n' % ex)
            sys.exit(1)

        assert obj['version'] in (0, 1)

        cost_index = 0
        for index, cost in enumerate(obj.get('costs', [])):
            name = cost.get('description')
            if not name or name in self.costs:
                name = '#%u' % (index + 1)
            if self.select_cost(name):
                cost_index = index
        self.check_costs()

        profile = Profile()

        fns = obj['functions']

        for functionIndex in range(len(fns)):
            fn = fns[functionIndex]
            function = Function(functionIndex, fn['name'])
            try:
                function.module = fn['module']
            except KeyError:
                pass
            try:
                function.process = fn['process']
            except KeyError:
                pass
            function.called = 0
            profile.add_function(function)

        for index, thread in enumerate(obj.get('threads', [])):
            self.threads[index] = str(thread['id']), thread.get('name')

        for event in obj['events']:
            callchain = [profile.functions[index] for index in event['callchain']]
            profile.add_stack(callchain, event['cost'][cost_index], event.get('thread'))

        self.select_threads(profile)

        # Count the calls of the first function in each callchain.
        threads = profile.selected_threads
        for event in obj['events']:
            if threads is None or event.get('thread') in threads:
                profile.functions[event['callchain'][0]].called += 1

        profile.derive_from_stacks()

        return profile


class LineParser(Parser):
    """Base class for parsers that read line-based formats."""

    def __init__(self, stream):
        Parser.__init__(self)
        self._stream = stream
        self.__line = None
        self.__eof = False
        self.line_no = 0

    def readline(self):
        line = self._stream.readline()
        if not line:
            self.__line = ''
            self.__eof = True
        else:
            self.line_no += 1
        line = line.rstrip('\r\n')
        self.__line = line

    def lookahead(self):
        assert self.__line is not None
        return self.__line

    def consume(self):
        assert self.__line is not None
        line = self.__line
        self.readline()
        return line

    def eof(self):
        assert self.__line is not None
        return self.__eof


class GprofParser(Parser):
    """Parser for GNU gprof output.

    See also:
    - Chapter "Interpreting gprof's Output" from the GNU gprof manual
      http://sourceware.org/binutils/docs-2.18/gprof/Call-Graph.html#Call-Graph
    - File "cg_print.c" from the GNU gprof source code
      http://sourceware.org/cgi-bin/cvsweb.cgi/~checkout~/src/gprof/cg_print.c?rev=1.12&cvsroot=src
    """

    onlyCost = 'Time'

    def __init__(self, fp):
        Parser.__init__(self)
        self.fp = fp
        self.functions = {}
        self.cycles = {}

    def readline(self):
        line = self.fp.readline()
        if not line:  # pragma: no cover
            sys.stderr.write('error: unexpected end of file\n')
            sys.exit(1)
        line = line.rstrip('\r\n')
        return line

    _int_re = re.compile(r'^\d+$')
    _float_re = re.compile(r'^\d+\.\d+$')

    def translate(self, mo):
        """Extract a structure from a match object, while translating the types in the process."""
        attrs = {}
        groupdict = mo.groupdict()
        for name, value in groupdict.items():
            if value is None:
                value = None
            elif self._int_re.match(value):
                value = int(value)
            elif self._float_re.match(value):
                value = float(value)
            attrs[name] = value
        return Struct(attrs)

    _cg_header_re = re.compile(
        # original gprof header
        r'^\s+called/total\s+parents\s*$|'
        + r'^index\s+%time\s+self\s+descendents\s+called\+self\s+name\s+index\s*$|'
        + r'^\s+called/total\s+children\s*$|'
        +
        # GNU gprof header
        r'^index\s+%\s+(time\s+)?self\s+children\s+called\s+name\s*$'
    )

    _cg_ignore_re = re.compile(
        # spontaneous
        r'^\s+<spontaneous>\s*$|'
        # internal calls (such as "mcount")
        r'^.*\((\d+)\)$'
    )

    _cg_primary_re = re.compile(
        r'^\[(?P<index>\d+)\]?'
        + r'\s+(?P<percentage_time>\d+\.\d+)'
        + r'\s+(?P<self>\d+\.\d+)'
        + r'\s+(?P<descendants>\d+\.\d+)'
        + r'\s+(?:(?P<called>\d+)(?:\+(?P<called_self>\d+))?)?'
        + r'\s+(?P<name>\S.*?)'
        + r'(?:\s+<cycle\s(?P<cycle>\d+)>)?'
        + r'\s\[(\d+)\]$'
    )

    _cg_parent_re = re.compile(
        r'^\s+(?P<self>\d+\.\d+)?'
        + r'\s+(?P<descendants>\d+\.\d+)?'
        + r'\s+(?P<called>\d+)(?:/(?P<called_total>\d+))?'
        + r'\s+(?P<name>\S.*?)'
        + r'(?:\s+<cycle\s(?P<cycle>\d+)>)?'
        + r'\s\[(?P<index>\d+)\]$'
    )

    _cg_child_re = _cg_parent_re

    _cg_cycle_header_re = re.compile(
        r'^\[(?P<index>\d+)\]?'
        + r'\s+(?P<percentage_time>\d+\.\d+)'
        + r'\s+(?P<self>\d+\.\d+)'
        + r'\s+(?P<descendants>\d+\.\d+)'
        + r'\s+(?:(?P<called>\d+)(?:\+(?P<called_self>\d+))?)?'
        + r'\s+<cycle\s(?P<cycle>\d+)\sas\sa\swhole>'
        + r'\s\[(\d+)\]$'
    )

    _cg_cycle_member_re = re.compile(
        r'^\s+(?P<self>\d+\.\d+)?'
        + r'\s+(?P<descendants>\d+\.\d+)?'
        + r'\s+(?P<called>\d+)(?:\+(?P<called_self>\d+))?'
        + r'\s+(?P<name>\S.*?)'
        + r'(?:\s+<cycle\s(?P<cycle>\d+)>)?'
        + r'\s\[(?P<index>\d+)\]$'
    )

    _cg_sep_re = re.compile(r'^--+$')

    def parse_function_entry(self, lines):
        parents = []
        children = []

        while True:
            if not lines:  # pragma: no cover
                sys.stderr.write('warning: unexpected end of entry\n')
            line = lines.pop(0)
            if line.startswith('['):
                break

            # read function parent line
            mo = self._cg_parent_re.match(line)
            if not mo:
                if self._cg_ignore_re.match(line):
                    continue
                sys.stderr.write('warning: unrecognized call graph entry: %r\n' % line)
            else:
                parent = self.translate(mo)
                parents.append(parent)

        # read primary line
        mo = self._cg_primary_re.match(line)
        if not mo:  # pragma: no cover
            sys.stderr.write('warning: unrecognized call graph entry: %r\n' % line)
            return
        else:
            function = self.translate(mo)

        while lines:
            line = lines.pop(0)

            # read function subroutine line
            mo = self._cg_child_re.match(line)
            if not mo:
                if self._cg_ignore_re.match(line):
                    continue
                sys.stderr.write(
                    'warning: unrecognized call graph entry: %r\n' % line
                )  # pragma: no cover
            else:
                child = self.translate(mo)
                children.append(child)

        function.parents = parents
        function.children = children

        self.functions[function.index] = function

    def parse_cycle_entry(self, lines):

        # read cycle header line
        line = lines[0]
        mo = self._cg_cycle_header_re.match(line)
        if not mo:  # pragma: no cover
            sys.stderr.write('warning: unrecognized call graph entry: %r\n' % line)
            return
        cycle = self.translate(mo)

        # read cycle member lines
        cycle.functions = []
        for line in lines[1:]:
            mo = self._cg_cycle_member_re.match(line)
            if not mo:  # pragma: no cover
                sys.stderr.write('warning: unrecognized call graph entry: %r\n' % line)
                continue
            call = self.translate(mo)
            cycle.functions.append(call)

        self.cycles[cycle.cycle] = cycle

    def parse_cg_entry(self, lines):
        if lines[0].startswith("["):
            self.parse_cycle_entry(lines)
        else:
            self.parse_function_entry(lines)

    def parse_cg(self):
        """Parse the call graph."""

        # skip call graph header
        while not self._cg_header_re.match(self.readline()):
            pass
        line = self.readline()
        while self._cg_header_re.match(line):
            line = self.readline()

        # process call graph entries
        entry_lines = []
        while line != '\014':  # form feed
            if line and not line.isspace():
                if self._cg_sep_re.match(line):
                    self.parse_cg_entry(entry_lines)
                    entry_lines = []
                else:
                    entry_lines.append(line)
            line = self.readline()

    def parse(self):
        self.check_costs()
        self.parse_cg()

        profile = Profile()
        profile[COST] = 0.0

        for entry in self.functions.values():
            # populate the function
            function = Function(entry.index, entry.name)
            function[COST] = entry.self
            if entry.called is not None:
                function.called = entry.called
            if entry.called_self is not None:
                call = Call(entry.index)
                call[CALLS] = entry.called_self
                function.called += entry.called_self

            # populate the function calls
            for child in entry.children:
                call = Call(child.index)

                assert child.called is not None
                call[CALLS] = child.called

                if child.index not in self.functions:
                    # NOTE: functions that were never called but were discovered by gprof's
                    # static call graph analysis dont have a call graph entry so we need
                    # to add them here
                    missing = Function(child.index, child.name)
                    missing[COST] = 0.0
                    missing.called = 0
                    profile.add_function(missing)

                function.add_call(call)

            profile.add_function(function)

            profile[COST] = profile[COST] + function[COST]

        # Compute derived events
        profile.validate()
        profile.ratio(COST_RATIO, COST)
        flows = profile.estimate_flows()
        profile.derive_from_flows(flows)

        return profile


class AXEParser(Parser):
    """Parser for the call stacks from Intel VTune
    (`vtune -report top-down -format csv -csv-delimiter comma`).

    They come as a tree of calls, where each line is indented by one more space
    than its caller.
    """

    # Stands for the outermost callers, when they are missing.
    _skipped_frames = '[Skipped stack frame(s)]'

    def __init__(self, fp):
        Parser.__init__(self)
        self.fp = fp

    _cost_re = re.compile(r'^(?P<name>.*):Self(?P<percentage>\(%\))?$')
    # Neither percentages nor rates are costs, as they can't be added up.
    _rate_re = re.compile(r'\bRate(:|$)')

    def find_cost(self, columns):
        """Return the index of the column with the cost to read."""
        matches = [
            (
                index,
                mo.group('name'),
                mo.group('percentage') or self._rate_re.search(mo.group('name')),
            )
            for index, mo in enumerate(map(self._cost_re.match, columns))
            if mo
        ]
        names = {name for _, name, _ in matches}
        # The other analyses may have it too, but not necessarily first.
        matches.sort(key=lambda match: match[1] != 'CPU Time')
        cost_column = None
        for index, name, is_rate in matches:
            if is_rate:
                continue
            # Such as "CPU Time:Spin Time", which is a part of "CPU Time".
            is_part = name.split(':')[0] in names - {name}
            if self.select_cost(name, mention=not is_part):
                cost_column = index
        if not self.costs:
            sys.stderr.write('error: no columns with costs, such as "CPU Time:Self"\n')
            sys.exit(1)
        self.check_costs()
        return cost_column

    def parse(self):
        # Reports from Windows may start with a byte order mark
        header = self.fp.readline().lstrip('\ufeff')
        if not header.startswith('Function Stack,'):
            # Such as gprof-cc, which was the format supported before.
            sys.stderr.write(
                'error: not a VTune report with call stacks; get one with `vtune -report top-down -call-stack-mode all -format csv -csv-delimiter comma`\n'
            )
            sys.exit(1)

        profile = Profile()
        columns = next(csv.reader([header]))
        cost_column = self.find_cost(columns)
        module_column = columns.index('Module') if 'Module' in columns else None

        # Outermost first
        callers = []
        for line in self.fp:
            name = line.lstrip(' ')
            # The first level is the total
            depth = len(line) - len(name) - 1
            fields = next(csv.reader([name]), None)
            if not fields or depth < 0:
                continue
            name = fields[0]
            module = fields[module_column] if module_column is not None else ''
            if module == '[Unknown]':
                module = ''

            function_id = name + ':' + module
            function = profile.functions.get(function_id)
            if function is None:
                function = Function(function_id, name)
                function.module = module or None
                if name != self._skipped_frames:
                    profile.add_function(function)

            del callers[depth:]
            callers.append(function)
            cost = float(fields[cost_column] or 0)
            if cost > 0:
                complete = callers[0].name != self._skipped_frames
                stack = callers if complete else callers[1:]
                if stack:
                    profile.add_stack(stack[::-1], cost, complete=complete)

        if not profile.stacks:
            sys.stderr.write('warning: the report has no %s\n' % self.get_cost())

        profile.derive_from_stacks()
        return profile


class CallgrindParser(LineParser):
    """Parser for valgrind's callgrind tool.

    See also:
    - https://valgrind.org/docs/manual/cl-format.html
    """

    _call_re = re.compile(r'^calls=\s*(\d+)\s+((\d+|\+\d+|-\d+|\*)\s+)+$')

    def __init__(self, infile):
        LineParser.__init__(self, infile)

        # Textual positions
        self.position_ids = {}
        self.positions = {}

        # Numeric positions
        self.num_positions = 1
        self.cost_positions = ['line']
        self.last_positions = [0]

        # Events
        self.num_events = 0
        self.cost_events = []
        self.cost_index = None

        self.profile = Profile()
        self.profile[COST] = 0

    def parse(self):
        # read lookahead
        self.readline()

        self.parse_key('version')
        self.parse_key('creator')
        while self.parse_part():
            pass
        if not self.eof():  # pragma: no cover
            sys.stderr.write('warning: line %u: unexpected line\n' % self.line_no)
            sys.stderr.write('%s\n' % self.lookahead())

        self.check_costs()

        # compute derived data
        self.profile.validate()
        self.profile.ratio(COST_RATIO, COST)
        # The cost of a call includes everything below it.  When a call repeats in
        # the stack that cost counts once for each repetition.
        flows = collections.defaultdict(dict)
        for function in self.profile.functions.values():
            for call in function.calls.values():
                flows[call.callee_id][function.id] = call[FLOW]
        self.profile.derive_from_flows(flows)

        return self.profile

    def parse_part(self):
        if not self.parse_header_line():
            return False
        while self.parse_header_line():
            pass
        if not self.parse_body_line():
            return False
        while self.parse_body_line():
            pass
        return True

    def parse_header_line(self):
        return (
            self.parse_empty()
            or self.parse_part_detail()
            or self.parse_description()
            or self.parse_event_specification()
            or self.parse_cost_line_def()
            or self.parse_cost_summary()
        )

    _detail_keys = frozenset(('cmd', 'pid', 'thread', 'part'))

    def parse_part_detail(self):
        return self.parse_keys(self._detail_keys)

    def parse_description(self):
        return self.parse_key('desc') is not None

    def parse_event_specification(self):
        event = self.parse_key('event')
        return event is not None

    def parse_cost_line_def(self):
        pair = self.parse_keys(('events', 'positions'))
        if pair is None:
            return False
        key, value = pair
        items = value.split()
        if key == 'events':
            self.num_events = len(items)
            self.cost_events = items
            # Each part of the file may have others.
            self.cost_index = None
            for index, name in enumerate(items):
                if self.select_cost(name):
                    self.cost_index = index
        if key == 'positions':
            self.num_positions = len(items)
            self.cost_positions = items
            self.last_positions = [0] * self.num_positions
        return True

    def parse_cost_summary(self):
        pair = self.parse_keys(('summary', 'totals'))
        return pair is not None

    def parse_body_line(self):
        return (
            self.parse_empty()
            or self.parse_cost_line()
            or self.parse_position_spec()
            or self.parse_association_spec()
        )

    __subpos_re = r'(0x[0-9a-fA-F]+|\d+|\+\d+|-\d+|\*)'
    _cost_re = re.compile(
        r'^' + __subpos_re + r'( +' + __subpos_re + r')*' + r'( +\d+)*' + '$'
    )

    def parse_cost_line(self, calls=None):
        line = self.lookahead().rstrip()
        mo = self._cost_re.match(line)
        if not mo:
            return False

        function = self.get_function()

        if calls is None:
            # Unlike other aspects, call object (cob) is relative not to the
            # last call object, but to the caller's object (ob), so try to
            # update it when processing a functions cost line
            try:
                self.positions['cob'] = self.positions['ob']
            except KeyError:
                pass

        values = line.split()
        assert len(values) <= self.num_positions + self.num_events

        positions = values[0 : self.num_positions]
        events = values[self.num_positions :]
        events += ['0'] * (self.num_events - len(events))

        for i in range(self.num_positions):
            position = positions[i]
            if position == '*':
                position = self.last_positions[i]
            elif position[0] in '-+':
                position = self.last_positions[i] + int(position)
            elif position.startswith('0x'):
                position = int(position, 16)
            else:
                position = int(position)
            self.last_positions[i] = position

        cost = 0.0 if self.cost_index is None else float(events[self.cost_index])

        if calls is None:
            function[COST] += cost
            self.profile[COST] += cost
        else:
            callee = self.get_callee()
            callee.called += calls

            try:
                call = function.calls[callee.id]
            except KeyError:
                call = Call(callee.id)
                call[CALLS] = calls
                call[FLOW] = cost
                function.add_call(call)
            else:
                call[CALLS] += calls
                call[FLOW] += cost

        self.consume()
        return True

    def parse_association_spec(self):
        line = self.lookahead()
        if not line.startswith('calls='):
            return False

        _, values = line.split('=', 1)
        values = values.strip().split()
        calls = int(values[0])
        self.consume()

        self.parse_cost_line(calls)

        return True

    _position_re = re.compile(
        r'^(?P<position>[cj]?(?:ob|fl|fi|fe|fn))=\s*(?:\((?P<id>\d+)\))?(?:\s*(?P<name>.+))?'
    )

    _position_table_map: ClassVar[dict[str, str]] = {
        'ob': 'ob',
        'fl': 'fl',
        'fi': 'fl',
        'fe': 'fl',
        'fn': 'fn',
        'cob': 'ob',
        'cfl': 'fl',
        'cfi': 'fl',
        'cfe': 'fl',
        'cfn': 'fn',
        'jfi': 'fl',
    }

    _position_map: ClassVar[dict[str, str]] = {
        'ob': 'ob',
        'fl': 'fl',
        'fi': 'fl',
        'fe': 'fl',
        'fn': 'fn',
        'cob': 'cob',
        'cfl': 'cfl',
        'cfi': 'cfl',
        'cfe': 'cfl',
        'cfn': 'cfn',
        'jfi': 'jfi',
    }

    def parse_position_spec(self):
        line = self.lookahead()

        if line.startswith(('jump=', 'jcnd=')):
            self.consume()
            return True

        mo = self._position_re.match(line)
        if not mo:
            return False

        position, id, name = mo.groups()
        if id:
            table = self._position_table_map[position]
            if name:
                self.position_ids[(table, id)] = name
            else:
                name = self.position_ids.get((table, id), '')
        self.positions[self._position_map[position]] = name

        self.consume()
        return True

    def parse_empty(self):
        if self.eof():
            return False
        line = self.lookahead()
        if line.strip():
            return False
        self.consume()
        return True

    _key_re = re.compile(r'^(\w+):')

    def parse_key(self, key):
        pair = self.parse_keys((key,))
        if not pair:
            return None
        key, value = pair
        return value

    def parse_keys(self, keys):
        line = self.lookahead()
        mo = self._key_re.match(line)
        if not mo:
            return None
        key, value = line.split(':', 1)
        if key not in keys:
            return None
        value = value.strip()
        self.consume()
        return key, value

    def make_function(self, module, filename, name):
        # FIXME: module and filename are not being tracked reliably
        # id = '|'.join((module, filename, name))
        id = name
        try:
            function = self.profile.functions[id]
        except KeyError:
            function = Function(id, name)
            if module:
                function.module = os.path.basename(module)
            function[COST] = 0
            function.called = 0
            self.profile.add_function(function)
        return function

    def get_function(self):
        module = self.positions.get('ob', '')
        filename = self.positions.get('fl', '')
        function = self.positions.get('fn', '')
        return self.make_function(module, filename, function)

    def get_callee(self):
        module = self.positions.get('cob', '')
        filename = self.positions.get('cfi', '')
        function = self.positions.get('cfn', '')
        return self.make_function(module, filename, function)

    def readline(self):
        # Override LineParser.readline to ignore comment lines
        while True:
            LineParser.readline(self)
            if self.eof() or not self.lookahead().startswith('#'):
                break


class PerfParser(LineParser):
    """Parser for linux perf callgraph output.

    It expects output generated with

        perf record -g
        perf script | gprof2dot.py --format=perf
    """

    hasThreads = True

    def __init__(self, infile):
        LineParser.__init__(self, infile)
        self.profile = Profile()

    def readline(self):
        # Override LineParser.readline to ignore comment lines
        while True:
            LineParser.readline(self)
            if self.eof() or not self.lookahead().startswith('#'):
                break

    def parse(self):
        # read lookahead
        self.readline()

        profile = self.profile
        while not self.eof():
            self.parse_event()

        self.check_costs()
        self.select_threads(profile)
        profile.derive_from_stacks()

        return profile

    # Processors with several types of cores have separate events for each.
    hybrid_event_re = re.compile(
        r'^cpu_(?:core|atom)/(?P<name>[^/]+)/(?P<modifiers>\w*)$'
    )

    def parse_event(self):
        line = self.consume()
        assert line
        mo = self.header_re.search(line)
        name = mo.group('event') if mo else 'unknown'
        hybrid_mo = self.hybrid_event_re.match(name)
        if hybrid_mo:
            name = ':'.join(filter(None, hybrid_mo.groups()))
        if not self.select_cost(name):
            while self.lookahead():
                self.consume()
            self.consume()
            return
        thread = mo.group('tid') if mo else None
        # How many events the sample stands for.  By default perf adjusts it all the
        # time, to take samples at a constant rate.
        period = int(mo.group('period') or 1) if mo else 1

        callchain = self.parse_callchain()
        if callchain:
            self.profile.add_stack(callchain, period, thread)
            if thread is not None:
                # Threads may be renamed, so keep the last name.
                self.threads[thread] = thread, line[: mo.start()].strip()

    # <comm> [<pid>/]<tid> [[<cpu>]] [<time>:] [<period>] <event>:
    header_re = re.compile(
        r'\s(?:\d+/)?(?P<tid>\d+)\s+(?:\[\d+\]\s+)?(?:\d+\.\d+:\s+)?(?:(?P<period>\d+)\s+)?(?P<event>\S+):(?:\s|$)'
    )

    def parse_callchain(self):
        frames = []
        while self.lookahead():
            frames.append(self.parse_call())
        self.consume()  # the empty line ending the call chain

        # perf prints inlined frames as "addr func+off (inlined)".  The frame
        # they were inlined into isn't always next, nor at the same address,
        # so attribute each one to the module of the real frame in this call
        # chain with the nearest address, as modules are mapped far apart.
        real_frames = [
            (int(address, 16), module)
            for address, _, module in frames
            if module != 'inlined'
        ]
        callchain = []
        for address, function_name, module in frames:
            if module == 'inlined':
                if real_frames:
                    address = int(address, 16)
                    module = min(
                        real_frames, key=lambda frame: abs(frame[0] - address)
                    )[1]
                else:
                    module = None
            callchain.append(self.get_function(function_name, module))
        return callchain

    call_re = re.compile(
        r'^\s+(?P<address>[0-9a-fA-F]+)\s+(?P<symbol>.*)\s+\((?P<module>.*)\)$'
    )
    addr2_re = re.compile(r'\+0x[0-9a-fA-F]+$')

    def parse_call(self):
        """Parse one call chain line into an (address, function name, module) tuple."""
        line = self.consume()
        mo = self.call_re.match(line)
        if not mo:
            sys.stderr.write('error: unexpected perf script line: %r\n' % line)
            sys.stderr.write(
                'note: gprof2dot needs call chains; record with `perf record -g`\n'
            )
            sys.exit(1)

        function_name = mo.group('symbol')

        # If present, amputate program counter from function name.
        if function_name:
            function_name = re.sub(self.addr2_re, '', function_name)

        if not function_name or function_name == '[unknown]':
            function_name = mo.group('address')

        return mo.group('address'), function_name, mo.group('module')

    def get_function(self, function_name, module):
        function_id = function_name + ':' + (module or '')

        try:
            function = self.profile.functions[function_id]
        except KeyError:
            function = Function(function_id, function_name)
            if module is not None:
                function.module = os.path.basename(module)
            self.profile.add_function(function)

        return function


class SleepyParser(Parser):
    """Parser for Very Sleepy profile output (.sleepy capture files).

    See also:
    - http://www.codersnotes.com/sleepy/
    - https://github.com/VerySleepy/verysleepy
    """

    stdinInput = False
    onlyCost = 'Samples'

    def __init__(self, filename):
        Parser.__init__(self)

        from zipfile import ZipFile

        self.database = ZipFile(filename)

        self.symbols = {}
        self.calls = {}

        self.profile = Profile()

    _symbol_re = re.compile(
        r'^(?P<id>\w+)'
        + r'\s+"(?P<module>[^"]*)"'
        + r'\s+"(?P<procname>[^"]*)"'
        + r'\s+"(?P<sourcefile>[^"]*)"'
        + r'\s+(?P<sourceline>\d+)$'
    )

    def openEntry(self, name):
        # Some versions of verysleepy use lowercase filenames
        for database_name in self.database.namelist():
            if name.lower() == database_name.lower():
                name = database_name
                break

        return self.database.open(name, 'r')

    def parse_symbols(self):
        for line in self.openEntry('Symbols.txt'):
            line = line.decode('UTF-8').rstrip('\r\n')

            mo = self._symbol_re.match(line)
            if mo:
                symbol_id, module, procname, _sourcefile, _sourceline = mo.groups()

                function_id = f"{module}:{procname}"

                try:
                    function = self.profile.functions[function_id]
                except KeyError:
                    function = Function(function_id, procname)
                    function.module = module
                    self.profile.add_function(function)

                self.symbols[symbol_id] = function

    def parse_callstacks(self):
        for line in self.openEntry('Callstacks.txt'):
            line = line.decode('UTF-8').rstrip('\r\n')

            fields = line.split()
            cost = float(fields[0])
            callstack = fields[1:]

            callstack = [self.symbols[symbol_id] for symbol_id in callstack]
            self.profile.add_stack(callstack, cost)

    def parse(self):
        profile = self.profile

        with self.database:
            self.check_costs()
            self.parse_symbols()
            self.parse_callstacks()

        profile.derive_from_stacks()

        return profile


class PstatsParser(Parser):
    """Parser python profiling statistics saved with the pstats module."""

    stdinInput = False
    multipleInput = True
    onlyCost = 'Time'

    def __init__(self, *filename):
        Parser.__init__(self)

        import pstats

        try:
            # Discard the messages pstats prints on failure, as stdout may be
            # our output.
            self.stats = pstats.Stats(*filename, stream=io.StringIO())
        except ValueError:  # pragma: no cover
            sys.stderr.write(
                'error: failed to load %s, maybe they are generated by different python version?\n'
                % ', '.join(filename)
            )
            sys.exit(1)
        except TypeError:
            # pstats before 3.15 can't read the files written by Python 3.15's
            # sampling profiler (`python -m profiling.sampling --pstats`).
            if sys.version_info >= (3, 15):  # pragma: no cover
                raise
            sys.stderr.write(
                'error: failed to load %s, maybe written by a newer Python, such as 3.15\'s sampling profiler?\n'
                % ', '.join(filename)
            )
            sys.stderr.write(
                'note: record with `python -m profiling.sampling run --collapsed` and use `-f collapse`, or run gprof2dot with that Python version instead (this is Python %u.%u)\n'
                % sys.version_info[:2]
            )
            sys.exit(EXIT_UNSUPPORTED)
        # Since Python 3.15, pstats tells the sampling profiler's files from cProfile's.
        if isinstance(self.stats, getattr(pstats, 'SampledStats', ())):
            sys.stderr.write(
                'warning: the pstats files of the sampling profiler lack the whole call stacks; for a more accurate graph record with `python -m profiling.sampling run --collapsed` and use `-f collapse`\n'
            )
        self.profile = Profile()
        self.function_ids = {}

    def get_function_name(self, key):
        filename, line, name = key
        if not fullPath:
            module = os.path.splitext(filename)[0]
            filename = os.path.basename(module)
        return "%s:%d:%s" % (filename, line, name)

    def get_function(self, key):
        try:
            id = self.function_ids[key]
        except KeyError:
            id = len(self.function_ids)
            name = self.get_function_name(key)
            function = Function(id, name)
            function.filename = key[0]
            self.profile.functions[id] = function
            self.function_ids[key] = id
        else:
            function = self.profile.functions[id]
        return function

    def parse(self):
        self.check_costs()
        self.profile[COST] = 0.0
        self.profile[TOTAL_COST] = self.stats.total_tt
        for fn, (cc, nc, tt, ct, callers) in self.stats.stats.items():
            callee = self.get_function(fn)
            callee.called = nc
            callee[TOTAL_COST] = ct
            callee[COST] = tt
            self.profile[COST] += tt
            self.profile[TOTAL_COST] = max(self.profile[TOTAL_COST], ct)
            for fn, value in callers.items():
                caller = self.get_function(fn)
                call = Call(callee.id)
                if isinstance(value, tuple):
                    # pstats.Stats.add() sums these element by element when
                    # merging profiles, so there is always one tuple.
                    _, call[CALLS], _, call[TOTAL_COST] = value
                else:
                    call[CALLS] = value
                    call[TOTAL_COST] = ratio(value, nc) * ct

                caller.add_call(call)

        if False:
            self.stats.print_stats()
            self.stats.print_callees()

        # Compute derived events
        self.profile.validate()
        self.profile.ratio(COST_RATIO, COST)
        self.profile.ratio(TOTAL_COST_RATIO, TOTAL_COST)

        return self.profile


class DtraceParser(LineParser):
    """Parser for DTrace aggregated ustack() output.

    It expects output generated with

        # Refer to https://github.com/brendangregg/FlameGraph#dtrace
        # 60 seconds of user-level stacks, including time spent in-kernel, for PID 12345 at 97 Hertz
        sudo dtrace -x ustackframes=100 -n 'profile-97 /pid == 12345/ { @[ustack()] = count(); } tick-60s { exit(0); }' -o out.user_stacks

        # The dtrace output
        gprof2dot.py -f dtrace out.user_stacks

        # Notice: sometimes, the dtrace outputs format may be latin-1, and gprof2dot will fail to parse it.
        # To solve this problem, you should use iconv to convert to UTF-8 explicitly.
        # TODO: add an encoding flag to tell gprof2dot how to decode the profile file.
        iconv -f ISO-8859-1 -t UTF-8 out.user_stacks | gprof2dot.py -f dtrace
    """

    onlyCost = 'Samples'

    def __init__(self, infile):
        LineParser.__init__(self, infile)
        self.profile = Profile()

    def readline(self):
        # Override LineParser.readline to ignore comment lines
        while True:
            LineParser.readline(self)
            if self.eof():
                break

            line = self.lookahead().strip()
            if line.startswith('CPU'):
                # The format likes:
                # CPU     ID                    FUNCTION:NAME
                #   1  29684                        :tick-60s
                # Skip next line
                LineParser.readline(self)
            elif line != '':
                break

    def parse(self):
        # read lookahead
        self.readline()

        profile = self.profile
        while not self.eof():
            self.parse_event()

        self.check_costs()
        self.select_threads(profile)
        profile.derive_from_stacks()

        return profile

    def parse_event(self):
        callchain, count = self.parse_callchain()
        if callchain:
            self.profile.add_stack(callchain, count)

    def parse_callchain(self):
        callchain = []
        count = 0
        while self.lookahead():
            function, count = self.parse_call()
            if function is None:
                break
            callchain.append(function)
        return callchain, count

    call_re = re.compile(r'^\s+(?P<module>.*)`(?P<symbol>.*)')
    addr2_re = re.compile(r'\+0x[0-9a-fA-F]+$')

    def parse_call(self):
        line = self.consume()
        mo = self.call_re.match(line)
        if not mo:
            # The line must be the stack count
            return None, int(line.strip())

        function_name = mo.group('symbol')

        # If present, amputate program counter from function name.
        function_name = re.sub(self.addr2_re, '', function_name)

        # if not function_name or function_name == '[unknown]':
        #     function_name = mo.group('address')

        module = mo.group('module')

        function_id = function_name + ':' + module

        try:
            function = self.profile.functions[function_id]
        except KeyError:
            function = Function(function_id, function_name)
            function.module = os.path.basename(module)
            self.profile.add_function(function)

        return function, None


class BpftraceParser(DtraceParser):
    """Parser for bpftrace stack aggregations.

    It expects the maps that bpftrace prints on exit, keyed by ustack and/or
    kstack, as generated with

        sudo bpftrace -e 'profile:hz:997 /pid == 12345/ { @[tid, ustack] = count(); }' -o out.stacks

    which look like

        @[12346,
            mix+29
            fill+52
            main+43
        ]: 123

    or, with ustack(perf), lines like "<address> <symbol>+<offset> (<module>)".
    Numbers among the keys are taken for the thread id.  Other keys besides the
    stacks (e.g. @[comm, ustack]) are ignored, a kernel
    and user stack in the same key (@[kstack, ustack]) are joined, and maps
    that hold no stacks are skipped.  Each of the maps with stacks is a different
    cost.

    Stacks must be symbolized while the process is still running, so stop
    bpftrace before the process exits; with -c the process is gone by then and
    only bare addresses are printed.
    """

    onlyCost = None
    hasThreads = True

    start_re = re.compile(r'^(?P<name>@\w*)\[')
    end_re = re.compile(r'\]: (?P<count>\d+)$')
    # ustack(perf)/kstack(perf) frames; kernel ones have no module.
    perf_re = re.compile(
        r'^\t[0-9a-fA-F]+ (?P<symbol>.*?)(?:\+\d+)?(?: \((?P<module>.*)\))?$'
    )
    plain_re = re.compile(r'^\s+(?P<symbol>.*?)(?:\+\d+)?$')

    def readline(self):
        LineParser.readline(self)

    def parse_event(self):
        line = self.consume()
        mo = self.start_re.match(line)
        if mo and not self.end_re.search(line):
            if not self.select_cost(mo.group('name')):
                while not self.eof() and not self.end_re.search(self.consume()):
                    pass
                return
            self.thread_id = None
            self.parse_numbers(line)
            callchain, count = self.parse_callchain()
            if callchain:
                self.profile.add_stack(callchain, count, self.thread_id)
                if self.thread_id is not None:
                    self.threads[self.thread_id] = ','.join(self.thread_id), None

    number_re = re.compile(r'(?:\[|, )(\d+)(?=, |\])')

    def parse_numbers(self, line):
        """Add the numbers among the keys to the thread id."""
        for number in self.number_re.findall(line):
            self.thread_id = (self.thread_id or ()) + (number,)

    def parse_callchain(self):
        callchain = []
        while not self.eof():
            line = self.consume()
            mo = self.end_re.search(line)
            if mo:
                # Keys after the stack, as in ", 1234]: 1"
                self.parse_numbers(line)
                return callchain, int(mo.group('count'))
            if not line[:1].isspace():
                # Separator between keys, or another key, as in "comm, "
                self.parse_numbers(line)
                continue
            mo = self.perf_re.match(line)
            if mo:
                module = mo.group('module') or ''
                if module == '[unknown]':
                    module = ''
            else:
                mo = self.plain_re.match(line)
                module = ''
            callchain.append(self.get_function(mo.group('symbol'), module))
        return [], 0

    def get_function(self, function_name, module):
        function_id = function_name + ':' + module
        try:
            function = self.profile.functions[function_id]
        except KeyError:
            function = Function(function_id, function_name)
            if module:
                function.module = os.path.basename(module)
            self.profile.add_function(function)
        return function


class CollapseParser(LineParser):
    """Parser for the output of stackcollapse

    (from https://github.com/brendangregg/FlameGraph)
    """

    onlyCost = 'Samples'
    hasThreads = True

    def __init__(self, infile):
        LineParser.__init__(self, infile)
        self.profile = Profile()
        self.complete = False

    def parse(self):
        profile = self.profile

        self.check_costs()
        self.readline()
        while not self.eof():
            self.parse_event()

        self.select_threads(profile)
        profile.derive_from_stacks(complete=self.complete)

        return profile

    def parse_event(self):
        line = self.consume()

        stack, count = line.rsplit(' ', maxsplit=1)
        if not stack:
            # py-spy found no Python function, as when the interpreter starts.
            return
        calls = stack.split(';')
        thread = None
        mo = self.tid_re.match(calls[0])
        if len(calls) > 1 and mo:
            # Python's `profiling.sampling` discards the samples where it can't
            # reach the outermost frame.  Some have just a `<GC>` frame, from when
            # the interpreter exits, and are complete too.
            self.complete = True
            thread = mo.group('tid')
            self.threads[thread] = thread, None
            del calls[0]
        functions = [self._make_function(call) for call in calls]
        self.profile.add_stack(reversed(functions), int(count), thread)

    # Python 3.15's `profiling.sampling --collapsed` puts the thread id first.
    tid_re = re.compile(r'^tid:(?P<tid>[0-9]+)$')

    # Tasks, from `profiling.sampling --async-aware`, which may have any name.
    task_re = re.compile(r'^(?P<file><task>):(?P<func>.*):(?P<line>0)$')
    # The ones without a name are numbered.  Leave the numbers out, for all of them
    # to go to the same node.
    task_suffix_re = re.compile(
        r'((?<=^Task)-[0-9]+|(?<=^Future)-0x[0-9a-f]+)?( \([0-9]+ parents\))?$'
    )

    # Frames that carry the current line number, which is dropped so that all
    # samples within a function go to the same node:
    # - `func (file:line)`, from py-spy
    # - `file:func:line`, from Python 3.15's `profiling.sampling --collapsed`
    call_res = (
        re.compile(r'^(?P<func>[^ ]+) \((?P<file>.*):(?P<line>[0-9]+)\)$'),
        re.compile(
            r'^(?P<file>[^:;]+):(?P<func>[^:;\s]+|<unknown function>):(?P<line>-?[0-9]+)$'
        ),
    )

    def _make_function(self, call):
        """turn a call str into a Function

        takes a call site, as found between semicolons in the input, and returns
        a Function definition corresponding to that call site.
        """
        for call_re in (self.task_re, *self.call_res):
            mo = call_re.match(call)
            if mo:
                break
        if mo:
            name = mo.group('func')
            module = mo.group('file')
            if module == '<task>':
                name = self.task_suffix_re.sub('', name)
            func_id = "%s:%s" % (module, name)
        else:
            name = func_id = call
            module = None

        func = self.profile.functions.get(func_id)
        if func is None:
            func = Function(func_id, name)
            func.module = module
            self.profile.add_function(func)
        return func


formats = {
    "axe": AXEParser,
    "callgrind": CallgrindParser,
    "collapse": CollapseParser,
    "json": JsonParser,
    "perf": PerfParser,
    "prof": GprofParser,
    "pstats": PstatsParser,
    "sleepy": SleepyParser,
    "dtrace": DtraceParser,
    "bpftrace": BpftraceParser,
}


########################################################################
# Output


class Theme:
    def __init__(
        self,
        bgcolor=(0.0, 0.0, 1.0),
        mincolor=(0.0, 0.0, 0.0),
        maxcolor=(0.0, 0.0, 1.0),
        fontname="Arial",
        fontcolor="white",
        nodestyle="filled",
        minfontsize=10.0,
        maxfontsize=10.0,
        minpenwidth=0.5,
        maxpenwidth=4.0,
        gamma=2.2,
        skew=1.0,
    ):
        self.bgcolor = bgcolor
        self.mincolor = mincolor
        self.maxcolor = maxcolor
        self.fontname = fontname
        self.fontcolor = fontcolor
        self.nodestyle = nodestyle
        self.minfontsize = minfontsize
        self.maxfontsize = maxfontsize
        self.minpenwidth = minpenwidth
        self.maxpenwidth = maxpenwidth
        self.gamma = gamma
        self.skew = skew

    def graph_bgcolor(self):
        return self.hsl_to_rgb(*self.bgcolor)

    def graph_fontname(self):
        return self.fontname

    def graph_fontcolor(self):
        return self.fontcolor

    def node_bgcolor(self, weight):
        return self.color(weight)

    def node_fgcolor(self, weight):
        if self.nodestyle == "filled":
            return self.graph_bgcolor()
        else:
            return self.color(weight)

    def node_fontsize(self, weight):
        return self.fontsize(weight)

    def node_style(self):
        return self.nodestyle

    def edge_color(self, weight):
        return self.color(weight)

    def edge_fontsize(self, weight):
        return self.fontsize(weight)

    def edge_penwidth(self, weight):
        return max(weight * self.maxpenwidth, self.minpenwidth)

    def edge_arrowsize(self, weight):
        return 0.5 * math.sqrt(self.edge_penwidth(weight))

    def fontsize(self, weight):
        return max(weight**2 * self.maxfontsize, self.minfontsize)

    def color(self, weight):
        weight = min(max(weight, 0.0), 1.0)

        hmin, smin, lmin = self.mincolor
        hmax, smax, lmax = self.maxcolor

        assert self.skew >= 0.0
        if self.skew == 1.0:
            h = hmin + weight * (hmax - hmin)
            s = smin + weight * (smax - smin)
            l = lmin + weight * (lmax - lmin)
        else:
            base = self.skew
            h = hmin + ((hmax - hmin) * (-1.0 + (base**weight)) / (base - 1.0))
            s = smin + ((smax - smin) * (-1.0 + (base**weight)) / (base - 1.0))
            l = lmin + ((lmax - lmin) * (-1.0 + (base**weight)) / (base - 1.0))

        return self.hsl_to_rgb(h, s, l)

    def hsl_to_rgb(self, h, s, l):
        """Convert a color from HSL color-model to RGB.

        See also:
        - http://www.w3.org/TR/css3-color/#hsl-color
        """

        h = h % 1.0
        s = min(max(s, 0.0), 1.0)
        l = min(max(l, 0.0), 1.0)

        if l <= 0.5:
            m2 = l * (s + 1.0)
        else:
            m2 = l + s - l * s
        m1 = l * 2.0 - m2
        r = self._hue_to_rgb(m1, m2, h + 1.0 / 3.0)
        g = self._hue_to_rgb(m1, m2, h)
        b = self._hue_to_rgb(m1, m2, h - 1.0 / 3.0)

        # Apply gamma correction
        r **= self.gamma
        g **= self.gamma
        b **= self.gamma

        return (r, g, b)

    def _hue_to_rgb(self, m1, m2, h):
        if h < 0.0:
            h += 1.0
        elif h > 1.0:
            h -= 1.0
        if h * 6 < 1.0:
            return m1 + (m2 - m1) * h * 6.0
        elif h * 2 < 1.0:
            return m2
        elif h * 3 < 2.0:
            return m1 + (m2 - m1) * (2.0 / 3.0 - h) * 6.0
        else:
            return m1


TEMPERATURE_COLORMAP = Theme(
    mincolor=(2.0 / 3.0, 0.80, 0.25),  # dark blue
    maxcolor=(0.0, 1.0, 0.5),  # satured red
    gamma=1.0,
)

PINK_COLORMAP = Theme(
    mincolor=(0.0, 1.0, 0.90),  # pink
    maxcolor=(0.0, 1.0, 0.5),  # satured red
)

GRAY_COLORMAP = Theme(
    mincolor=(0.0, 0.0, 0.85),  # light gray
    maxcolor=(0.0, 0.0, 0.0),  # black
)

BW_COLORMAP = Theme(
    minfontsize=8.0,
    maxfontsize=24.0,
    mincolor=(0.0, 0.0, 0.0),  # black
    maxcolor=(0.0, 0.0, 0.0),  # black
    minpenwidth=0.1,
    maxpenwidth=8.0,
)

PRINT_COLORMAP = Theme(
    minfontsize=18.0,
    maxfontsize=30.0,
    fontcolor="black",
    nodestyle="solid",
    mincolor=(0.0, 0.0, 0.0),  # black
    maxcolor=(0.0, 0.0, 0.0),  # black
    minpenwidth=0.1,
    maxpenwidth=8.0,
)


themes = {
    "color": TEMPERATURE_COLORMAP,
    "pink": PINK_COLORMAP,
    "gray": GRAY_COLORMAP,
    "bw": BW_COLORMAP,
    "print": PRINT_COLORMAP,
}


def sorted_iteritems(d):
    # Used mostly for result reproducibility (while testing.)
    keys = list(d.keys())
    keys.sort()
    for key in keys:
        value = d[key]
        yield key, value


class DotWriter:
    """Writer for the DOT language.

    See also:
    - "The DOT Language" specification
      http://www.graphviz.org/doc/info/lang.html
    """

    strip = False
    wrap = False

    def __init__(self, fp):
        self.fp = fp

    def wrap_function_name(self, name):
        """Split the function name on multiple lines."""

        if len(name) > 32:
            ratio = 2.0 / 3.0
            height = max(int(len(name) / (1.0 - ratio) + 0.5), 1)
            width = max(len(name) / height, 32)
            # TODO: break lines in symbols
            name = textwrap.fill(name, width, break_long_words=False)

        # Take away spaces
        name = name.replace(", ", ",")
        name = name.replace("> >", ">>")
        name = name.replace("> >", ">>")  # catch consecutive

        return name

    # dot can't parse quoted strings longer than YY_BUF_SIZE, which defaults
    # to 16K. But some annotated C++ functions (e.g., boost,
    # https://github.com/jrfonseca/gprof2dot/issues/30) can exceed that.
    MAX_FUNCTION_NAME = 4096

    def function_name_label(self, function):
        """Function name as shown in its node: stripped, truncated, and wrapped
        as requested."""

        if self.strip:
            name = function.stripped_name()
        else:
            name = function.name

        if len(name) >= self.MAX_FUNCTION_NAME:
            sys.stderr.write(
                'warning: truncating function name with %u chars (%s)\n'
                % (len(name), name[:32] + '...')
            )
            name = name[: self.MAX_FUNCTION_NAME - 1] + chr(0x2026)

        if self.wrap:
            name = self.wrap_function_name(name)

        return name

    show_function_events: ClassVar[list[Event]] = [TOTAL_COST_RATIO, COST_RATIO]
    show_edge_events: ClassVar[list[Event]] = [TOTAL_COST_RATIO, CALLS]

    def graphs_compare(self, profile1, profile2, theme, options):
        self.begin_graph()

        fontname = theme.graph_fontname()
        fontcolor = theme.graph_fontcolor()
        nodestyle = theme.node_style()

        tolerance, only_slower, only_faster, color_by_difference = (
            options.tolerance,
            options.only_slower,
            options.only_faster,
            options.color_by_difference,
        )
        self.attr('graph', fontname=fontname, ranksep=0.25, nodesep=0.125)
        self.attr(
            'node',
            fontname=fontname,
            style=nodestyle,
            fontcolor=fontcolor,
            width=0,
            height=0,
        )
        self.attr('edge', fontname=fontname)

        # Match functions across profiles by name, since ids are not stable
        # between profiles.  Names shared by several functions (e.g., static
        # functions in different modules) are told apart by module too.  The
        # module is not used otherwise, as some parsers (e.g., callgrind) don't
        # report it consistently between profiles.
        duplicate_names = set()
        for profile in (profile1, profile2):
            names = set()
            for function in profile.functions.values():
                if function.name in names:
                    duplicate_names.add(function.name)
                names.add(function.name)

        def function_key(function):
            if function.name in duplicate_names:
                return function.module, function.name
            return function.name

        functions2 = {
            function_key(function): function
            for _, function in sorted_iteritems(profile2.functions)
        }

        if color_by_difference:
            min_diff, max_diff = min_max_difference(profile1, functions2, function_key)
        else:
            min_diff, max_diff = 0.0, 0.0

        for _, function1 in sorted_iteritems(profile1.functions):
            labels = []
            function2 = None

            try:
                function2 = functions2[function_key(function1)]
                labels.append(self.function_name_label(function1))
                weight_difference = 0
                shape = 'box'
                orientation = '0'
                for event in self.show_function_events:
                    if event in function1.events:
                        event1 = function1[event]
                        event2 = function2[event]

                        difference = abs(event1 - event2) * 100

                        if event == TOTAL_COST_RATIO:
                            weight_difference = difference
                            if difference >= tolerance:
                                if event2 > event1 and not only_faster:
                                    shape = 'cds'
                                    label = (
                                        f'{event.format(event1)} +'
                                        f' {round_difference(difference, tolerance)}%'
                                    )
                                elif event2 < event1 and not only_slower:
                                    orientation = "90"
                                    shape = 'cds'
                                    label = (
                                        f'{event.format(event1)} - '
                                        f'{round_difference(difference, tolerance)}%'
                                    )
                                else:
                                    # protection to not color by difference if we choose to show only_faster/only_slower
                                    weight_difference = 0
                                    label = event.format(function1[event])
                            else:
                                weight_difference = 0
                                label = event.format(function1[event])
                        else:
                            if difference >= tolerance:
                                if event2 > event1:
                                    label = (
                                        f'{event.format(event1)} +'
                                        f' {round_difference(difference, tolerance)}%'
                                    )
                                else:
                                    label = (
                                        f'{event.format(event1)} - '
                                        f'{round_difference(difference, tolerance)}%'
                                    )
                            else:
                                label = event.format(function1[event])

                        labels.append(label)
                        if function1.called is not None:
                            labels.append(
                                f"{function1.called} {MULTIPLICATION_SIGN}/ {function2.called} {MULTIPLICATION_SIGN}"
                            )

            except KeyError:
                shape = 'box'
                orientation = '0'
                weight_difference = 0
                if function1.process is not None:
                    labels.append(function1.process)
                if function1.module is not None:
                    labels.append(function1.module)

                labels.append(self.function_name_label(function1))

                for event in self.show_function_events:
                    if event in function1.events:
                        label = event.format(function1[event])
                        labels.append(label)
                if function1.called is not None:
                    labels.append("%u%s" % (function1.called, MULTIPLICATION_SIGN))

            if color_by_difference and weight_difference:
                # min and max is calculated when color_by_difference is true
                weight = rescale_difference(weight_difference, min_diff, max_diff)

            elif function1.weight is not None and not color_by_difference:
                weight = function1.weight
            else:
                weight = 0.0

            label = '\n'.join(labels)

            self.node(
                function1.id,
                label=label,
                orientation=orientation,
                color=self.color(theme.node_bgcolor(weight)),
                shape=shape,
                fontcolor=self.color(theme.node_fgcolor(weight)),
                fontsize="%f" % theme.node_fontsize(weight),
                tooltip=function1.filename,
            )

            if function2 is not None:
                calls2 = {
                    call.callee_id: call
                    for _, call in sorted_iteritems(function2.calls)
                }
            else:
                calls2 = {}
            functions_by_id1 = {
                function.id: function
                for _, function in sorted_iteritems(profile1.functions)
            }

            for _, call1 in sorted_iteritems(function1.calls):
                labels = []
                try:
                    # if profiles do not have identical setups, callee_id will not be identical either
                    call_id1 = call1.callee_id
                    call_key = function_key(functions_by_id1[call_id1])
                    call_id2 = functions2[call_key].id
                    call2 = calls2[call_id2]
                    for event in self.show_edge_events:
                        if event in call1.events:
                            label = f'{event.format(call1[event])} / {event.format(call2[event])}'
                            labels.append(label)
                except KeyError:
                    for event in self.show_edge_events:
                        if event in call1.events:
                            label = f'{event.format(call1[event])}'
                            labels.append(label)

                weight = 0 if color_by_difference else call1.weight
                label = '\n'.join(labels)
                self.edge(
                    function1.id,
                    call1.callee_id,
                    label=label,
                    color=self.color(theme.edge_color(weight)),
                    fontcolor=self.color(theme.edge_color(weight)),
                    fontsize="%.2f" % theme.edge_fontsize(weight),
                    penwidth="%.2f" % theme.edge_penwidth(weight),
                    labeldistance="%.2f" % theme.edge_penwidth(weight),
                    arrowsize="%.2f" % theme.edge_arrowsize(weight),
                )
        self.end_graph()

    def graph(self, profile, theme):
        self.begin_graph()

        fontname = theme.graph_fontname()
        fontcolor = theme.graph_fontcolor()
        nodestyle = theme.node_style()

        self.attr('graph', fontname=fontname, ranksep=0.25, nodesep=0.125)
        self.attr(
            'node',
            fontname=fontname,
            shape="box",
            style=nodestyle,
            fontcolor=fontcolor,
            width=0,
            height=0,
        )
        self.attr('edge', fontname=fontname)

        for _, function in sorted_iteritems(profile.functions):
            labels = []
            if function.process is not None:
                labels.append(function.process)
            if function.module is not None:
                labels.append(function.module)

            labels.append(self.function_name_label(function))

            for event in self.show_function_events:
                if event in function.events:
                    label = event.format(function[event])
                    labels.append(label)
            if function.called is not None:
                labels.append("%u%s" % (function.called, MULTIPLICATION_SIGN))

            if function.weight is not None:
                weight = function.weight
            else:
                weight = 0.0

            # a callee kept outside the paths is translucent, with its label
            # in dark gray so that it stays readable
            if function.outside_paths:
                alpha = OUTSIDE_PATHS_ALPHA
                fontcolor = (0.2, 0.2, 0.2)
            else:
                alpha = 1.0
                fontcolor = theme.node_fgcolor(weight)

            label = '\n'.join(labels)
            self.node(
                function.id,
                label=label,
                color=self.color(theme.node_bgcolor(weight), alpha),
                fontcolor=self.color(fontcolor),
                fontsize="%.2f" % theme.node_fontsize(weight),
                tooltip=function.filename,
            )

            for _, call in sorted_iteritems(function.calls):
                callee = profile.functions[call.callee_id]

                labels = []
                for event in self.show_edge_events:
                    if event in call.events:
                        label = event.format(call[event])
                        labels.append(label)

                if call.weight is not None:
                    weight = call.weight
                elif callee.weight is not None:
                    weight = callee.weight
                else:
                    weight = 0.0

                label = '\n'.join(labels)

                if function.outside_paths or callee.outside_paths:
                    alpha = OUTSIDE_PATHS_ALPHA
                else:
                    alpha = 1.0

                self.edge(
                    function.id,
                    call.callee_id,
                    label=label,
                    color=self.color(theme.edge_color(weight), alpha),
                    fontcolor=self.color(theme.edge_color(weight)),
                    fontsize="%.2f" % theme.edge_fontsize(weight),
                    penwidth="%.2f" % theme.edge_penwidth(weight),
                    labeldistance="%.2f" % theme.edge_penwidth(weight),
                    arrowsize="%.2f" % theme.edge_arrowsize(weight),
                )

        self.end_graph()

    def begin_graph(self):
        self.write('digraph {\n')
        # Work-around graphviz bug[1]: unnamed graphs have "%3" tooltip in SVG
        # output. The bug was fixed upstream, but graphviz shipped in recent
        # Linux distros (for example, Ubuntu 24.04) still has the bug.
        # [1] https://gitlab.com/graphviz/graphviz/-/issues/1376
        self.write('\ttooltip=" "\n')

    def end_graph(self):
        self.write('}\n')

    def attr(self, what, **attrs):
        self.write("\t")
        self.write(what)
        self.attr_list(attrs)
        self.write(";\n")

    def node(self, node, **attrs):
        self.write("\t")
        self.node_id(node)
        self.attr_list(attrs)
        self.write(";\n")

    def edge(self, src, dst, **attrs):
        self.write("\t")
        self.node_id(src)
        self.write(" -> ")
        self.node_id(dst)
        self.attr_list(attrs)
        self.write(";\n")

    def attr_list(self, attrs):
        if not attrs:
            return
        self.write(' [')
        first = True
        for name, value in sorted_iteritems(attrs):
            if value is None:
                continue
            if first:
                first = False
            else:
                self.write(", ")
            assert isinstance(name, str)
            assert name.isidentifier()
            self.write(name)
            self.write('=')
            self.id(value)
        self.write(']')

    def node_id(self, id):
        # Node IDs need to be unique (can't be truncated) but dot doesn't allow
        # IDs longer than 16384 characters, so use an hash instead for the huge
        # C++ symbols that can arise, as seen in
        # https://github.com/jrfonseca/gprof2dot/issues/99
        if isinstance(id, str) and len(id) > 1024:
            data = id.encode('utf-8')
            digest = hashlib.sha1(data, usedforsecurity=False)
            id = '_' + digest.hexdigest()
        self.id(id)

    # dot keywords, which must be quoted when used as ordinary identifiers.
    _keywords = frozenset(('node', 'edge', 'graph', 'digraph', 'subgraph', 'strict'))

    def id(self, id):
        if isinstance(id, (int, float)):
            s = str(id)
        elif isinstance(id, str):
            if (
                id.isalnum()
                and not id[0].isdigit()
                and id.lower() not in self._keywords
            ):
                s = id
            else:
                s = self.escape(id)
        else:  # pragma: no cover
            raise TypeError
        self.write(s)

    def color(self, rgb, alpha=1.0):
        r, g, b = rgb

        def float2int(f):
            if f <= 0.0:
                return 0
            if f >= 1.0:
                return 255
            return int(255.0 * f + 0.5)

        components = (r, g, b) if alpha >= 1.0 else (r, g, b, alpha)
        return "#" + "".join(["%02x" % float2int(c) for c in components])

    def escape(self, s):
        s = s.replace('\\', r'\\')
        s = s.replace('\n', r'\n')
        s = s.replace('\t', r'\t')
        s = s.replace('"', r'\"')
        return '"' + s + '"'

    def write(self, s):
        self.fp.write(s)


########################################################################
# Main program


def naturalJoin(values):
    if len(values) >= 2:
        return ', '.join(values[:-1]) + ' or ' + values[-1]

    else:
        return ''.join(values)


def openInput(path):
    """Open a text profile, consuming the byte order mark when there is one."""

    fp = open(path, 'rb')  # noqa: SIM115 (returned to the caller, wrapped)
    bom = fp.read(2)
    if bom in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        # Default on Windows PowerShell (https://github.com/jrfonseca/gprof2dot/issues/88)
        encoding = 'utf-16'
    else:
        encoding = 'utf-8-sig'
    fp.seek(0)
    return io.TextIOWrapper(fp, encoding=encoding)


def selectStacks(profile, root, leaf=""):
    """Select the backtraces with the given root and/or leaf functions, for the
    profiles that have backtraces.  Return whether there is anything left."""

    if not profile.stacks:
        return True
    roots = set(profile.getFunctionIds(root)) if root else set()
    leafs = set(profile.getFunctionIds(leaf)) if leaf else set()
    if bool(root) != bool(roots) or bool(leaf) != bool(leafs) or not (root or leaf):
        # Nothing to select, or names not found, which are reported later.
        return True
    profile.select_stacks(roots, leafs)
    return bool(profile.stacks)


def main(argv=sys.argv[1:]):
    """Main program."""

    global rawStacks, costFormat, fullPath

    formatNames = list(formats.keys())
    formatNames.sort()

    themeNames = list(themes.keys())
    themeNames.sort()

    labelNames = list(labels.keys())
    labelNames.sort()

    argparser = argparse.ArgumentParser(usage="\n  %(prog)s [options] [INPUT] ...")
    argparser.add_argument(
        '-o',
        '--output',
        metavar='OUTPUT',
        dest="output",
        help="output filename [stdout]",
    )
    argparser.add_argument(
        '-n',
        '--node-thres',
        metavar='PERCENTAGE',
        type=float,
        dest="node_thres",
        default=0.5,
        help="eliminate nodes below this threshold [default: %(default)s]",
    )
    argparser.add_argument(
        '-e',
        '--edge-thres',
        metavar='PERCENTAGE',
        type=float,
        dest="edge_thres",
        default=0.1,
        help="eliminate edges below this threshold [default: %(default)s]",
    )
    argparser.add_argument(
        '-f',
        '--format',
        choices=formatNames,
        dest="format",
        default="prof",
        help="profile format: %s [default: %%(default)s]" % naturalJoin(formatNames),
    )
    argparser.add_argument(
        '--cost',
        metavar='NAME',
        help="cost to show, for the profiles with several, or 'help' to list them: an event for perf and callgrind, a map for bpftrace, a column for axe, a description for json [default: the first one]",
    )
    argparser.add_argument(
        '--thread',
        metavar='PATTERN',
        help="show only the threads whose id or name matches this pattern, or 'help' to list them, for the profiles that tell the threads apart: names are only known for perf and json, ids for these and also bpftrace and collapse [default: all threads]",
    )
    # The only method left, accepted for compatibility.
    argparser.add_argument('--total', choices=('callstacks',), help=argparse.SUPPRESS)
    argparser.add_argument(
        '--raw-stacks',
        action="store_true",
        dest="raw_stacks",
        default=False,
        help="leave incomplete call stacks as they are, instead of adding the missing callers according to the other call stacks (affects only the formats with sampled call stacks: axe, perf, bpftrace, dtrace, collapse, json and sleepy)",
    )
    argparser.add_argument(
        '-c',
        '--colormap',
        choices=themeNames,
        dest="theme",
        default="color",
        help="color map: %s [default: %%(default)s]" % naturalJoin(themeNames),
    )
    argparser.add_argument(
        '-s',
        '--strip',
        action="store_true",
        dest="strip",
        default=False,
        help="strip function parameters, template parameters, and const modifiers from demangled C++ function names",
    )
    argparser.add_argument(
        '--color-nodes-by-selfcost',
        action="store_true",
        dest="color_nodes_by_selfcost",
        default=False,
        help="color nodes by self cost, rather than by total cost (sum of self and descendants)",
    )
    argparser.add_argument(
        '--colour-nodes-by-selfcost',
        '--color-nodes-by-selftime',
        '--colour-nodes-by-selftime',
        action="store_true",
        dest="color_nodes_by_selfcost",
        help=argparse.SUPPRESS,
    )
    argparser.add_argument(
        '-w',
        '--wrap',
        action="store_true",
        dest="wrap",
        default=False,
        help="wrap function names",
    )
    argparser.add_argument(
        '--show-samples',
        action="store_true",
        dest="show_samples",
        default=False,
        help="show the self cost of functions, in addition to the other labels",
    )
    argparser.add_argument(
        '--cost-format',
        metavar='FORMAT',
        dest='cost_format',
        help="format to use for showing cost values, such as '%%.3fs' for times in seconds [default: %%.7g, or %%.0f for large values]",
    )
    argparser.add_argument('--time-format', dest='cost_format', help=argparse.SUPPRESS)
    argparser.add_argument(
        '--node-label',
        metavar='MEASURE',
        type=lambda name: oldLabelNames.get(name, name),
        choices=labelNames,
        action='append',
        dest='node_labels',
        help="measurements to on show the node (can be specified multiple times): %s [default: %s]"
        % (naturalJoin(labelNames), ', '.join(defaultLabelNames)),
    )
    # add option to show information on available entries ()
    argparser.add_argument(
        '--list-functions',
        dest="list_functions",
        default=None,
        help="""\
list functions available for selection in -z or -l, requires selector argument
( use '+' to select all).
Recall that the selector argument is used with Unix/Bash globbing/pattern matching,
and that entries are formatted '<pkg>:<linenum>:<function>'. When argument starts
with '%%', a dump of all available information is performed for selected entries,
 after removal of leading '%%'.
""",
    )
    argparser.add_argument(
        '--full-path',
        action="store_true",
        dest="full_path",
        default=False,
        help="show full source file paths in pstats function names",
    )
    # add option to create subtree or show paths
    argparser.add_argument(
        '-z',
        '--root',
        dest="root",
        default="",
        help="prune call graph to show only descendants of specified root function; with sampled call stacks, count only the cost of those where it appears",
    )
    argparser.add_argument(
        '-l',
        '--leaf',
        dest="leaf",
        default="",
        help="prune call graph to show only ancestors of specified leaf function; with sampled call stacks, count only the cost of those where it appears",
    )
    argparser.add_argument(
        '--depth',
        type=int,
        dest="depth",
        default=-1,
        help="prune call graph to show only descendants or ancestors until specified depth",
    )
    # add a new option to control skew of the colorization curve
    argparser.add_argument(
        '--skew',
        type=float,
        dest="theme_skew",
        default=1.0,
        help="skew the colorization curve.  Values < 1.0 give more variety to lower percentages.  Values > 1.0 give less variety to lower percentages",
    )
    # add option for filtering by file path
    argparser.add_argument(
        '-p',
        '--path',
        action="append",
        dest="filter_paths",
        help="filter all modules not in a specified path (ignoring case)",
    )
    argparser.add_argument(
        '--path-callees',
        action="store_true",
        dest="path_callees",
        default=False,
        help="keep the direct callees of the functions kept by --path, translucent, instead of dropping them; not with --compare",
    )
    argparser.add_argument(
        '--compare',
        action="store_true",
        dest="compare",
        default=False,
        help="compare two graphs with almost identical structure. With this option two files should be provided."
        "gprof2dot.py [options] --compare [file1] [file2] ...",
    )
    argparser.add_argument(
        '--compare-tolerance',
        type=float,
        dest="tolerance",
        default=0.001,
        help="tolerance threshold for node difference (default=0.001%%)."
        "If the difference is below this value the nodes are considered identical.",
    )
    argparser.add_argument(
        '--compare-only-slower',
        action="store_true",
        dest="only_slower",
        default=False,
        help="display comparison only for function which are slower, or have a higher cost of any other kind, in second graph.",
    )
    argparser.add_argument(
        '--compare-only-faster',
        action="store_true",
        dest="only_faster",
        default=False,
        help="display comparison only for function which are faster, or have a lower cost of any other kind, in second graph.",
    )
    argparser.add_argument(
        '--compare-color-by-difference',
        action="store_true",
        dest="color_by_difference",
        default=False,
        help="color nodes based on the value of the difference. "
        "Nodes with the largest differences represent the hot spots.",
    )
    argparser.add_argument('input', nargs='*', metavar='INPUT', help='input stats')
    options = argparser.parse_args(argv)
    args = options.input

    if (
        len(args) > 1 and options.format != 'pstats' and not options.compare
    ):  # pragma: no cover
        argparser.error('incorrect number of arguments')

    if options.compare and options.path_callees:
        argparser.error('--path-callees does not apply to --compare')
    if options.path_callees and not options.filter_paths:
        argparser.error('--path-callees requires --path')

    try:
        theme = themes[options.theme]
    except KeyError:  # pragma: no cover
        argparser.error('invalid colormap \'%s\'' % options.theme)

    # set skew on the theme now that it has been picked.
    if not options.theme_skew >= 0.0:  # pragma: no cover
        argparser.error('skew must be non-negative')
    theme.skew = options.theme_skew

    rawStacks = options.raw_stacks
    costFormat = options.cost_format
    fullPath = options.full_path

    try:
        Format = formats[options.format]
    except KeyError:  # pragma: no cover
        argparser.error('invalid format \'%s\'' % options.format)

    if options.thread is not None and not Format.hasThreads:
        argparser.error('--thread does not apply to the %s format' % options.format)

    # Close the input files once parsed, even when a parser exits on an error.
    with contextlib.ExitStack() as inputs:
        if Format.stdinInput:
            if not args:
                fp = sys.stdin
                parser = Format(fp)
            elif options.compare:
                fp1 = inputs.enter_context(openInput(args[0]))
                fp2 = inputs.enter_context(openInput(args[1]))
                parser1 = Format(fp1)
                parser2 = Format(fp2)
            else:
                fp = inputs.enter_context(openInput(args[0]))
                parser = Format(fp)
        elif Format.multipleInput:
            if not args:  # pragma: no cover
                argparser.error(
                    'at least a file must be specified for %s input' % options.format
                )
            if options.compare:
                parser1 = Format(args[-2])
                parser2 = Format(args[-1])
            else:
                parser = Format(*args)
        else:
            if len(args) != 1:  # pragma: no cover
                argparser.error(
                    'exactly one file must be specified for %s input' % options.format
                )
            parser = Format(args[0])

        if options.compare:
            parser1.cost = parser2.cost = options.cost
            parser1.thread = parser2.thread = options.thread
            profile1 = parser1.parse()
            profile2 = parser2.parse()
            cost1, cost2 = parser1.get_cost(), parser2.get_cost()
            if cost1 != cost2 and None not in (cost1, cost2):
                sys.stderr.write(
                    'warning: comparing different costs, %s and %s\n' % (cost1, cost2)
                )
        else:
            parser.cost = options.cost
            parser.thread = options.thread
            profile = parser.parse()

    if options.output is None:
        output = open(  # noqa: SIM115 (closed at the end of main)
            sys.stdout.fileno(), mode='wt', encoding='UTF-8', closefd=False
        )
    else:
        output = open(  # noqa: SIM115 (closed at the end of main)
            options.output, 'wt', encoding='UTF-8'
        )

    dot = DotWriter(output)
    dot.strip = options.strip
    dot.wrap = options.wrap

    labelNames = options.node_labels or defaultLabelNames
    dot.show_function_events = [labels[l] for l in labelNames]
    if options.show_samples and COST not in dot.show_function_events:
        dot.show_function_events.append(COST)

    if options.compare:
        if options.root:
            for profile in (profile1, profile2):
                selectStacks(profile, options.root)
        profile1.prune(
            options.node_thres / 100.0,
            options.edge_thres / 100.0,
            options.filter_paths,
            options.color_nodes_by_selfcost,
        )
        profile2.prune(
            options.node_thres / 100.0,
            options.edge_thres / 100.0,
            options.filter_paths,
            options.color_nodes_by_selfcost,
        )

        if options.root:
            profile1.prune_root(profile1.getFunctionIds(options.root), options.depth)
            profile2.prune_root(profile2.getFunctionIds(options.root), options.depth)
    else:
        if not selectStacks(profile, options.root, options.leaf):
            sys.stderr.write(
                'no samples with leaf node %s below root node %s\n'
                % (options.leaf, options.root)
                if options.root and options.leaf
                else 'no samples with node %s\n' % (options.root or options.leaf)
            )
            sys.exit(1)
        profile.prune(
            options.node_thres / 100.0,
            options.edge_thres / 100.0,
            options.filter_paths,
            options.color_nodes_by_selfcost,
            options.path_callees,
        )
        if options.root:
            rootIds = profile.getFunctionIds(options.root)
            if not rootIds:  # pragma: no cover
                sys.stderr.write(
                    'root node '
                    + options.root
                    + ' not found (might already be pruned : try -e0 -n0 flags)\n'
                )
                sys.exit(1)
            profile.prune_root(rootIds, options.depth)

    if options.list_functions:
        profile.printFunctionIds(selector=options.list_functions)
        sys.exit(0)

    if options.leaf:
        leafIds = profile.getFunctionIds(options.leaf)
        if not leafIds:  # pragma: no cover
            sys.stderr.write(
                'leaf node '
                + options.leaf
                + ' not found (maybe already pruned : try -e0 -n0 flags)\n'
            )
            sys.exit(1)
        profile.prune_leaf(leafIds, options.depth)

    if options.compare:
        dot.graphs_compare(profile1, profile2, theme, options)
    else:
        dot.graph(profile, theme)

    output.close()


if __name__ == '__main__':  # pragma: no cover
    main()
