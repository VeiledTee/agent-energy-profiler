"""examples/cpu_workflow: the example another developer runs on a Linux machine
with readable RAPL counters, and how its results are reported.

No test here depends on this machine having RAPL, or on how much energy any
operation uses: the workload is checked against known arithmetic, the span tree
against what the program must create, and the reports against hand-written
timelines whose joules are exact.
"""

import contextlib
import importlib.util
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agent_energy_profiler import attribution_v2, brief, report
from agent_energy_profiler.session import Session

from test_brief import BriefCase, rows

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "examples", "cpu_workflow", "workflow.py")


def load_example():
	spec = importlib.util.spec_from_file_location("cpu_workflow_example", SCRIPT)
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


W = load_example()


class TestWorkload(unittest.TestCase):

	def test_the_sieve_finds_the_known_prime_counts(self):
		# pi(10^4), pi(10^5), pi(10^6): standard published values
		for limit, count in ((10**4, 1229), (10**5, 9592), (10**6, 78498)):
			self.assertEqual(len(W.sieve(limit)), count, limit)

	def test_the_prime_check_accepts_a_correct_sieve(self):
		for limit in (2, 3, 100, 20_000, 50_000):
			W.check_primes(W.sieve(limit), limit)

	def test_the_prime_check_rejects_each_kind_of_wrong_answer(self):
		primes, limit = W.sieve(50_000), 50_000
		wrong = {
			"a composite": sorted(primes + [91]),
			"a missing prime": [p for p in primes if p != 97],
			"a missing last prime": primes[:-1],
			"above the limit": primes + [limit + 1],
			"not increasing": primes[:5] + [primes[3]] + primes[5:],
			"empty": [],
		}
		for name, bad in wrong.items():
			with self.assertRaises(W.CheckFailed, msg=name):
				W.check_primes(bad, limit)

	def test_the_sort_check(self):
		data = sorted([0.5, 0.25, 0.75, 0.125])
		W.check_sorted(data, 4, 0.125, 0.75)
		for bad, args in (([0.25, 0.125, 0.5, 0.75], (4, 0.125, 0.75)),     # unordered
		                  (data[:3], (4, 0.125, 0.75)),                      # lost an item
		                  (data, (4, 0.0, 0.75))):                           # wrong minimum
			with self.assertRaises(W.CheckFailed):
				W.check_sorted(bad, *args)

	def test_the_roundtrip_check(self):
		payload = {"head": [0.1, 0.2], "primes": [2, 3, 5]}
		blob = W.zlib.compress(json.dumps(payload).encode(), 6)
		W.check_roundtrip(blob, payload)
		with self.assertRaises(W.CheckFailed):
			W.check_roundtrip(blob, {"head": [0.1, 0.2], "primes": [2, 3, 7]})

	def test_the_data_is_the_same_every_time(self):
		first = [W.random.Random(42).random() for _ in range(3)]
		self.assertEqual(first, [W.random.Random(42).random() for _ in range(3)])


class Example(unittest.TestCase):

	def setUp(self):
		self._tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self._tmp.cleanup)
		self.d = self._tmp.name

	def run_example(self, *args, code=None):
		cmd = [sys.executable, SCRIPT, *args] if code is None else [sys.executable, "-c", code]
		return subprocess.run(cmd, capture_output=True, text=True, timeout=300, cwd=self.d)

	def spans(self, out):
		with open(os.path.join(out, "spans.jsonl")) as f:
			return [r for r in map(json.loads, f) if r.get("record_type") == "span"]


