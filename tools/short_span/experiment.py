"""Short-operation feasibility experiment (not part of the package).

Asks what the profiler can and cannot say about operations from ~1 ms to
~10 s on one host, using real work, not sleeps:

  gpu op   fp16 matrix multiplies on the GPU, then torch.cuda.synchronize()
  cpu op   a SHA-256 chain on the CPU; the GPU does nothing

Both kinds are calibrated to the same target durations. Parts:

  overhead     empty-span cost with a running sampler; bare vs spanned
               short CPU ops (paired, interleaved)
  sampler      op durations with no sampler, a 10 Hz and a 50 Hz sampler;
               the sampler's CPU time and row timing
  cadence      how often the driver's averaged power value (GetPowerUsage)
               actually changes, polled at ~1 kHz in a separate process
  trials       for each repetition, sampler rate and design, one Session in
               `sampled` mode (the mode `auto` selects on this host, whose
               disturbance verdict is DISTURBED; `direct` is never used):
                 interleaved  gpu, cpu, gpu, cpu ... back to back: can the
                              per-span estimate tell the two kinds apart?
                 blocked      all gpu ops, then all cpu ops (order
                              alternating per repetition), each block
                              bracketed by two energy-counter reads taken
                              by this script: a counter-measured energy
                              per op over windows of >= ~6 s
               Interleaved conditions are bracketed by two counter reads too
               (long-window counter vs integrated power).

Counter reads by this script: two per block or condition, <= ~0.2 Hz. The
sampler reads the counter at its first and final row only (counter_hz=0).
Milestone 4 found no detectable effect of 1 Hz counter reads on this host.

Nothing here measures accuracy: there is no external meter. The counter is a
reference for comparison, not ground truth.

Usage (an interpreter with torch + CUDA + nvidia-ml-py; the package is
imported from src/):
  build/venv-rag/bin/python tools/short_span/experiment.py --out build/short_span/raw
Then tools/short_span/analyze.py.
"""

import argparse
import hashlib
import json
import math
import os
import platform
import random
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "src"))

from agent_energy_profiler import __version__, attribution_v2, brief  # noqa: E402
from agent_energy_profiler.sampling import Sampler  # noqa: E402
from agent_energy_profiler.session import Session  # noqa: E402

DURATIONS = (0.002, 0.005, 0.02, 0.05, 0.2, 0.5, 2.0, 5.0)


# ---------------------------------------------------------------- workloads

class Work:
	"""Calibrated GPU and CPU operations."""

	def __init__(self, matrix=2048):
		import torch
		self.torch = torch
		self.a = torch.randn(matrix, matrix, device="cuda", dtype=torch.float16)
		self.b = torch.randn(matrix, matrix, device="cuda", dtype=torch.float16)
		self.c = torch.empty_like(self.a)
		self.matrix = matrix
		self.per_mm = None
		self.per_hash = None

	def gpu(self, k):
		mm, a, b, c = self.torch.mm, self.a, self.b, self.c
		for _ in range(k):
			mm(a, b, out=c)
		self.torch.cuda.synchronize()

	def cpu(self, k):
		h = b"x" * 32
		sha = hashlib.sha256
		for _ in range(k):
			h = sha(h).digest()
		return h

	def calibrate(self):
		"""Seconds per matmul and per hash, at sustained load."""
		self.gpu(2000)                                  # clocks up
		t = time.perf_counter(); self.gpu(4000); self.per_mm = (time.perf_counter() - t) / 4000
		t = time.perf_counter(); self.cpu(400_000); self.per_hash = (time.perf_counter() - t) / 400_000
		return {"matrix": self.matrix, "dtype": "float16", "s_per_matmul": self.per_mm,
		        "s_per_hash": self.per_hash}

	def iterations(self, kind, seconds):
		per = self.per_mm if kind == "gpu" else self.per_hash
		return max(1, round(seconds / per))

	def run(self, kind, k):
		return self.gpu(k) if kind == "gpu" else self.cpu(k)


# --------------------------------------------------------------------- NVML

