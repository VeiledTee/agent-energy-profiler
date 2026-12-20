"""Clock domains: which timestamps can be compared with which.

Spans and the hardware timeline are written by different processes (the
measured program, the sampler, `agent-energy-profiler run`). Both record two
clocks:

  wall       time.time(): human-readable, but time synchronisation can step
             it, backwards too (seen under WSL2: ~0.7 s every ~32 s);
  monotonic  time.monotonic_ns(): never stepped. On Linux every process of
             one boot reads the same CLOCK_MONOTONIC, unless it runs in a
             different time namespace (which can offset it).

A monotonic stamp is only comparable with another one from the same domain,
named here as linux:<boot id>:<time namespace>. A recording that declares the
same domain on both sides is aligned on the monotonic clock; anything else
keeps the wall-clock interpretation it always had (docs/SCHEMA_V2.md,
"Clocks").
"""

import os
import sys
import time

WALL = "wall"
MONOTONIC = "monotonic"
#: the sampler's monotonic column in power.csv (integer nanoseconds)
COLUMN = "t_mono_ns"

_PROVENANCE = None


def _read(path):
	try:
		with open(path) as f:
			return f.read().strip() or None
	except OSError:
		return None


def monotonic_domain():
	"""This process's monotonic clock domain id, or None where none can be named.

	None off Linux, or when the boot id is unreadable: such stamps are never
	used for alignment.
	"""
	if not sys.platform.startswith("linux"):
		return None
	boot = _read("/proc/sys/kernel/random/boot_id")
	if boot is None:
		return None
	try:
		namespace = os.readlink("/proc/self/ns/time")
	except OSError:
		# a kernel without time namespaces (before 5.6) cannot offset the clock
		namespace = "time:none"
	return f"linux:{boot}:{namespace}"


def provenance():
	"""What this process's timestamps are (recorded in session_start and in
	the sampler's sidecar)."""
	global _PROVENANCE
	if _PROVENANCE is None:
		try:
			implementation = time.get_clock_info("monotonic").implementation
		except Exception:
			implementation = None
		_PROVENANCE = {
			"wall": {"source": "time.time"},
			"monotonic": {"source": "time.monotonic_ns", "implementation": implementation,
			              "domain": monotonic_domain()},
		}
	return {k: dict(v) for k, v in _PROVENANCE.items()}


def domain_of(clock):
	"""The monotonic domain id a recorded clock block declares, or None."""
	if not isinstance(clock, dict):
		return None
	mono = clock.get("monotonic")
	domain = mono.get("domain") if isinstance(mono, dict) else None
	return domain if isinstance(domain, str) and domain else None


def load_column(path):
	"""The power.csv monotonic column: (present, [int ns or None per row]).

	Rows are the ones attribution.load_power keeps (a non-empty first cell),
	in the same order, so index i is the same row in both.
	"""
	import csv
	values = []
	with open(path) as f:
		r = csv.reader(f)
		header = next(r, [])
		if COLUMN not in header:
			return False, []
		k = header.index(COLUMN)
		for row in r:
			if not row or not row[0]:
				continue
			cell = row[k] if k < len(row) else ""
			try:
				values.append(int(cell) if cell else None)
			except ValueError:
				values.append(None)
	return True, values


def column_problem(present, values, n_rows):
	"""Why a monotonic column cannot be aligned on (None when it can)."""
	if not present:
		return f"power.csv has no {COLUMN} column"
	if len(values) != n_rows:
		return f"{COLUMN} has {len(values)} values for {n_rows} rows"
	missing = sum(1 for v in values if v is None)
	if missing:
		return f"{missing} row(s) have no {COLUMN} value"
	back = sum(1 for a, b in zip(values, values[1:]) if b < a)
	if back:
		return f"{COLUMN} decreases {back} time(s), which a monotonic clock cannot do"
	return None