class TestRun(Example):

	STAGES = ["data:generate", "compute:sort", "compute:primes", "io:serialize"]
	CHECKS = ["verify:sort", "verify:primes", "verify:roundtrip"]

	def test_the_span_hierarchy(self):
		out = os.path.join(self.d, "a", "b", "run")                    # parents are created
		res = self.run_example("--scale", "0.02", "--rounds", "2", "--out-dir", out)
		self.assertEqual(res.returncode, 0, res.stderr)
		self.assertIn("all checks passed", res.stdout)
		self.assertIn(f"run directory: {out}", res.stdout)
		spans = self.spans(out)
		by_id = {s["span_id"]: s for s in spans}
		roots = [s for s in spans if s["parent_span_id"] is None]
		self.assertEqual([s["name"] for s in roots], ["pipeline:run"])
		children = [s["name"] for s in spans if s["parent_span_id"] == roots[0]["span_id"]]
		self.assertEqual(children, (self.STAGES + self.CHECKS) * 2)    # in order, two rounds
		self.assertEqual(len(spans), 1 + 2 * 7)
		for s in spans:                                                 # nothing nests deeper
			self.assertIn(by_id[s["parent_span_id"]]["name"] if s["parent_span_id"] else None,
			              (None, "pipeline:run"))
		self.assertTrue(all(s["status"] == "ok" for s in spans))
		# a child is inside its parent in time (monotonic stamps)
		root = roots[0]
		for s in spans:
			self.assertGreaterEqual(s["start_monotonic_ns"], root["start_monotonic_ns"])
			self.assertLessEqual(s["end_monotonic_ns"], root["end_monotonic_ns"])

	def test_the_output_directory_is_never_overwritten(self):
		out = os.path.join(self.d, "run")
		self.assertEqual(self.run_example("--scale", "0.02", "--out-dir", out).returncode, 0)
		again = self.run_example("--scale", "0.02", "--out-dir", out)
		self.assertNotEqual(again.returncode, 0)
		self.assertIn("FileExistsError", again.stderr)

	def test_the_default_directory_is_new_and_under_the_working_directory(self):
		res = self.run_example("--scale", "0.02")
		self.assertEqual(res.returncode, 0, res.stderr)
		runs = os.listdir(os.path.join(self.d, Session.PROFILE_RUNS_DIR))
		self.assertEqual(len(runs), 1)
		self.assertTrue(runs[0].startswith("cpu_workflow-"))

	def test_the_rounds_must_be_positive(self):
		res = self.run_example("--rounds", "0")
		self.assertNotEqual(res.returncode, 0)
		self.assertIn("--rounds must be at least 1", res.stderr)
		self.assertFalse(os.path.exists(os.path.join(self.d, Session.PROFILE_RUNS_DIR)))

	def test_a_failed_check_fails_the_run_and_marks_the_span(self):
		out = os.path.join(self.d, "run")
		code = (
			f"import sys; sys.path.insert(0, {os.path.dirname(SCRIPT)!r})\n"
			"import workflow\n"
			"def bad(*a):\n"
			"    raise workflow.CheckFailed('forced')\n"
			"workflow.check_sorted = bad\n"
			f"sys.argv = ['workflow.py', '--scale', '0.02', '--out-dir', {out!r}]\n"
			"try:\n"
			"    workflow.main()\n"
			"except workflow.CheckFailed as e:\n"
			"    raise SystemExit(f'check failed: {e}')\n")
		res = self.run_example(code=code)
		self.assertEqual(res.returncode, 1)
		self.assertIn("check failed: forced", res.stderr)
		self.assertNotIn("all checks passed", res.stdout)
		status = {s["name"]: s["status"] for s in self.spans(out)}
		self.assertNotEqual(status["verify:sort"], "ok")               # the failure is on record
		self.assertNotEqual(status["pipeline:run"], "ok")
		self.assertEqual(status["compute:sort"], "ok")

	def test_the_html_report_is_one_offline_file(self):
		out = os.path.join(self.d, "run")
		self.assertEqual(self.run_example("--scale", "0.02", "--out-dir", out).returncode, 0)
		html = os.path.join(self.d, "report.html")
		res = subprocess.run([sys.executable, "-m", "agent_energy_profiler", "report", out,
		                      "--html", html], capture_output=True, text=True, timeout=120)
		self.assertEqual(res.returncode, 0, res.stderr)
		with open(html, encoding="utf-8") as f:
			text = f.read()
		self.assertIn("pipeline:run", text)
		self.assertIn("compute:sort", text)
		self.assertFalse(re.search(r"<(?:script|link|img|iframe)\b[^>]*\b(?:src|href)\s*=\s*[\"']?"
		                           r"(?:https?:)?//", text, re.I), "loads something from the network")


