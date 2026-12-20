"""Summaries of a short-span experiment (tools/short_span/experiment.py).

Reads the raw directory and writes summary.json and summary.md. Every number
comes from the raw files; nothing is measured here.

Definitions:
  est W          sum of estimates.gpu over a group's spans / sum of their
                 durations (the per-span estimate expressed as power)
  zero-sample    share of spans with no power row inside [start, end]
  counter W      this script's reference: counter difference between the two
                 reads bracketing a block (or an interleaved condition) /
                 the time between them. Measured, but not ground truth
  counter/int    counter energy / integrated sampled power over the same
                 bracket (long windows only)
  separation     est W of gpu ops / est W of cpu ops in the same condition;
                 1.0 means the estimate cannot tell the two kinds apart

Usage:
  python tools/short_span/analyze.py build/short_span/raw --out results/short_span
"""

import argparse
import bisect
import csv
import glob
import gzip
import io
import json
import os
import shutil
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "src"))

from agent_energy_profiler import attribution  # noqa: E402


SPAN_FIELDS = ("name", "kind", "target_s", "start_unix_s", "end_unix_s", "duration_s", "est_gpu_j")


def _open(path):
	"""A file, or its .gz copy (packed raw data)."""
	if os.path.exists(path):
		return open(path)
	return gzip.open(path + ".gz", "rt")


def load_power(path):
	ts, ws = [], []
	with _open(path) as f:
		header = next(f).strip().split(",")
		iw = header.index("gpu0_w")
		for line in f:
			cells = line.rstrip("\n").split(",")
			ts.append(float(cells[0]))
			ws.append(float(cells[iw]) if cells[iw] else None)
	return ts, ws


def load_spans(d):
	"""Attributed spans, from the full output or from a packed spans.csv.gz."""
	path = os.path.join(d, "attributed", "spans_attributed.jsonl")
	if os.path.exists(path):
		out = []
		with open(path) as f:
			for line in f:
				r = json.loads(line)
				if "span_id" in r:
					out.append(r)
		return out
	out = []
	with gzip.open(os.path.join(d, "spans.csv.gz"), "rt") as f:
		for r in csv.DictReader(f):
			est = float(r["est_gpu_j"]) if r["est_gpu_j"] else None
			out.append({"name": r["name"], "start_unix_s": float(r["start_unix_s"]),
			            "end_unix_s": float(r["end_unix_s"]), "duration_s": float(r["duration_s"]),
			            "attributes": {"kind": r["kind"], "target_s": float(r["target_s"])},
			            "estimates": {"gpu": {"energy_j": est}}})
	return out


def pack(raw, dest):
	"""Compact copy of a raw directory: enough for this script, ~1% of the size."""
	os.makedirs(dest, exist_ok=True)
	for name in ("meta", "overhead", "sampler", "cadence"):
		src = os.path.join(raw, f"{name}.json")
		if os.path.exists(src):
			shutil.copy(src, dest)
	for d in sorted(glob.glob(os.path.join(raw, "trial_*"))):
		out = os.path.join(dest, os.path.basename(d))
		os.makedirs(out, exist_ok=True)
		shutil.copy(os.path.join(d, "refs.json"), out)
		shutil.copy(os.path.join(d, "brief.txt"), out)
		shutil.copy(os.path.join(d, "power.csv.meta.json"), out)
		with open(os.path.join(d, "power.csv"), "rb") as f, \
		        gzip.GzipFile(os.path.join(out, "power.csv.gz"), "wb", mtime=0) as g:
			shutil.copyfileobj(f, g)
		with gzip.GzipFile(os.path.join(out, "spans.csv.gz"), "wb", mtime=0) as g, \
		        io.TextIOWrapper(g, newline="") as t:
			w = csv.writer(t)
			w.writerow(SPAN_FIELDS)
			for s in load_spans(d):
				a = s["attributes"]
				est = (s.get("estimates") or {}).get("gpu", {}).get("energy_j")
				w.writerow([s["name"], a["kind"], repr(a["target_s"]), repr(s["start_unix_s"]),
				            repr(s["end_unix_s"]), repr(s["duration_s"]),
				            "" if est is None else repr(est)])


def cv(xs):
	xs = [x for x in xs if x is not None]
	if len(xs) < 2 or statistics.fmean(xs) == 0:
		return None
	return statistics.stdev(xs) / statistics.fmean(xs)


def mid(read):
	t0, t1, _ = read
	return (t0 + t1) / 2


