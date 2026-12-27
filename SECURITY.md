# Security

gprof2dot is a developer tool. It visualizes profiles that you, the person
running it, generated from your own programs, so **it trusts its input**.

## Out of scope

Malicious or deliberately crafted profiles are outside the threat model, for
every input format. Problems that need one are not treated as vulnerabilities,
for example:

- crashes, uncaught exceptions, or excessive time or memory use;
- control characters or escape sequences in function names that reach the
  output or the terminal;
- misleading or malformed graphs.

Please don't report these or send pull requests to harden against them. The
extra code has a maintenance cost, and wouldn't make untrusted profiles safe to
open. For example, `-f pstats` loads files with Python's `marshal` module, which
is [documented as unsafe for untrusted data](https://docs.python.org/3/library/marshal.html).

If you must process a profile from a source you don't trust, or run gprof2dot
as part of a service that accepts uploads, isolate it yourself, for example in a
sandbox with time and memory limits. Do the same for Graphviz, which processes
the output.

## Still a bug

If a profile that a real profiler wrote makes gprof2dot crash or draw a wrong
graph, that is an ordinary bug, however odd the profile. Please
[report it](CONTRIBUTING.md#reporting-bugs) with the profile attached.

## Reporting a vulnerability

For a security problem that doesn't depend on a malicious profile, such as a
compromised release, please open a
[public issue](https://github.com/jrfonseca/gprof2dot/issues). There is no
private reporting channel: gprof2dot is maintained in spare time, so telling
users openly is better than waiting for a private response.