class Rapl:
	"""A fake /sys/class/powercap for check_rapl: {path: [first read, second read]}
	where a value is microjoules or an error string."""

	PKG = "/sys/class/powercap/intel-rapl:0/energy_uj"
	DRAM = "/sys/class/powercap/intel-rapl:0:2/energy_uj"
	CORE = "/sys/class/powercap/intel-rapl:0:0/energy_uj"
	PKG_MMIO = "/sys/class/powercap/intel-rapl-mmio:0/energy_uj"
	DRAM_MMIO = "/sys/class/powercap/intel-rapl-mmio:0:0/energy_uj"
	NAMES = {PKG: "rapl_package-0_intel-rapl:0_uj", DRAM: "rapl_dram_intel-rapl:0:2_uj",
	         CORE: "rapl_core_intel-rapl:0:0_uj",
	         PKG_MMIO: "rapl_package-0_intel-rapl-mmio:0_uj",
	         DRAM_MMIO: "rapl_dram_intel-rapl-mmio:0:0_uj"}

	def __init__(self, reads):
		self.reads, self.calls = reads, {}

	def read(self, path):
		i = self.calls[path] = self.calls.get(path, -1) + 1
		value = self.reads[path][min(i, 1)]
		return (None, value) if isinstance(value, str) else (value, None)


class TestCheckRapl(unittest.TestCase):

	def check(self, reads):
		fake = Rapl(reads)
		out = io.StringIO()
		with mock.patch("agent_energy_profiler.hardware.rapl.discover_zones",
		                return_value=list(reads)), \
		     mock.patch("agent_energy_profiler.hardware.rapl.column_names",
		                side_effect=lambda paths: [Rapl.NAMES[p] for p in paths]), \
		     mock.patch.object(W, "_read_uj", side_effect=fake.read), \
		     mock.patch.object(W.time, "sleep"), contextlib.redirect_stdout(out):
			code = W.check_rapl()
		return code, out.getvalue()

	def test_no_zones_at_all(self):
		out = io.StringIO()
		with mock.patch("agent_energy_profiler.hardware.rapl.discover_zones", return_value=[]), \
		     contextlib.redirect_stdout(out):
			code = W.check_rapl()
		self.assertEqual(code, 1)
		self.assertIn("No RAPL zones found", out.getvalue())
		self.assertIn("WSL2", out.getvalue())
		self.assertIn("never as 0", out.getvalue())

	def test_readable_package_and_dram_with_unreadable_mmio_aliases(self):
		denied = "permission denied"
		code, text = self.check({
			Rapl.PKG_MMIO: [denied, denied], Rapl.DRAM_MMIO: [denied, denied],
			Rapl.PKG: [1_000, 2_000], Rapl.CORE: [denied, denied], Rapl.DRAM: [500, 600]})
		self.assertEqual(code, 0, text)
		self.assertIn("cpu_package  readable via rapl_package-0_intel-rapl:0_uj", text)
		self.assertIn("dram         readable via rapl_dram_intel-rapl:0:2_uj", text)
		self.assertIn("not used: rapl_package-0_intel-rapl-mmio:0_uj (unreadable alternative", text)
		self.assertNotIn("chmod", text)                # nothing to fix: no hint

	def test_two_readable_interfaces_are_one_domain(self):
		code, text = self.check({
			Rapl.PKG: [1_000, 2_000], Rapl.PKG_MMIO: [1_000, 2_000],
			Rapl.DRAM: [500, 600], Rapl.DRAM_MMIO: [500, 600]})
		self.assertEqual(code, 0, text)
		self.assertIn("not used: rapl_package-0_intel-rapl-mmio:0_uj (duplicate interface", text)
		self.assertEqual(text.count("readable via"), 2)

	def test_unreadable_counters_say_why_and_how_to_read_them_without_root(self):
		denied = "permission denied"
		code, text = self.check({Rapl.PKG: [denied, denied], Rapl.DRAM: [denied, denied]})
		self.assertEqual(code, 1)
		self.assertIn("cpu_package  NOT READABLE", text)
		self.assertIn("(permission denied)", text)
		self.assertIn("never as 0", text)
		self.assertIn("chmod a+r", text)
		self.assertIn("go-r", text)                    # and the undo

	def test_a_missing_domain_is_reported_as_not_present(self):
		code, text = self.check({Rapl.PKG: [1_000, 2_000]})
		self.assertEqual(code, 1)
		self.assertIn("dram         not present on this host", text)
		self.assertIn("cpu_package  readable", text)

	def test_it_never_changes_permissions(self):
		with open(SCRIPT) as f:
			source = f.read()
		for forbidden in ("os.chmod", "subprocess", "os.system", "sudo -"):
			self.assertNotIn(forbidden, source.split("HINT = ")[0] + source.split('See examples')[1])