def analyze_trial(d):
	with open(os.path.join(d, "refs.json")) as f:
		refs = json.load(f)
	ts, ws = load_power(os.path.join(d, "power.csv"))
	spans = load_spans(d)
	rows = ts[1:]
	intervals = [b - a for a, b in zip(ts, ts[1:])]
	groups = {}
	for s in spans:
		a = s.get("attributes") or {}
		key = (a["target_s"], a["kind"])
		g = groups.setdefault(key, {"dur": [], "est": [], "samples": []})
		g["dur"].append(s["duration_s"])
		g["est"].append((s.get("estimates") or {}).get("gpu", {}).get("energy_j"))
		g["samples"].append(bisect.bisect_right(ts, s["end_unix_s"])
		                    - bisect.bisect_left(ts, s["start_unix_s"]))
	per = {}
	for (target, kind), g in groups.items():
		est_ok = [e for e in g["est"] if e is not None]
		dur = sum(g["dur"])
		per[(target, kind)] = {
			"n": len(g["dur"]),
			"duration_median_s": statistics.median(g["dur"]),
			"est_w": sum(est_ok) / dur if est_ok and len(est_ok) == len(g["est"]) else None,
			"est_j_per_op": statistics.fmean(est_ok) if est_ok else None,
			"zero_sample_share": sum(1 for n in g["samples"] if n == 0) / len(g["samples"]),
			"samples_median": statistics.median(g["samples"]),
			"est_j_sum": sum(est_ok),
		}
	ref_rows = []
	for r in refs["refs"]:
		e_j = (r["end"][2] - r["start"][2]) / 1000.0
		t0, t1 = mid(r["start"]), mid(r["end"])
		integ = attribution.integrate_gpu(ts, ws, t0, t1)
		ref_rows.append({"target_s": r["target_s"], "kind": r["kind"], "n_ops": r["n_ops"],
		                 "window_s": t1 - t0, "counter_j": e_j, "counter_w": e_j / (t1 - t0),
		                 "integrated_j": integ,
		                 "counter_over_integrated": e_j / integ if integ else None})
	return {"rep": refs["rep"], "hz": refs["hz"], "design": refs["design"],
	        "idle_before": refs["idle_before"], "final_temp_c": refs["final_temp_c"],
	        "row_interval_median_s": statistics.median(intervals) if intervals else None,
	        "groups": per, "refs": ref_rows, "n_rows": len(rows) + 1}


def build(raw):
	trials = [analyze_trial(d) for d in sorted(glob.glob(os.path.join(raw, "trial_*")))]
	out = {"trials": [], "conditions": []}
	for t in trials:
		out["trials"].append({k: v for k, v in t.items() if k not in ("groups", "refs")})
	targets = sorted({k[0] for t in trials for k in t["groups"]})
	hzs = sorted({t["hz"] for t in trials})
	for design in ("interleaved", "blocked"):
		for hz in hzs:
			for target in targets:
				ts = [t for t in trials if t["design"] == design and t["hz"] == hz]
				if not ts:
					continue
				row = {"design": design, "hz": hz, "target_s": target, "reps": len(ts)}
				for kind in ("gpu", "cpu"):
					g = [t["groups"].get((target, kind)) for t in ts]
					g = [x for x in g if x]
					row[kind] = {
						"n_per_rep": g[0]["n"] if g else None,
						"duration_median_s": statistics.median(x["duration_median_s"] for x in g),
						"est_w_per_rep": [x["est_w"] for x in g],
						"est_w_mean": statistics.fmean(x["est_w"] for x in g if x["est_w"] is not None),
						"est_w_cv": cv([x["est_w"] for x in g]),
						"est_j_per_op_mean": statistics.fmean(x["est_j_per_op"] for x in g),
						"zero_sample_share": statistics.fmean(x["zero_sample_share"] for x in g),
						"samples_median": statistics.median(x["samples_median"] for x in g),
					}
				row["separation_per_rep"] = [
					(t["groups"][(target, "gpu")]["est_w"] / t["groups"][(target, "cpu")]["est_w"])
					for t in ts if (target, "gpu") in t["groups"] and (target, "cpu") in t["groups"]
					and t["groups"][(target, "cpu")]["est_w"]]
				row["separation_mean"] = statistics.fmean(row["separation_per_rep"])
				refs = [r for t in ts for r in t["refs"] if r["target_s"] == target]
				if design == "blocked":
					for kind in ("gpu", "cpu"):
						rk = [r for r in refs if r["kind"] == kind]
						cw = [r["counter_w"] for r in rk]
						est = [t["groups"][(target, kind)]["est_j_sum"] for t in ts]
						cj = [r["counter_j"] for r in rk]
						row[kind].update({
							"counter_w_per_rep": cw, "counter_w_mean": statistics.fmean(cw),
							"counter_w_cv": cv(cw),
							"counter_j_per_op_mean": statistics.fmean(r["counter_j"] / r["n_ops"] for r in rk),
							"est_sum_over_counter": [e / c for e, c in zip(est, cj)],
							"counter_over_integrated": [r["counter_over_integrated"] for r in rk],
							"window_s_median": statistics.median(r["window_s"] for r in rk),
						})
					row["counter_separation_per_rep"] = [
						g["counter_w"] / c["counter_w"] for g, c in zip(
							[r for r in refs if r["kind"] == "gpu"],
							[r for r in refs if r["kind"] == "cpu"])]
					row["counter_separation_mean"] = statistics.fmean(row["counter_separation_per_rep"])
				else:
					est_total = [t["groups"][(target, "gpu")]["est_j_sum"]
					             + t["groups"][(target, "cpu")]["est_j_sum"] for t in ts]
					row["both"] = {
						"counter_w_per_rep": [r["counter_w"] for r in refs],
						"counter_w_cv": cv([r["counter_w"] for r in refs]),
						"est_sum_over_counter": [e / r["counter_j"] for e, r in zip(est_total, refs)],
						"counter_over_integrated": [r["counter_over_integrated"] for r in refs],
						"window_s_median": statistics.median(r["window_s"] for r in refs),
					}
				out["conditions"].append(row)
	for name in ("overhead", "sampler", "cadence", "meta"):
		p = os.path.join(raw, f"{name}.json")
		if os.path.exists(p):
			with open(p) as f:
				out[name] = json.load(f)
	return out