class Nvml:
	def __init__(self):
		import pynvml
		self.n = pynvml
		pynvml.nvmlInit()
		self.h = pynvml.nvmlDeviceGetHandleByIndex(0)

	def energy_mj(self):
		"""(wall time before, wall time after, counter mJ)."""
		t0 = time.time()
		e = self.n.nvmlDeviceGetTotalEnergyConsumption(self.h)
		return t0, time.time(), e

	def power_w(self):
		return self.n.nvmlDeviceGetPowerUsage(self.h) / 1000.0

	def temperature(self):
		return self.n.nvmlDeviceGetTemperature(self.h, 0)

	def pstate(self):
		return self.n.nvmlDeviceGetPerformanceState(self.h)

	def describe(self):
		n, h = self.n, self.h
		name = n.nvmlDeviceGetName(h)
		drv = n.nvmlSystemGetDriverVersion()
		dec = lambda v: v.decode() if isinstance(v, bytes) else v  # noqa: E731
		return {"name": dec(name), "driver_version": dec(drv),
		        "power_limit_mw": n.nvmlDeviceGetPowerManagementLimit(h)}

	def idle_power(self, seconds=5.0, hz=10.0):
		"""Averaged power (does not disturb the counter, M4) and P-states."""
		values, states = [], set()
		end = time.monotonic() + seconds
		while time.monotonic() < end:
			values.append(self.power_w())
			states.add(self.pstate())
			time.sleep(1.0 / hz)
		return {"median_w": statistics.median(values), "min_w": min(values),
		        "max_w": max(values), "pstates": sorted(states), "n": len(values)}


def rest(nvml, seconds, max_temp_c):
	time.sleep(seconds)
	t = nvml.temperature()
	if t >= max_temp_c:
		raise SystemExit(f"ABORT: GPU at {t} C (limit {max_temp_c} C)")
	return t


# ------------------------------------------------------------------ helpers

def write_json(path, data):
	with open(path, "w") as f:
		json.dump(data, f, indent=2)
		f.write("\n")


def proc_cpu_s(pid):
	"""utime + stime of a process, in seconds, from /proc."""
	with open(f"/proc/{pid}/stat") as f:
		fields = f.read().rsplit(")", 1)[1].split()
	ticks = os.sysconf("SC_CLK_TCK")
	return (int(fields[11]) + int(fields[12])) / ticks


def timed(fn, *args):
	t = time.perf_counter()
	fn(*args)
	return time.perf_counter() - t


def summary(xs):
	xs = sorted(xs)
	q = lambda p: xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))]  # noqa: E731
	return {"n": len(xs), "median": q(0.5), "p05": q(0.05), "p95": q(0.95),
	        "p99": q(0.99), "mean": statistics.fmean(xs),
	        "stdev": statistics.stdev(xs) if len(xs) > 1 else 0.0}


# ----------------------------------------------------------------- overhead

def part_overhead(work, out):
	res = {}
	# empty span, sampled mode, sampler running (as Session.profile)
	d = os.path.join(out, "overhead_empty")
	os.makedirs(d, exist_ok=True)
	sampler = Sampler(os.path.join(d, "power.csv"), hz=10, counter_hz=0)
	with Session(os.path.join(d, "spans.jsonl"), mode="sampled", sampler=sampler,
	             overwrite=True) as s:
		means = []
		for _ in range(5):
			n = 20000
			t = time.perf_counter()
			for _ in range(n):
				with s.span("empty"):
					pass
			means.append((time.perf_counter() - t) / n)
	res["empty_span_s"] = {"per_repeat_mean_s": means, "median_of_means_s": statistics.median(means),
	                       "mode": "sampled", "sampler_hz": 10}

	# bare vs spanned CPU and GPU ops, alternating, same session
	d = os.path.join(out, "overhead_paired")
	os.makedirs(d, exist_ok=True)
	sampler = Sampler(os.path.join(d, "power.csv"), hz=10, counter_hz=0)
	paired = []
	with Session(os.path.join(d, "spans.jsonl"), mode="sampled", sampler=sampler,
	             overwrite=True) as s:
		for kind in ("cpu", "gpu"):
			for target in (0.002, 0.005, 0.02, 0.05):
				k = work.iterations(kind, target)
				n = min(300, math.ceil(4.0 / target))
				bare, spanned = [], []
				for i in range(n):
					order = (0, 1) if i % 2 == 0 else (1, 0)
					for which in order:
						if which == 0:
							bare.append(timed(work.run, kind, k))
						else:
							t = time.perf_counter()
							with s.span(f"{kind}:{target * 1000:g}ms"):
								work.run(kind, k)
							spanned.append(time.perf_counter() - t)
				paired.append({"kind": kind, "target_s": target, "iterations": k,
				               "bare_s": summary(bare), "spanned_s": summary(spanned)})
	res["paired"] = paired
	return res


