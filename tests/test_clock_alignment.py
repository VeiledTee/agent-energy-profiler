"""Monotonic clock alignment of spans and the hardware timeline.

Spans and sampler rows carry time.monotonic_ns() beside time.time(). A
recording that declares the same monotonic clock domain on both sides is
aligned on the monotonic clock, so a wall-clock step (WSL2 time sync steps it
back ~0.7 s every ~32 s) can no longer move or uncover a span. Recordings that
declare no clocks keep their wall-clock interpretation, byte for byte. Clocks
that cannot be compared are refused, never silently mixed. See clocks.py and
docs/SCHEMA_V2.md, "Clocks".
"""

import csv
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

from agent_energy_profiler import attribution_v2, clocks, report, sampling, schema_v2
from agent_energy_profiler.sampling import Sampler
from agent_energy_profiler.session import Session

from test_profile import RUN_ENV

HERE = os.path.dirname(os.path.abspath(__file__))
LINUX = sys.platform.startswith("linux")

#: NVML whose readings follow the monotonic clock, so a wall-clock step in
#: the sampler cannot change them: 50 W constant, the counter at 50 W too.
FAKE_PYNVML = textwrap.dedent("""
	import time
	_t0 = time.monotonic()
	def nvmlInit(): pass
	def nvmlShutdown(): pass
	def nvmlDeviceGetCount(): return 1
	def nvmlDeviceGetHandleByIndex(i): return i
	def nvmlDeviceGetTotalEnergyConsumption(h): return int((time.monotonic() - _t0) * 50_000) + 1000
	def nvmlDeviceGetPowerUsage(h): return 50_000
	def nvmlDeviceGetName(h): return "FakeGPU"
	def nvmlSystemGetDriverVersion(): return "fake"
""")

#: Steps every process's wall clock back by AEP_TEST_WALL_STEP_S at the
#: monotonic instant AEP_TEST_WALL_STEP_AT_NS. CLOCK_MONOTONIC is shared by
#: all processes of a boot, so they all see the step at the same moment, as
#: they would see a real one.
SITECUSTOMIZE = textwrap.dedent("""
	import os, time
	if os.environ.get("AEP_TEST_WALL_STEP_AT_NS"):
		_real = time.time
		_at = int(os.environ["AEP_TEST_WALL_STEP_AT_NS"])
		_step = float(os.environ["AEP_TEST_WALL_STEP_S"])
		def _stepped():
			return _real() - (_step if time.monotonic_ns() >= _at else 0.0)
		time.time = _stepped
""")


def stepped_wall(at_ns, step_s):
	"""time.time with the same step, for the test process itself."""
	real = time.time

	def wall():
		return real() - (step_s if time.monotonic_ns() >= at_ns else 0.0)
	return wall


def write_spans(path, spans, clock="here"):
	"""A v2 spans file: a session_start (declaring this process's clocks
	unless clock is None, or the given block) and the spans."""
	header = {"schema_version": 2, "record_type": "session_start", "session_id": "s",
	          "config": {}}
	if clock is not None:
		header["clock"] = clocks.provenance() if clock == "here" else clock
	with open(path, "w") as f:
		f.write(json.dumps(header) + "\n")
		for s in spans:
			f.write(json.dumps(s) + "\n")