class Hardware(BriefCase):
	"""Hand-written timelines with RAPL only (a host without a GPU): exact joules."""

	def timeline(self, hz=10.0):
		with open(self.spans) as f:
			recs = [json.loads(l) for l in f if '"record_type": "span"' in l]
		t0 = min(r["start_unix_s"] for r in recs) - 1
		t1 = max(r["end_unix_s"] for r in recs) + 1
		path = os.path.join(self.d, "power.csv")
		with open(path, "w") as f:
			f.write("t,rapl_package-0_intel-rapl:0_uj,rapl_dram_intel-rapl:0:2_uj\n")
			for i in range(21):                         # package 10 W, DRAM 1 W, linear in time
				t = t0 + (t1 - t0) * i / 20
				f.write(f"{t:.6f},{10_000_000 * (t - t0):.3f},{1_000_000 * (t - t0):.3f}\n")
		with open(path + ".meta.json", "w") as f:
			json.dump({"format": "agent_energy_profiler.power_meta", "version": 2,
			           "timeline": {"power_hz": hz, "counter_policy": "boundaries",
			                        "counter_every_n_rows": None, "counter_hz_effective": 0.0,
			                        "counter_api": None, "power_api": None, "row_timestamp": "t"},
			           "rapl_max_energy_range_uj": {}}, f)
		self.assertEqual(attribution_v2.main(["--spans", self.spans, "--out-dir", self.d,
		                                      "--power", path]), 0)
		return brief.build(self.d)


class TestReports(Hardware):

	def test_cpu_and_dram_are_measured_and_the_missing_gpu_is_not_zero(self):
		with Session(self.spans, mode="direct", gpu=False) as s:
			with s.span("pipeline:run"):
				with s.span("compute:sort"):
					pass
		b = self.timeline()
		rep = report.build(self.d)
		whole = {d: (v, how) for d, v, how in b["whole_run"]}
		self.assertIsNone(whole["gpu"][0])                       # n/a, not 0
		self.assertIn("disabled", whole["gpu"][1])
		self.assertGreater(whole["cpu_package"][0], 0)
		self.assertGreater(whole["dram"][0], 0)
		for domain in ("cpu_package", "dram"):
			total = rep["totals"]["domains"][domain]
			self.assertEqual(total["n_measured"], total["n_spans"])
		self.assertEqual(b["basis"], ("cpu_package", "measured"))
		text = brief.render(b)
		self.assertIn("GPU          n/a", text)
		self.assertIn("ranked by measured CPU package energy (RAPL), exclusive", text)

	def test_a_parent_and_its_children_are_not_counted_twice(self):
		with Session(self.spans, mode="direct", gpu=False) as s:
			with s.span("pipeline:run"):
				for _ in range(3):
					with s.span("compute:sort"):
						pass
					with s.span("compute:primes"):
						pass
		b = self.timeline()
		rep = report.build(self.d)
		whole = rep["totals"]["domains"]["cpu_package"]["total_j"]
		operations = [r for r in b["rows"] if r["energy_j"] is not None]
		self.assertEqual({r["operation"] for r in operations},
		                 {"pipeline:run", "compute:sort", "compute:primes"})
		# exclusive energies add up to the root's inclusive energy, once
		self.assertAlmostEqual(math.fsum(r["energy_j"] for r in operations), whole, places=9)
		# and the parent keeps only what its children do not cover
		root = [s for s in report._build(self.d)[0]["operations"] if s["operation"] == "pipeline:run"][0]
		inclusive = whole
		children = math.fsum(r["energy_j"] for r in operations if r["operation"] != "pipeline:run")
		self.assertAlmostEqual(root["energy"]["cpu_package"]["energy_j"], inclusive - children,
		                       places=9)

	def test_spans_shorter_than_the_sampling_interval_are_marked_not_precise(self):
		with Session(self.spans, mode="direct", gpu=False) as s:
			with s.span("pipeline:run"):
				with s.span("verify:short"):                    # microseconds
					pass
				with s.span("compute:long"):                    # longer than one 100 ms interval
					end = os.times().elapsed + 0.15
					while os.times().elapsed < end:
						pass
		b = self.timeline(hz=10.0)
		r = rows(b)
		self.assertIn("interpolated", r["verify:short"]["notes"])
		self.assertNotIn("interpolated", r["compute:long"]["notes"])
		self.assertIsNotNone(r["verify:short"]["energy_j"])     # shown, with the caution
		text = brief.render(b)
		self.assertIn("interpolated: spans shorter than the", text)
		self.assertIn("not precisely known", " ".join(text.split()))

	def test_no_note_when_the_sampling_interval_is_unknown(self):
		with Session(self.spans, mode="direct", gpu=False) as s:
			with s.span("verify:short"):
				pass
		self.attribute_without_gpu()                            # no sidecar: no declared rate
		b = brief.build(self.d)
		self.assertNotIn("interpolated", rows(b)["verify:short"]["notes"])

	def test_the_gpu_estimate_notes_are_unchanged_by_it(self):
		with Session(self.spans, mode="direct", gpu=False) as s:
			with s.span("verify:short"):
				pass
		b = self.timeline()
		for r in b["rows"]:
			self.assertFalse({"short", "limited", "quantised"} & {n.split(" ")[0] for n in r["notes"]})