# ------------------------------------------------------------------ sampler

def part_sampler(work, nvml, out, seed, max_temp_c):
	rng = random.Random(seed)
	conds = [None, 10.0, 50.0]
	results = []
	for rep in range(3):
		order = conds[:]
		rng.shuffle(order)
		for hz in order:
			rest(nvml, 2.0, max_temp_c)
			d = os.path.join(out, f"sampler_r{rep}_{'none' if hz is None else int(hz)}")
			os.makedirs(d, exist_ok=True)
			sampler = None
			if hz is not None:
				sampler = Sampler(os.path.join(d, "power.csv"), hz=hz, counter_hz=0).start()
				cpu0, w0 = proc_cpu_s(sampler._proc.pid), time.monotonic()
			durations = {}
			for kind in ("cpu", "gpu"):
				for target in (0.002, 0.02):
					k = work.iterations(kind, target)
					n = 400 if target < 0.01 else 100
					durations[f"{kind}@{target}"] = summary([timed(work.run, kind, k)
					                                         for _ in range(n)])
			row = {"rep": rep, "sampler_hz": hz, "durations_s": durations}
			if sampler is not None:
				row["sampler_cpu_s"] = proc_cpu_s(sampler._proc.pid) - cpu0
				row["wall_s"] = time.monotonic() - w0
				sampler.stop()
				ts = []
				with open(os.path.join(d, "power.csv")) as f:
					next(f)
					for line in f:
						ts.append(float(line.split(",", 1)[0]))
				row["row_interval_s"] = summary([b - a for a, b in zip(ts, ts[1:])])
			results.append(row)
	return results


# ------------------------------------------------------------------ cadence

POLLER = r"""
import sys, time, json, pynvml
pynvml.nvmlInit(); h = pynvml.nvmlDeviceGetHandleByIndex(0)
end = time.monotonic() + float(sys.argv[1]); out = []
last = None
while time.monotonic() < end:
    t = time.monotonic(); v = pynvml.nvmlDeviceGetPowerUsage(h)
    out.append((t, v)); time.sleep(0.001)
json.dump(out, open(sys.argv[2], "w"))
"""


def part_cadence(work, out, max_temp_c, nvml):
	"""How often GetPowerUsage changes: idle, then 50 ms gpu / 50 ms cpu."""
	res = {}
	for name in ("idle", "alternating_50ms"):
		rest(nvml, 3.0, max_temp_c)
		path = os.path.join(out, f"cadence_{name}.json")
		p = subprocess.Popen([sys.executable, "-c", POLLER, "4.0", path])
		if name == "alternating_50ms":
			kg, kc = work.iterations("gpu", 0.05), work.iterations("cpu", 0.05)
			end = time.monotonic() + 4.3
			while time.monotonic() < end:
				work.gpu(kg)
				work.cpu(kc)
		p.wait()
		with open(path) as f:
			reads = json.load(f)
		changes = [t for (t, v), (_, pv) in zip(reads[1:], reads) if v != pv]
		res[name] = {"reads": len(reads), "read_hz": len(reads) / (reads[-1][0] - reads[0][0]),
		             "value_changes": len(changes),
		             "change_interval_s": summary([b - a for a, b in zip(changes, changes[1:])])
		             if len(changes) > 2 else None}
	return res


# ------------------------------------------------------------------- trials

def n_ops(target, seconds=6.0):
	return max(3, math.ceil(seconds / target))