def span(name, wall, mono_ns, parent=None, span_id=None, with_ns=True):
	"""A minimal v2 span: wall (start, end) s, mono_ns (start, end) ns."""
	rec = {
		"schema_version": 2, "record_type": "span", "session_id": "s", "trace_id": "t",
		"span_id": span_id or name, "parent_span_id": parent, "name": name,
		"operation_type": name.split(":")[0], "status": "ok", "error_type": None,
		"start_unix_s": wall[0], "end_unix_s": wall[1],
		"start_monotonic_s": mono_ns[0] / 1e9, "end_monotonic_s": mono_ns[1] / 1e9,
		"duration_s": (mono_ns[1] - mono_ns[0]) / 1e9, "clock_anomaly": wall[1] < wall[0],
		"process_id": 1, "thread_id": 1, "task": None, "other_sessions_active": False,
		"input_tokens": None, "output_tokens": None, "attributes": {},
		"energy": {"gpu": {"energy_j": None, "status": "unavailable", "reason": "not_read_by_mode",
		                   "source": "nvml_total_energy", "method": "in_band_counter",
		                   "scope": "device", "below_resolution": None,
		                   "update_intervals": None, "raw": None}},
	}
	if with_ns:
		rec["start_monotonic_ns"], rec["end_monotonic_ns"] = mono_ns
	return rec


def write_power(path, rows, clock="here", column=True):
	"""rows: [(wall s, mono ns or None, watts)]. The sidecar declares this
	process's clocks unless clock is None (or gives the block)."""
	with open(path, "w") as f:
		f.write("t,t_mono_ns,gpu0_w\n" if column else "t,gpu0_w\n")
		for wall, mono, w in rows:
			cells = [repr(wall)] + ([("" if mono is None else str(mono))] if column else [])
			f.write(",".join(cells + [str(w)]) + "\n")
	meta = sampling.power_meta([], hz=10, counter_hz=0)
	if clock is None:
		meta.pop("clock")
	elif clock != "here":
		meta["clock"] = clock
	with open(path + ".meta.json", "w") as f:
		json.dump(meta, f)


class Tmp(unittest.TestCase):

	def setUp(self):
		self._tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self._tmp.cleanup)
		self.d = self._tmp.name
		self.spans = os.path.join(self.d, "spans.jsonl")
		self.power = os.path.join(self.d, "power.csv")
		self.out = os.path.join(self.d, "out")

	def attribute(self, **kw):
		summary = attribution_v2.attribute_run(self.spans, self.out, power=self.power, **kw)
		with open(os.path.join(self.out, "spans_attributed.jsonl")) as f:
			return summary, {r["name"]: r for r in map(json.loads, f)}

	def assertRefused(self, pattern):
		with self.assertRaisesRegex(ValueError, pattern):
			attribution_v2.attribute_run(self.spans, self.out, power=self.power)
		self.assertFalse(os.path.exists(os.path.join(self.out, "spans_attributed.jsonl")))


S = 1_000_000_000          # one second in ns
M0 = 5_000 * S             # an arbitrary monotonic origin (uptime)
W0 = 1_800_000_000.0       # an arbitrary wall origin