class TestUnreadableCounters(Hardware):

	def test_an_unreadable_alias_beside_a_readable_counter_still_measures(self):
		with Session(self.spans, mode="direct", gpu=False) as s:
			with s.span("compute:sort"):
				pass
		with open(self.spans) as f:
			recs = [json.loads(l) for l in f if '"record_type": "span"' in l]
		t0, t1 = recs[0]["start_unix_s"] - 1, recs[0]["end_unix_s"] + 1
		path = os.path.join(self.d, "power.csv")
		with open(path, "w") as f:
			f.write("t,rapl_package-0_intel-rapl-mmio:0_uj,rapl_package-0_intel-rapl:0_uj,"
			        "rapl_dram_intel-rapl-mmio:0:0_uj,rapl_dram_intel-rapl:0:2_uj\n")
			for i in range(21):
				t = t0 + (t1 - t0) * i / 20
				f.write(f"{t:.6f},,{10_000_000 * (t - t0):.3f},,{1_000_000 * (t - t0):.3f}\n")
		self.assertEqual(attribution_v2.main(["--spans", self.spans, "--out-dir", self.d,
		                                      "--power", path]), 0)
		whole = {d: v for d, v, _ in brief.build(self.d)["whole_run"]}
		self.assertIsNotNone(whole["cpu_package"])
		self.assertIsNotNone(whole["dram"])

	def test_with_no_rapl_columns_the_domains_are_n_a_with_a_reason(self):
		with Session(self.spans, mode="direct", gpu=False) as s:
			with s.span("compute:sort"):
				pass
		with open(self.spans) as f:
			recs = [json.loads(l) for l in f if '"record_type": "span"' in l]
		t0, t1 = recs[0]["start_unix_s"] - 1, recs[0]["end_unix_s"] + 1
		path = os.path.join(self.d, "power.csv")
		with open(path, "w") as f:
			f.write("t,gpu0_w\n")
			for i in range(21):
				f.write(f"{t0 + (t1 - t0) * i / 20:.6f},100.0\n")
		self.assertEqual(attribution_v2.main(["--spans", self.spans, "--out-dir", self.d,
		                                      "--power", path]), 0)
		b = brief.build(self.d)
		text = brief.render(b)
		whole = {d: (v, how) for d, v, how in b["whole_run"]}
		self.assertIsNone(whole["cpu_package"][0])
		self.assertIsNone(whole["dram"][0])
		self.assertIn("no_counter", whole["cpu_package"][1])
		self.assertIn("CPU package  n/a, not measured (no_counter)", text)
		self.assertIn("DRAM         n/a, not measured (no_counter)", text)


if __name__ == "__main__":
	unittest.main()
