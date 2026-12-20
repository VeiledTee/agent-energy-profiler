"""Example 1: a CPU-only Python workflow, instrumented with spans.

Four stages of ordinary CPU and memory work, each recorded as a span and each
followed by a check of its result:

    data:generate   build a synthetic dataset (seeded, so the same every run)
    compute:sort    sort it
    compute:primes  sieve primes
    io:serialize    JSON-encode and compress the results

    verify:sort / verify:primes / verify:roundtrip   re-check each result

On a Linux machine whose RAPL counters you can read, the report shows measured
CPU package and DRAM energy. First check that they are readable:

    python examples/cpu_workflow/workflow.py --check-rapl

then run it (the report is printed to stderr at the end):

    python examples/cpu_workflow/workflow.py --rounds 10

or under the profiler, which also records whole-program energy:

    agent-energy-profiler run --out-dir runs/cpu -- python examples/cpu_workflow/workflow.py --rounds 10

Needs only the core package: no GPU, model, network or third-party library.
Exit status: 0 on success, 1 if a result check fails (or, with --check-rapl,
if package or DRAM is not readable).
"""

import argparse
import bisect
import json
import math
import random
import time
import zlib

from agent_energy_profiler import Session


class CheckFailed(Exception):
	"""A stage produced a result that did not pass its check."""


def sieve(limit):
	flags = bytearray([1]) * (limit + 1)
	flags[0:2] = b"\x00\x00"
	for i in range(2, int(limit ** 0.5) + 1):
		if flags[i]:
			flags[i * i::i] = bytearray(len(flags[i * i::i]))
	return [i for i, f in enumerate(flags) if f]


# --- result checks: each uses a different method from the stage it checks ------

def is_prime(x):
	"""Trial division: slow, obviously correct, independent of the sieve."""
	return x >= 2 and all(x % d for d in range(2, math.isqrt(x) + 1))


def check_sorted(data, n, lowest, highest):
	if len(data) != n:
		raise CheckFailed(f"sort changed the number of items: {len(data)} != {n}")
	if (data[0], data[-1]) != (lowest, highest):
		raise CheckFailed("the sorted data does not start at the minimum and end at the maximum")
	if not all(a <= b for a, b in zip(data, data[1:])):
		raise CheckFailed("the data is not in non-decreasing order")