def choose(span_clock, timeline_clock, problem=None):
	"""How spans and the timeline are aligned.

	Returns None for a recording in which neither side declares its clocks
	(everything written before monotonic alignment: interpreted on the wall
	clock exactly as before). Otherwise {"clock", "domain", "reason"}.

	Raises ValueError when both sides declare a monotonic domain and the
	stamps still cannot be compared: different domains (another boot or time
	namespace), or a timeline whose monotonic column is unusable. Falling
	back to the wall clock there would hide the problem.
	"""
	if span_clock is None and timeline_clock is None:
		return None
	s, t = domain_of(span_clock), domain_of(timeline_clock)
	if s and t:
		if s != t:
			raise ValueError(
				f"the spans and the hardware timeline were recorded in different monotonic "
				f"clock domains ({s} vs {t}: another boot or time namespace); their "
				f"timestamps cannot be compared, so no energy is attributed")
		if problem:
			raise ValueError(f"the hardware timeline's monotonic timestamps are unusable "
			                 f"({problem}); no energy is attributed")
		return {"clock": MONOTONIC, "domain": s,
		        "reason": "spans and timeline declare the same monotonic clock domain"}
	if span_clock is None:
		why = "the spans declare no clock domain (recorded before monotonic alignment)"
	elif timeline_clock is None:
		why = "the timeline declares no clock domain (recorded before monotonic alignment)"
	else:
		why = "no monotonic clock domain could be named on this platform"
	return {"clock": WALL, "domain": None, "reason": why}


# --------------------------------------------------------------------------
# clock rate: CLOCK_MONOTONIC against CLOCK_MONOTONIC_RAW
# --------------------------------------------------------------------------
#
# Detection only. CLOCK_MONOTONIC follows the kernel's frequency setting
# (NTP slewing, or a mis-set tick: seen under WSL2); CLOCK_MONOTONIC_RAW does
# not. When the two disagree over a long enough interval, every duration
# measured on CLOCK_MONOTONIC, and so every power x duration estimate, is off by
# that fraction. Nothing here corrects or rescales a value, and attribution
# keeps matching on CLOCK_MONOTONIC.

#: relative disagreement (|monotonic / raw - 1|) that is reported: 0.1%. A
#: warning threshold, not an accuracy guarantee: smaller disagreements are
#: not claimed to be harmless, and agreement of the two clocks says nothing
#: about either clock against true time.
RATE_THRESHOLD = 0.001
#: the shortest interval between the two observations that is judged. Over a
#: shorter one the pairing error and scheduling jitter are not small against
#: the threshold; the figure is still recorded, marked `too_short`.
RATE_MIN_INTERVAL_S = 10.0
RATE_OK, RATE_DISCREPANCY = "ok", "discrepancy"
RATE_TOO_SHORT, RATE_UNAVAILABLE = "too_short", "unavailable"
RATE_INDETERMINATE, RATE_INCOMPLETE = "indeterminate", "incomplete"
RATE_CLOCKS = {"monotonic": "CLOCK_MONOTONIC", "raw": "CLOCK_MONOTONIC_RAW"}