@unittest.skipUnless(LINUX and clocks.monotonic_domain(), "needs a Linux clock domain")
class TestAlignment(Tmp):
	"""Hand-written recordings: exact, no sampler, no timing."""

	def stepped_recording(self):
		"""Two spans, and a wall clock stepped back 0.7 s between them; the
		monotonic clock runs straight through. Power 100 W then 300 W."""
		write_spans(self.spans, [
			span("tool:a", (W0 + 1.0, W0 + 1.2), (M0 + 1 * S, M0 + 1 * S + S // 5)),
			# 2.0 s after the origin on the monotonic clock, 1.3 s on the wall
			span("llm:b", (W0 + 1.3, W0 + 1.5), (M0 + 2 * S, M0 + 2 * S + S // 5)),
		])
		write_power(self.power, [
			(W0 + 0.0, M0 + 0 * S, 100.0),
			(W0 + 1.5, M0 + 3 * S // 2, 100.0),
			(W0 + 0.8, M0 + 3 * S // 2 + 1, 300.0),     # the step: wall back 0.7 s
			(W0 + 2.3, M0 + 3 * S, 300.0),
		])

	def test_a_backward_wall_step_moves_no_window(self):
		self.stepped_recording()
		summary, rows = self.attribute()
		self.assertEqual(summary["timeline"]["alignment"]["clock"], "monotonic")
		self.assertEqual(summary["timeline"]["alignment"]["domain"], clocks.monotonic_domain())
		self.assertEqual(summary["timeline"]["backward_steps"], 1)
		# exact windows on the monotonic axis: 100 W for a, 300 W for b
		self.assertAlmostEqual(rows["tool:a"]["estimates"]["gpu"]["energy_j"], 100.0 * 0.2, places=9)
		self.assertAlmostEqual(rows["llm:b"]["estimates"]["gpu"]["energy_j"], 300.0 * 0.2, places=9)
		window = summary["window"]
		self.assertEqual((window["start_monotonic_s"], window["end_monotonic_s"]),
		                 ((M0 + S) / 1e9, (M0 + 2 * S + S // 5) / 1e9))
		self.assertEqual((window["start_unix_s"], window["end_unix_s"]), (W0 + 1.0, W0 + 1.5))
		self.assertEqual(window["clock"], "monotonic")

	def test_the_same_recording_on_the_wall_clock_is_mis_windowed(self):
		# what the earlier alignment did with the same stamps: the lookup in
		# the stepped wall-clock timeline puts a in the post-step readings
		# (300 W) although it ran at 100 W; nothing flags it
		self.stepped_recording()
		write_power(self.power, [(W0 + 0.0, None, 100.0), (W0 + 1.5, None, 100.0),
		                         (W0 + 0.8, None, 300.0), (W0 + 2.3, None, 300.0)],
		            clock=None, column=False)
		summary, rows = self.attribute()
		self.assertEqual(summary["timeline"]["alignment"]["clock"], "wall")
		# (wall seconds near 1.8e9 carry ~1e-7 s of float error)
		self.assertAlmostEqual(rows["tool:a"]["estimates"]["gpu"]["energy_j"], 300.0 * 0.2,
		                       places=3)
		self.assertFalse(rows["tool:a"]["clock_anomaly"])

	def test_nested_spans_are_placed_on_the_monotonic_clock(self):
		# the child's wall stamps were taken across a step; its monotonic
		# stamps are inside the parent's
		write_spans(self.spans, [
			span("llm:child", (W0 + 1.6, W0 + 0.9), (M0 + 3 * S // 2, M0 + 2 * S),
			     parent="agent:parent"),
			span("agent:parent", (W0 + 1.0, W0 + 1.2), (M0 + S, M0 + 5 * S // 2)),
		])
		write_power(self.power, [(W0, M0, 100.0), (W0 + 3.0, M0 + 3 * S, 100.0)])
		summary, rows = self.attribute()
		child, parent = rows["llm:child"], rows["agent:parent"]
		self.assertTrue(child["clock_anomaly"])          # its wall end is before its start
		self.assertEqual(child["accounting"]["depth"], 1)
		self.assertEqual(parent["accounting"]["n_children"], 1)
		self.assertAlmostEqual(child["estimates"]["gpu"]["energy_j"], 50.0, places=9)
		self.assertAlmostEqual(parent["estimates"]["gpu"]["energy_j"], 150.0, places=9)
		warnings = {w["code"]: w["message"] for w in report.build(self.out)["warnings"]}
		self.assertIn("monotonic clock and are not affected", warnings["CLOCK_ANOMALY"])
		self.assertNotIn("TIMELINE_CLOCK_STEP", warnings)

	def test_timeline_boundaries_are_exact_on_the_monotonic_clock(self):
		rows = [(W0, M0, 100.0), (W0 + 1.0, M0 + S, 100.0)]
		write_power(self.power, rows)
		write_spans(self.spans, [span("tool:edges", (W0 + 5.0, W0 + 6.0), (M0, M0 + S))])
		_, out = self.attribute()                        # wall says outside; it is not
		self.assertEqual(out["tool:edges"]["estimates"]["gpu"]["status"], "estimated")
		write_spans(self.spans, [span("tool:early", (W0, W0 + 0.5), (M0 - 1, M0 + S // 2)),
		                         span("tool:late", (W0, W0 + 0.5), (M0 + S // 2, M0 + S + 1))])
		self.out = os.path.join(self.d, "out2")
		self.assertRefused(r"2 of 2 spans fall outside the hardware timeline; no energy is "
		                   r"attributed\. Use allow_uncovered")

	def test_whole_window_uses_the_monotonic_bounds(self):
		self.stepped_recording()
		tl = attribution_v2.Timeline(self.power, span_clock=clocks.provenance())
		window, counter = attribution_v2.whole_window(tl, (W0 + 0.1, W0 + 2.2),
		                                              (M0 + S // 10, M0 + 29 * S // 10), None)
		self.assertEqual(window["start_monotonic_s"], (M0 + S // 10) / 1e9)
		self.assertEqual(window["start_unix_s"], W0 + 0.1)
		self.assertEqual(counter["status"], "unavailable")        # no counter column


@unittest.skipUnless(LINUX and clocks.monotonic_domain(), "needs a Linux clock domain")
class TestIncompatibleClocks(Tmp):
	"""Mixed or incompatible stamps are refused, never silently compared."""

	def plain(self, **power_kw):
		write_spans(self.spans, [span("tool:x", (W0 + 1.0, W0 + 1.2), (M0 + S, M0 + 6 * S // 5))])
		write_power(self.power, [(W0, M0, 100.0), (W0 + 2.0, M0 + 2 * S, 100.0)], **power_kw)

	def test_a_different_boot_or_time_namespace_is_refused(self):
		other = clocks.provenance()
		other["monotonic"]["domain"] = "linux:00000000-0000-0000-0000-000000000000:time:[1]"
		self.plain(clock=other)
		self.assertRefused(r"different monotonic clock domains .* no energy is attributed")

	def test_a_declared_clock_without_its_column_is_refused(self):
		self.plain(column=False)
		self.assertRefused(r"monotonic timestamps are unusable \(power.csv has no t_mono_ns "
		                   r"column\)")

	def test_a_monotonic_column_that_decreases_is_refused(self):
		write_spans(self.spans, [span("tool:x", (W0 + 1.0, W0 + 1.2), (M0 + S, M0 + 6 * S // 5))])
		write_power(self.power, [(W0, M0, 100.0), (W0 + 1.0, M0 + 2 * S, 100.0),
		                         (W0 + 2.0, M0 + S, 100.0)])
		self.assertRefused(r"t_mono_ns decreases 1 time\(s\), which a monotonic clock cannot do")

	def test_a_row_without_a_monotonic_stamp_is_refused(self):
		write_spans(self.spans, [span("tool:x", (W0 + 1.0, W0 + 1.2), (M0 + S, M0 + 6 * S // 5))])
		write_power(self.power, [(W0, M0, 100.0), (W0 + 1.0, None, 100.0),
		                         (W0 + 2.0, M0 + 2 * S, 100.0)])
		self.assertRefused(r"1 row\(s\) have no t_mono_ns value")

	def test_a_span_without_monotonic_stamps_in_a_monotonic_run_is_refused(self):
		write_spans(self.spans, [
			span("tool:x", (W0 + 1.0, W0 + 1.2), (M0 + S, M0 + 6 * S // 5)),
			span("tool:legacy", (W0 + 1.3, W0 + 1.4), (M0 + 13 * S // 10, M0 + 14 * S // 10),
			     with_ns=False)])
		write_power(self.power, [(W0, M0, 100.0), (W0 + 2.0, M0 + 2 * S, 100.0)])
		self.assertRefused(r"'tool:legacy'\) has no monotonic timestamps, but the run is aligned "
		                   r"on the monotonic clock: the file mixes timestamps")

	def test_no_nameable_domain_keeps_the_wall_clock_and_says_why(self):
		nowhere = clocks.provenance()
		nowhere["monotonic"]["domain"] = None
		write_spans(self.spans, [span("tool:x", (W0 + 1.0, W0 + 1.2), (M0 + S, M0 + 6 * S // 5))],
		            clock=nowhere)
		write_power(self.power, [(W0, M0, 100.0), (W0 + 2.0, M0 + 2 * S, 100.0)], clock=nowhere)
		summary, _ = self.attribute()
		self.assertEqual(summary["timeline"]["alignment"],
		                 {"clock": "wall", "domain": None,
		                  "reason": "no monotonic clock domain could be named on this platform"})

	def test_schema_validation_checks_the_stamps(self):
		good = span("tool:x", (W0, W0 + 1.0), (M0, M0 + S))
		self.assertEqual(schema_v2.validate(good), [])
		self.assertIn("end_monotonic_ns is before start_monotonic_ns",
		              schema_v2.validate(dict(good, end_monotonic_ns=M0 - 1)))
		self.assertIn("start_monotonic_ns and end_monotonic_ns must both be integers",
		              schema_v2.validate(dict(good, start_monotonic_ns=1.5)))
		legacy = {k: v for k, v in good.items() if not k.endswith("_ns")}
		self.assertEqual(schema_v2.validate(legacy), [])


class TestLegacyArtifacts(Tmp):
	"""Recordings that declare no clocks are read exactly as before."""

	def golden_inputs(self):
		case = os.path.join(HERE, "golden_v2", "session_mixed")
		for name, path in (("spans.jsonl", self.spans), ("power.csv", self.power)):
			with gzip.open(os.path.join(case, "input", name + ".gz"), "rb") as src, \
					open(path, "wb") as dst:
				shutil.copyfileobj(src, dst)
		with gzip.open(os.path.join(case, "expected", "spans_attributed.jsonl.gz"), "rb") as f:
			return f.read()

	def test_a_recording_without_clocks_has_no_alignment_and_the_wall_axis(self):
		self.golden_inputs()
		tl = attribution_v2.Timeline(self.power, span_clock=(schema_v2.session_header(
			self.spans) or {}).get("clock"))
		self.assertIsNone(tl.alignment)
		self.assertFalse(tl.monotonic)
		self.assertIs(tl.ts, tl.ts_wall)
		summary, _ = self.attribute()
		self.assertNotIn("alignment", summary["timeline"])
		self.assertNotIn("clock_alignment", report.build(self.out)["measurement"])

	def test_legacy_spans_with_a_new_timeline_attribute_as_before(self):
		# a new-format power.csv (column + clock) beside spans that declare no
		# clocks: the wall clock, and the same bytes as the M2 golden
		expected = self.golden_inputs()
		with open(self.power) as f:
			rows = list(csv.reader(f))
		with open(self.power, "w", newline="") as f:
			w = csv.writer(f)
			w.writerow([rows[0][0], clocks.COLUMN] + rows[0][1:])
			for r in rows[1:]:
				w.writerow([r[0], int(float(r[0]) * 1e9)] + r[1:])
		with open(self.power + ".meta.json", "w") as f:
			json.dump(sampling.power_meta([]), f)
		summary, _ = self.attribute()
		self.assertEqual(summary["timeline"]["alignment"]["clock"], "wall")
		self.assertIn("spans declare no clock domain", summary["timeline"]["alignment"]["reason"])
		with open(os.path.join(self.out, "spans_attributed.jsonl"), "rb") as f:
			self.assertEqual(f.read(), expected)


@unittest.skipUnless(LINUX and clocks.monotonic_domain(), "subprocess sampler with fake NVML")
class TestAcrossProcesses(Tmp):
	"""Real sampler, spans and `run` processes, with fake NVML and a wall
	clock stepped back at one shared instant."""

	def setUp(self):
		super().setUp()
		fake = os.path.join(self.d, "fake")
		os.makedirs(fake)
		with open(os.path.join(fake, "pynvml.py"), "w") as f:
			f.write(FAKE_PYNVML)
		with open(os.path.join(fake, "sitecustomize.py"), "w") as f:
			f.write(SITECUSTOMIZE)
		env = {k: v for k, v in os.environ.items() if k not in RUN_ENV}
		env["PYTHONPATH"] = os.pathsep.join([fake, os.path.join(os.path.dirname(HERE), "src")])
		patcher = mock.patch.dict(os.environ, env, clear=True)
		patcher.start()
		self.addCleanup(patcher.stop)

	def step_at(self, delay_s, step_s=5.0):
		"""Step every process's wall clock back step_s, delay_s from now."""
		at = time.monotonic_ns() + int(delay_s * 1e9)
		os.environ["AEP_TEST_WALL_STEP_AT_NS"] = str(at)
		os.environ["AEP_TEST_WALL_STEP_S"] = str(step_s)
		return at

	def wait_past(self, at_ns, extra_s=0.0):
		while time.monotonic_ns() < at_ns + int(extra_s * 1e9):
			time.sleep(0.01)

	def test_sampler_start_and_stop_wait_on_the_monotonic_clock(self):
		at = self.step_at(0.4)
		s = Sampler(self.power, hz=50).start()
		self.addCleanup(s.stop)
		self.assertLess(s._last_row()[1], time.monotonic_ns())   # inside the timeline
		self.wait_past(at, 0.2)
		requested = time.monotonic_ns()
		t0 = time.monotonic()
		self.assertEqual(s.stop(), 0)
		# the sampler's wall clock is 5 s behind this process's: a wall-clock
		# wait would have run into the 10 s stop timeout
		self.assertLess(time.monotonic() - t0, 2.0)
		with open(self.power) as f:
			rows = list(csv.DictReader(f))
		self.assertGreater(int(rows[-1]["t_mono_ns"]), requested)
		walls = [float(r["t"]) for r in rows]
		self.assertTrue(any(b < a for a, b in zip(walls, walls[1:])))   # the step is recorded
		with open(self.power + ".meta.json") as f:
			self.assertEqual(clocks.domain_of(json.load(f)["clock"]), clocks.monotonic_domain())

	def test_profile_survives_a_backward_wall_step(self):
		# the failure seen under WSL2: spans recorded after the sampler's
		# clock stepped back fell outside the timeline and the profile ended
		# incomplete. Here every process steps back 5 s mid-run.
		at = self.step_at(0.6)
		with mock.patch.object(time, "time", stepped_wall(at, 5.0)):
			with Session.profile("step", out_dir=os.path.join(self.d, "run"), quiet=True,
			                     gpu=False, mode="sampled") as p:
				with p.span("agent:outer"):
					with p.span("llm:inner"):
						self.wait_past(at, 0.2)            # crosses the step
					time.sleep(0.05)
				with p.span("tool:after"):
					time.sleep(0.15)
		self.assertEqual(p.profile_status, "complete", p.profile_error)
		run = p.out_dir
		with open(os.path.join(run, "session_summary.json")) as f:
			summary = json.load(f)
		self.assertEqual(summary["timeline"]["alignment"]["clock"], "monotonic")
		self.assertGreaterEqual(summary["timeline"]["backward_steps"], 1)
		with open(os.path.join(run, "spans_attributed.jsonl")) as f:
			rows = {r["name"]: r for r in map(json.loads, f)}
		self.assertTrue(rows["llm:inner"]["clock_anomaly"])
		self.assertEqual(rows["llm:inner"]["parent_span_id"], rows["agent:outer"]["span_id"])
		for name, r in rows.items():
			est = r["estimates"]["gpu"]
			self.assertEqual(est["status"], "estimated", name)
			# the fake GPU draws 50 W throughout: an exact window gives 50 W x duration
			self.assertAlmostEqual(est["energy_j"], 50.0 * r["duration_s"], delta=1e-6, msg=name)
			self.assertGreater(r["duration_s"], 0.0)
		codes = {w["code"] for w in p.report["warnings"]}
		self.assertNotIn("TIMELINE_CLOCK_STEP", codes)

		# the same files read the old way (wall clock only) are refused: the
		# regression this alignment fixes
		legacy = os.path.join(self.d, "legacy")
		os.makedirs(legacy)
		with open(os.path.join(run, "power.csv")) as f:
			table = list(csv.reader(f))
		k = table[0].index(clocks.COLUMN)
		with open(os.path.join(legacy, "power.csv"), "w", newline="") as f:
			csv.writer(f).writerows([r[:k] + r[k + 1:] for r in table])
		with open(os.path.join(run, "power.csv.meta.json")) as f:
			meta = json.load(f)
		meta.pop("clock")
		with open(os.path.join(legacy, "power.csv.meta.json"), "w") as f:
			json.dump(meta, f)
		with open(os.path.join(run, "spans.jsonl")) as src, \
				open(os.path.join(legacy, "spans.jsonl"), "w") as dst:
			for line in src:
				rec = json.loads(line)
				rec.pop("clock", None)
				dst.write(json.dumps(rec) + "\n")
		with self.assertRaisesRegex(ValueError, r"spans fall outside the hardware timeline.*"
		                                        r"wall clock stepped backwards"):
			attribution_v2.attribute_run(os.path.join(legacy, "spans.jsonl"),
			                             os.path.join(legacy, "out"),
			                             power=os.path.join(legacy, "power.csv"))

	def test_spans_from_another_process_align_with_the_sampler(self):
		# three processes: this one runs the sampler, a child records spans
		at = self.step_at(0.5)
		child = textwrap.dedent(f"""
			import time
			from agent_energy_profiler.session import Session
			with Session({self.spans!r}, gpu=False, mode="sampled") as s:
				with s.span("tool:before"):
					time.sleep(0.1)
				while time.monotonic_ns() < {at} + 100_000_000:
					time.sleep(0.01)
				with s.span("tool:after"):
					time.sleep(0.1)
		""")
		with Sampler(self.power, hz=50):
			res = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True)
		self.assertEqual(res.returncode, 0, res.stderr)
		header = schema_v2.session_header(self.spans)
		self.assertNotEqual(header["process_id"], os.getpid())
		summary, rows = self.attribute()
		self.assertEqual(summary["timeline"]["alignment"]["clock"], "monotonic")
		self.assertGreaterEqual(summary["timeline"]["backward_steps"], 1)
		for name, r in rows.items():
			self.assertAlmostEqual(r["estimates"]["gpu"]["energy_j"], 50.0 * r["duration_s"],
			                       delta=1e-6, msg=name)

	def test_the_run_command_aligns_its_workload_on_the_monotonic_clock(self):
		at = self.step_at(1.0)
		workload = textwrap.dedent(f"""
			import time
			from agent_energy_profiler.session import Session
			with Session.from_env() as s:
				with s.span("tool:before"):
					time.sleep(0.1)
				while time.monotonic_ns() < {at} + 100_000_000:
					time.sleep(0.01)
				with s.span("tool:after"):
					time.sleep(0.1)
		""")
		run = os.path.join(self.d, "run")
		res = subprocess.run([sys.executable, "-m", "agent_energy_profiler", "run",
		                      "--out-dir", run, "--", sys.executable, "-c", workload],
		                     capture_output=True, text=True)
		self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
		with open(os.path.join(run, "run.json")) as f:
			window = json.load(f)["whole_program"]["sampler_window"]
		self.assertEqual(window["clock"], "monotonic")
		with open(os.path.join(run, "session_summary.json")) as f:
			summary = json.load(f)
		self.assertEqual(summary["timeline"]["alignment"]["clock"], "monotonic")
		self.assertGreaterEqual(summary["timeline"]["backward_steps"], 1)
		self.assertIn("clocks       spans matched to the timeline on the monotonic clock",
		              res.stdout)


if __name__ == "__main__":
	unittest.main()