def check_primes(primes, limit):
	"""The sieve against trial division: every integer up to a bound, a spread
	sample of the primes it found, and every integer after the last one."""
	if not primes or primes[0] != 2 or primes[-1] > limit:
		raise CheckFailed("the prime list does not start at 2 or exceeds the limit")
	if any(b <= a for a, b in zip(primes, primes[1:])):
		raise CheckFailed("the primes are not strictly increasing")
	bound = min(limit, 20_000)
	found = set(primes[:bisect.bisect_right(primes, bound)])
	wrong = [x for x in range(bound + 1) if is_prime(x) != (x in found)]
	if wrong:
		raise CheckFailed(f"the sieve disagrees with trial division at {wrong[:5]}")
	for p in primes[::max(1, len(primes) // 200)]:
		if not is_prime(p):
			raise CheckFailed(f"{p} is in the prime list but is not prime")
	if any(is_prime(x) for x in range(primes[-1] + 1, limit + 1)):
		raise CheckFailed("the sieve missed a prime above its last one")


def check_roundtrip(blob, payload):
	if json.loads(zlib.decompress(blob)) != payload:
		raise CheckFailed("the compressed document does not decode to what was encoded")


# --- is RAPL readable here? -----------------------------------------------------

HINT = """\
CPU package and DRAM energy come from /sys/class/powercap/*/energy_uj, which
most Linux kernels make readable by root only. Nothing here changed that.
To read them without running the profiler as root, make the files readable
until the next reboot (this lets every local user read the machine's energy
counters; undo it afterwards):

    sudo find /sys/class/powercap -name energy_uj -exec chmod a+r {} +
    sudo find /sys/class/powercap -name energy_uj -exec chmod go-r {} +   # undo

See examples/cpu_workflow/README.md."""


def _read_uj(path):
	"""(microjoules, None) or (None, why it could not be read)."""
	try:
		with open(path) as f:
			return int(f.read().strip()), None
	except PermissionError:
		return None, "permission denied"
	except (OSError, ValueError) as e:
		return None, getattr(e, "strerror", None) or type(e).__name__


def check_rapl(pause_s=0.2):
	"""Print which RAPL counters this user can read. Returns 0 when CPU package
	and DRAM can both be measured, else 1. Reads two samples of every zone."""
	from agent_energy_profiler import attribution
	from agent_energy_profiler.hardware import rapl

	paths = rapl.discover_zones()
	if not paths:
		print("No RAPL zones found under /sys/class/powercap or amd_energy hwmon.\n"
		      "Expected on WSL2, most VMs and containers, and kernels without the driver.\n"
		      "CPU package and DRAM will be reported as n/a (never as 0).")
		return 1
	first = [_read_uj(p) for p in paths]
	time.sleep(pause_s)
	second = [_read_uj(p) for p in paths]
	names = rapl.column_names(paths)
	cols = {n: [a[0], b[0]] for n, a, b in zip(names, first, second)}
	why = {n: a[1] or b[1] for n, a, b in zip(names, first, second)}
	package, core, dram, excluded = attribution.classify_rapl_sources(cols)

	def line(domain, group):
		if not group:
			return f"  {domain:<12} not present on this host", False
		bad = [n for n, v in group.items() if v[0] is None or v[1] is None]
		if bad:
			return (f"  {domain:<12} NOT READABLE: {', '.join(bad)} "
			        f"({why[bad[0]] or 'no value'})"), False
		advancing = all(v[1] >= v[0] for v in group.values())
		return (f"  {domain:<12} readable via {', '.join(group)}"
		        f"{'' if advancing else '  (value went down between reads)'}"), True

	print(f"{len(paths)} RAPL zone(s) found; two reads {pause_s:g} s apart:")
	ok = {}
	for domain, group in (("cpu_package", package), ("dram", dram)):
		text, ok[domain] = line(domain, group)
		print(text)
	for record in excluded:
		print(f"  not used: {record['column']} ({record['reason'].replace('_', ' ')}; "
		      f"the same domain is read from {', '.join(record['same_domain_as'])})")
	print(f"  (core, uncore and psys are not added to any total: {len(core)} core zone(s) seen)")
	if all(ok.values()):
		print("\nOK: CPU package and DRAM will be reported as measured.")
		return 0
	print("\nNot complete: the missing domain(s) will be reported as n/a, never as 0.\n")
	print(HINT)
	return 1


# --- the workflow ----------------------------------------------------------------

def main():
	ap = argparse.ArgumentParser(description=__doc__,
	                             formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument("--out-dir", default=None,
	                help="run directory when run on its own (default: a new "
	                     "agent-energy-profiler-runs/cpu_workflow-<timestamp>/)")
	ap.add_argument("--scale", type=float, default=1.0,
	                help="size of each round's data (1.0 sorts 1,000,000 numbers and sieves "
	                     "to 4,000,000)")
	ap.add_argument("--rounds", type=int, default=1,
	                help="how many times to repeat the pipeline. A round is short; use "
	                     "this to lengthen the run, not --scale, which also grows memory")
	ap.add_argument("--check-rapl", action="store_true",
	                help="only report whether CPU package and DRAM counters are readable")
	args = ap.parse_args()
	if args.check_rapl:
		raise SystemExit(check_rapl())
	if args.rounds < 1:
		ap.error("--rounds must be at least 1")
	n = int(1_000_000 * args.scale)
	limit = n * 4

	# On its own: a sampler, the default (conservative) mode and a report at the
	# end. Under `agent-energy-profiler run`: run's sampler, mode and report.
	with Session.profile("cpu_workflow", out_dir=args.out_dir,
	                     attributes={"example": "cpu_workflow", "scale": args.scale,
	                                 "rounds": args.rounds}) as session:
		with session.span("pipeline:run"):
			for _ in range(args.rounds):
				with session.span("data:generate") as s:
					rng = random.Random(42)
					data = [rng.random() for _ in range(n)]
					lowest, highest = min(data), max(data)
					s.set_attribute("n_items", n)
				with session.span("compute:sort"):
					data.sort()
				with session.span("compute:primes") as s:
					primes = sieve(limit)
					s.set_attribute("n_primes", len(primes))
				with session.span("io:serialize") as s:
					payload = {"head": data[:1000], "primes": primes[:5000]}
					blob = zlib.compress(json.dumps(payload).encode(), 6)
					s.set_attribute("bytes", len(blob))
				with session.span("verify:sort"):
					check_sorted(data, n, lowest, highest)
				with session.span("verify:primes"):
					check_primes(primes, limit)
				with session.span("verify:roundtrip"):
					check_roundtrip(blob, payload)
	print(f"done: {args.rounds} round(s); {n} items sorted, {len(primes)} primes, "
	      f"{len(blob)} bytes compressed; all checks passed")
	print(f"run directory: {session.out_dir}")


if __name__ == "__main__":
	try:
		main()
	except CheckFailed as e:
		raise SystemExit(f"check failed: {e}")