def rate_observation(attempts=5):
	"""One closely paired reading of CLOCK_MONOTONIC and CLOCK_MONOTONIC_RAW.

	CLOCK_MONOTONIC is read before and after the RAW clock; of `attempts`
	tries the one with the smallest bracket is kept, and `monotonic_ns` is the
	middle of that bracket (`pair_gap_ns` is its width: the most the two
	readings can be apart in time). Returns {"monotonic_ns", "raw_ns",
	"pair_gap_ns"}, or {"unavailable": reason}: off Linux, or where the RAW
	clock does not exist or cannot be read.
	"""
	if not sys.platform.startswith("linux"):
		return {"unavailable": f"CLOCK_MONOTONIC_RAW is read on Linux only (platform {sys.platform})"}
	raw_id = getattr(time, "CLOCK_MONOTONIC_RAW", None)
	if raw_id is None or not hasattr(time, "clock_gettime_ns"):
		return {"unavailable": "this Python does not expose CLOCK_MONOTONIC_RAW"}
	best = None
	for _ in range(max(1, attempts)):
		try:
			a = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
			r = time.clock_gettime_ns(raw_id)
			b = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
		except (OSError, ValueError) as e:
			return {"unavailable": f"CLOCK_MONOTONIC_RAW could not be read ({e})"}
		if best is None or b - a < best[0]:
			best = (b - a, (a + b) // 2, r)
	return {"monotonic_ns": best[1], "raw_ns": best[2], "pair_gap_ns": best[0]}


def _int(v):
	return isinstance(v, int) and not isinstance(v, bool)


def _observation_problem(obs):
	if not isinstance(obs, dict):
		return "not recorded"
	if "unavailable" in obs:
		return str(obs["unavailable"])
	if not all(_int(obs.get(k)) for k in ("monotonic_ns", "raw_ns", "pair_gap_ns")) \
			or obs["pair_gap_ns"] < 0:
		return "malformed observation"
	return None


def rate_assessment(start, end, domain=None, threshold=RATE_THRESHOLD,
                    min_interval_s=RATE_MIN_INTERVAL_S):
	"""Whether CLOCK_MONOTONIC and CLOCK_MONOTONIC_RAW ran at the same rate
	between two observations (rate_observation results; None for one never
	recorded).

	The result always names its `status`:

	  ok             the clocks agree within the threshold (and the pairing
	                 uncertainty): not a statement about accuracy
	  discrepancy    they differ by more than the threshold and by more than
	                 the pairing uncertainty: durations and power x duration
	                 estimates may be biased by about that fraction
	  too_short      the interval is under `min_interval_s`: the figure is
	                 recorded but not judged
	  indeterminate  they differ by more than the threshold, but by no more
	                 than what the pairing gaps could explain
	  unavailable    the RAW clock could not be read (reason given), or an
	                 observation is malformed
	  incomplete     an observation was never recorded (e.g. the session
	                 ended without a session_end record)

	`discrepancy` is signed: monotonic / raw - 1, so +0.034 means CLOCK_MONOTONIC
	ran 3.4% fast and durations on it are 3.4% too long. `uncertainty` is
	(both pairing gaps) / the interval: the most the pairing alone can move it.
	"""
	out = {"status": None, "threshold": threshold, "min_interval_s": min_interval_s,
	       "clocks": dict(RATE_CLOCKS, domain=domain), "reason": None,
	       "interval_s": None, "interval_monotonic_s": None, "discrepancy": None,
	       "uncertainty": None}
	problems = [(n, _observation_problem(o)) for n, o in (("start", start), ("end", end))]
	problems = [(n, p) for n, p in problems if p]
	if problems:
		name, why = problems[0]
		out["status"] = RATE_INCOMPLETE if why == "not recorded" else RATE_UNAVAILABLE
		out["reason"] = f"{name} observation: {why}"
		return out
	d_raw = (end["raw_ns"] - start["raw_ns"]) / 1e9
	d_mono = (end["monotonic_ns"] - start["monotonic_ns"]) / 1e9
	out["interval_s"], out["interval_monotonic_s"] = d_raw, d_mono
	if d_raw <= 0 or d_mono < 0:
		out["status"] = RATE_UNAVAILABLE
		out["reason"] = "the observations are not in time order"
		return out
	disc = d_mono / d_raw - 1.0
	unc = (start["pair_gap_ns"] + end["pair_gap_ns"]) / 1e9 / d_raw
	out["discrepancy"], out["uncertainty"] = disc, unc
	if d_raw < min_interval_s:
		out["status"] = RATE_TOO_SHORT
		out["reason"] = (f"observed over {d_raw:.3g} s, less than the {min_interval_s:g} s "
		                 f"needed to judge a rate")
	elif abs(disc) <= threshold:
		out["status"] = RATE_OK
		out["reason"] = f"within {threshold:.3%} over {d_raw:.3g} s"
	elif abs(disc) <= unc:
		out["status"] = RATE_INDETERMINATE
		out["reason"] = (f"differs by {disc:+.3%}, but the pairing gaps alone could explain "
		                 f"±{unc:.3%}")
	else:
		out["status"] = RATE_DISCREPANCY
		out["reason"] = (f"CLOCK_MONOTONIC ran {abs(disc):.3%} "
		                 f"{'fast' if disc > 0 else 'slow'} against CLOCK_MONOTONIC_RAW over "
		                 f"{d_raw:.3g} s")
	return out


def measure_rate(seconds=RATE_MIN_INTERVAL_S):
	"""Check this host now: observe, wait `seconds`, observe, assess. For a
	one-off look at a machine (`python -c 'from agent_energy_profiler import
	clocks; print(clocks.measure_rate(60))'`); sessions record their own."""
	first = rate_observation()
	time.sleep(max(0.0, seconds))
	return rate_assessment(first, rate_observation(), domain=monotonic_domain())


def span_monotonic(span):
	"""(start, end) in monotonic seconds from a span's ns stamps, or (None, None)."""
	a, b = span.get("start_monotonic_ns"), span.get("end_monotonic_ns")
	if isinstance(a, int) and isinstance(b, int) and not isinstance(a, bool) \
			and not isinstance(b, bool):
		return a / 1e9, b / 1e9
	return None, None