def run_session(work, nvml, out, rep, hz, design, durations, rng, max_temp_c, rest_s):
	d = os.path.join(out, f"trial_r{rep}_{int(hz)}hz_{design}")
	os.makedirs(d, exist_ok=True)
	refs = []
	order = list(durations)
	rng.shuffle(order)
	baseline = nvml.idle_power(3.0)
	sampler = Sampler(os.path.join(d, "power.csv"), hz=hz, counter_hz=0)
	session = Session(os.path.join(d, "spans.jsonl"), mode="sampled", sampler=sampler,
	                  overwrite=True, attributes={"rep": rep, "hz": hz, "design": design})
	with session as s:
		for target in order:
			temp = rest(nvml, rest_s, max_temp_c)
			n = n_ops(target)
			ks = {kind: work.iterations(kind, target) for kind in ("gpu", "cpu")}
			attrs = {"target_s": target, "design": design}
			if design == "interleaved":
				r0 = nvml.energy_mj()
				for _ in range(n):
					for kind in ("gpu", "cpu"):
						with s.span(f"{kind}:{target * 1000:g}ms", attributes=dict(attrs, kind=kind)):
							work.run(kind, ks[kind])
				r1 = nvml.energy_mj()
				refs.append({"target_s": target, "design": design, "kind": "both", "n_ops": 2 * n,
				             "start": r0, "end": r1, "temp_c_before": temp})
			else:
				kinds = ("gpu", "cpu") if rep % 2 == 0 else ("cpu", "gpu")
				for kind in kinds:
					r0 = nvml.energy_mj()
					for _ in range(n):
						with s.span(f"{kind}:{target * 1000:g}ms", attributes=dict(attrs, kind=kind)):
							work.run(kind, ks[kind])
					r1 = nvml.energy_mj()
					refs.append({"target_s": target, "design": design, "kind": kind, "n_ops": n,
					             "start": r0, "end": r1, "temp_c_before": temp})
		final_temp = nvml.temperature()
	attribution_v2.attribute_run(os.path.join(d, "spans.jsonl"), os.path.join(d, "attributed"),
	                             power=os.path.join(d, "power.csv"))
	with open(os.path.join(d, "brief.txt"), "w") as f:
		f.write(brief.render(brief.build(os.path.join(d, "attributed"))))
	write_json(os.path.join(d, "refs.json"), {"rep": rep, "hz": hz, "design": design,
	                                          "order": order, "idle_before": baseline,
	                                          "final_temp_c": final_temp, "refs": refs})
	return d


def main():
	ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
	ap.add_argument("--out", required=True)
	ap.add_argument("--reps", type=int, default=3)
	ap.add_argument("--hz", type=float, nargs="+", default=[10.0, 50.0])
	ap.add_argument("--durations", type=float, nargs="+", default=list(DURATIONS))
	ap.add_argument("--seed", type=int, default=20261124)
	ap.add_argument("--idle-max-w", type=float, default=40.0,
	                help="refuse to run if median idle board power is above this")
	ap.add_argument("--max-temp-c", type=int, default=83)
	ap.add_argument("--rest-s", type=float, default=3.0)
	ap.add_argument("--parts", nargs="+", default=["overhead", "sampler", "cadence", "trials"])
	args = ap.parse_args()
	os.makedirs(args.out, exist_ok=True)

	nvml = Nvml()
	idle = nvml.idle_power(5.0)
	meta = {"args": vars(args), "profiler_version": __version__, "gpu": nvml.describe(),
	        "host": {"platform": platform.platform(), "python": platform.python_version(),
	                 "cpu": platform.processor() or None},
	        "idle_check": idle, "started_unix_s": time.time()}
	if idle["median_w"] > args.idle_max_w:
		write_json(os.path.join(args.out, "meta.json"), dict(meta, aborted="gpu_busy"))
		print(f"GPU busy: median {idle['median_w']:.1f} W > {args.idle_max_w} W; "
		      f"no measurement taken", file=sys.stderr)
		return 3
	work = Work()
	import torch
	meta["torch"] = torch.__version__
	meta["calibration"] = work.calibrate()
	write_json(os.path.join(args.out, "meta.json"), meta)
	print("calibration", meta["calibration"], flush=True)

	rng = random.Random(args.seed)
	if "overhead" in args.parts:
		write_json(os.path.join(args.out, "overhead.json"), part_overhead(work, args.out))
		print("overhead done", flush=True)
	if "sampler" in args.parts:
		write_json(os.path.join(args.out, "sampler.json"),
		           part_sampler(work, nvml, args.out, args.seed, args.max_temp_c))
		print("sampler done", flush=True)
	if "cadence" in args.parts:
		write_json(os.path.join(args.out, "cadence.json"),
		           part_cadence(work, args.out, args.max_temp_c, nvml))
		print("cadence done", flush=True)
	if "trials" in args.parts:
		for rep in range(args.reps):
			plan = [(hz, design) for hz in args.hz for design in ("interleaved", "blocked")]
			rng.shuffle(plan)
			for hz, design in plan:
				d = run_session(work, nvml, args.out, rep, hz, design, args.durations, rng,
				                args.max_temp_c, args.rest_s)
				print("trial done", d, flush=True)
	meta["finished_unix_s"] = time.time()
	write_json(os.path.join(args.out, "meta.json"), meta)
	return 0


if __name__ == "__main__":
	sys.exit(main())