def fmt(x, spec=".2f"):
	return "n/a" if x is None else format(x, spec)


def ms(s):
	return f"{s * 1000:g} ms" if s < 1 else f"{s:g} s"


def lst(xs, spec=".3f"):
	return ", ".join(fmt(x, spec) for x in xs)


def markdown(s):
	L = []
	meta = s.get("meta", {})
	gpu = meta.get("gpu", {})
	L.append(f"# Short-span experiment: summary\n")
	L.append(f"GPU {gpu.get('name')}, driver {gpu.get('driver_version')}; "
	         f"{meta.get('host', {}).get('platform')}; Python {meta.get('host', {}).get('python')}, "
	         f"torch {meta.get('torch')}; profiler {meta.get('profiler_version')}. "
	         f"Idle check before start: median {fmt(meta.get('idle_check', {}).get('median_w'), '.1f')} W, "
	         f"P-states {meta.get('idle_check', {}).get('pstates')}.\n")
	cal = meta.get("calibration") or {}
	if cal:
		L.append(f"Calibration: {cal['matrix']}x{cal['matrix']} {cal['dtype']} matmul "
		         f"{cal['s_per_matmul'] * 1e6:.1f} us each; SHA-256 {cal['s_per_hash'] * 1e9:.0f} ns each.\n")

	ov = s.get("overhead")
	if ov:
		L.append("## Instrumentation overhead\n")
		e = ov["empty_span_s"]
		L.append(f"Empty span, `sampled` mode, 10 Hz sampler running: "
		         f"{e['median_of_means_s'] * 1e6:.1f} us per span (median of 5 x 20,000; "
		         f"repeats {lst([x * 1e6 for x in e['per_repeat_mean_s']], '.1f')} us).\n")
		L.append("| op | target | bare median | spanned median | difference | difference / target |")
		L.append("|---|---|---|---|---|---|")
		for p in ov["paired"]:
			b, sp = p["bare_s"]["median"], p["spanned_s"]["median"]
			L.append(f"| {p['kind']} | {ms(p['target_s'])} | {b * 1000:.3f} ms | {sp * 1000:.3f} ms | "
			         f"{(sp - b) * 1e6:+.1f} us | {(sp - b) / p['target_s'] * 100:+.2f}% |")
		L.append("")

	sm = s.get("sampler")
	if sm:
		L.append("## Sampler effect on the measured program\n")
		keys = sorted(sm[0]["durations_s"])
		L.append("Median op duration (ms) by sampler, mean over 3 repetitions; p99 in brackets.\n")
		L.append("| op | no sampler | 10 Hz | 50 Hz |")
		L.append("|---|---|---|---|")
		for k in keys:
			cells = []
			for hz in (None, 10.0, 50.0):
				rs = [r for r in sm if r["sampler_hz"] == hz]
				med = statistics.fmean(r["durations_s"][k]["median"] for r in rs) * 1000
				p99 = statistics.fmean(r["durations_s"][k]["p99"] for r in rs) * 1000
				cells.append(f"{med:.3f} ({p99:.3f})")
			L.append(f"| {k.replace('@', ' @ ')} s | " + " | ".join(cells) + " |")
		L.append("")
		L.append("| sampler | CPU time / wall time | row interval median | p99 |")
		L.append("|---|---|---|---|")
		for hz in (10.0, 50.0):
			rs = [r for r in sm if r["sampler_hz"] == hz]
			frac = statistics.fmean(r["sampler_cpu_s"] / r["wall_s"] for r in rs)
			med = statistics.fmean(r["row_interval_s"]["median"] for r in rs)
			p99 = statistics.fmean(r["row_interval_s"]["p99"] for r in rs)
			L.append(f"| {hz:g} Hz | {frac * 100:.2f}% of one core | {med * 1000:.1f} ms | {p99 * 1000:.1f} ms |")
		L.append("")

	cad = s.get("cadence")
	if cad:
		L.append("## How often averaged power changes\n")
		L.append("| load | poll rate | value changes | median interval between changes |")
		L.append("|---|---|---|---|")
		for k, v in cad.items():
			ci = v["change_interval_s"] or {}
			L.append(f"| {k} | {v['read_hz']:.0f} Hz | {v['value_changes']} in 4 s | "
			         f"{fmt(ci.get('median', None) and ci['median'] * 1000, '.1f')} ms |")
		L.append("")

	conds = s["conditions"]
	for design in ("interleaved", "blocked"):
		rows = [c for c in conds if c["design"] == design]
		if not rows:
			continue
		L.append(f"## Trials: {design}\n")
		if design == "interleaved":
			L.append("| sampler | target | gpu op median | cpu op median | zero-sample share | "
			         "samples/span (median) | gpu est W | cpu est W | separation (per rep) | "
			         "est sum / counter | counter / integrated |")
			L.append("|---|---|---|---|---|---|---|---|---|---|---|")
			for c in rows:
				g, p, b = c["gpu"], c["cpu"], c["both"]
				L.append(f"| {c['hz']:g} Hz | {ms(c['target_s'])} | {g['duration_median_s'] * 1000:.2f} ms | "
				         f"{p['duration_median_s'] * 1000:.2f} ms | "
				         f"{(g['zero_sample_share'] + p['zero_sample_share']) / 2 * 100:.0f}% | "
				         f"{g['samples_median']:g} | {g['est_w_mean']:.1f} | {p['est_w_mean']:.1f} | "
				         f"{c['separation_mean']:.2f} ({lst(c['separation_per_rep'], '.2f')}) | "
				         f"{lst(b['est_sum_over_counter'])} | {lst(b['counter_over_integrated'])} |")
		else:
			L.append("| sampler | target | kind | n/block | block s | counter W (per rep) | counter W CV | "
			         "est W | est W CV | est sum / counter | counter / integrated | zero-sample share |")
			L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
			for c in rows:
				for kind in ("gpu", "cpu"):
					k = c[kind]
					L.append(f"| {c['hz']:g} Hz | {ms(c['target_s'])} | {kind} | {k['n_per_rep']} | "
					         f"{k['window_s_median']:.1f} | {lst(k['counter_w_per_rep'], '.1f')} | "
					         f"{fmt(k['counter_w_cv'] and k['counter_w_cv'] * 100, '.1f')}% | "
					         f"{k['est_w_mean']:.1f} | {fmt(k['est_w_cv'] and k['est_w_cv'] * 100, '.1f')}% | "
					         f"{lst(k['est_sum_over_counter'])} | {lst(k['counter_over_integrated'])} | "
					         f"{k['zero_sample_share'] * 100:.0f}% |")
			L.append("")
			L.append("| sampler | target | counter separation (gpu W / cpu W) | estimate separation |")
			L.append("|---|---|---|---|")
			for c in rows:
				L.append(f"| {c['hz']:g} Hz | {ms(c['target_s'])} | {c['counter_separation_mean']:.2f} "
				         f"({lst(c['counter_separation_per_rep'], '.2f')}) | {c['separation_mean']:.2f} |")
		L.append("")
	L.append("## Sessions\n")
	L.append("| rep | sampler | design | idle W before | P-states | final temp | row interval |")
	L.append("|---|---|---|---|---|---|---|")
	for t in s["trials"]:
		L.append(f"| {t['rep']} | {t['hz']:g} Hz | {t['design']} | {t['idle_before']['median_w']:.1f} | "
		         f"{t['idle_before']['pstates']} | {t['final_temp_c']} C | "
		         f"{fmt(t['row_interval_median_s'] and t['row_interval_median_s'] * 1000, '.1f')} ms |")
	return "\n".join(L) + "\n"


def main():
	ap = argparse.ArgumentParser()
	ap.add_argument("raw")
	ap.add_argument("--out", required=True)
	ap.add_argument("--pack", default="", help="also write a compact copy of the raw data here")
	args = ap.parse_args()
	if args.pack:
		pack(args.raw, args.pack)
	s = build(args.raw)
	os.makedirs(args.out, exist_ok=True)
	with open(os.path.join(args.out, "summary.json"), "w") as f:
		json.dump(s, f, indent=1, default=str)
		f.write("\n")
	with open(os.path.join(args.out, "summary.md"), "w") as f:
		f.write(markdown(s))
	print(f"wrote {args.out}/summary.json, summary.md")


if __name__ == "__main__":
	main()
