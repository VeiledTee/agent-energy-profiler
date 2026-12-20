"""Clock-rate detection and the monotonic HTML timeline.

Part 1: CLOCK_MONOTONIC against CLOCK_MONOTONIC_RAW. Detection only: the two
observations a session records are judged by clocks.rate_assessment, the
result lands in session_summary.json, the text report and a CLOCK_RATE
warning, and no measured or estimated value moves. Every figure here is
hand-written, so nothing depends on the host's clocks except the few tests
that read them for real.

Part 2: the HTML view positions spans on the monotonic clock when every span
carries monotonic stamps, and on the wall clock otherwise (recordings made
before the stamps existed). See docs/SCHEMA_V2.md, "Clocks".
"""

import json
import os
import sys
import time
import unittest
from unittest import mock

from agent_energy_profiler import clocks, report, view_model
from agent_energy_profiler.session import Session

from test_clock_alignment import M0, S, W0, Tmp, span, write_power, write_spans

LINUX = sys.platform.startswith("linux")
R0 = 777 * S          # an arbitrary CLOCK_MONOTONIC_RAW origin


def obs(raw_s, factor=1.0, gap_ns=2_000):
	"""A paired observation `raw_s` seconds after the origin, on a monotonic
	clock running `factor` times as fast as the RAW one."""
	return {"monotonic_ns": int(M0 + raw_s * S * factor), "raw_ns": int(R0 + raw_s * S),
	        "pair_gap_ns": gap_ns}


def assess(seconds, factor, gap_ns=2_000, **kw):
	return clocks.rate_assessment(obs(0, 1.0, gap_ns), obs(seconds, factor, gap_ns), **kw)


class TestAssessment(unittest.TestCase):
	"""The policy, on exact numbers."""

	def test_agreeing_clocks_are_ok(self):
		a = assess(60, 1.0)
		self.assertEqual(a["status"], "ok")
		self.assertEqual(a["discrepancy"], 0.0)
		self.assertEqual(a["interval_s"], 60.0)

	def test_the_wsl2_case_is_a_discrepancy_and_says_which_way(self):
		a = assess(60, 1.034)             # monotonic 3.4% fast, as seen under WSL2
		self.assertEqual(a["status"], "discrepancy")
		self.assertAlmostEqual(a["discrepancy"], 0.034, places=9)
		self.assertIn("3.400% fast", a["reason"])
		self.assertEqual(assess(60, 0.99)["status"], "discrepancy")
		self.assertIn("slow", assess(60, 0.99)["reason"])
		self.assertLess(assess(60, 0.99)["discrepancy"], 0)

	def test_the_threshold_is_point_one_percent(self):
		self.assertEqual(clocks.RATE_THRESHOLD, 0.001)
		self.assertEqual(assess(100, 1.0009)["status"], "ok")
		self.assertEqual(assess(100, 1.0011)["status"], "discrepancy")
		self.assertEqual(assess(100, 0.9991)["status"], "ok")
		self.assertEqual(assess(100, 0.9989)["status"], "discrepancy")

	def test_a_short_window_is_never_judged(self):
		# 5 s at a huge discrepancy: the figure is kept, the verdict is withheld
		a = assess(5, 1.5)
		self.assertEqual(a["status"], "too_short")
		self.assertAlmostEqual(a["discrepancy"], 0.5, places=9)
		self.assertIn("less than the 10 s", a["reason"])
		self.assertEqual(assess(9.99, 1.0)["status"], "too_short")
		self.assertEqual(assess(10.0, 1.0)["status"], "ok")

	def test_short_window_jitter_is_not_drift(self):
		# 3 ms of scheduling noise in a 2 s window is 0.15% — over the
		# threshold — but a window that short is not judged
		self.assertEqual(assess(2.0, 1.0015)["status"], "too_short")

	def test_pairing_uncertainty_can_hide_a_difference(self):
		# 10 s window, readings bracketed by 40 ms each: they may be 0.8% apart
		# in time, so a 0.5% difference proves nothing
		a = assess(10, 1.005, gap_ns=40_000_000)
		self.assertEqual(a["status"], "indeterminate")
		self.assertAlmostEqual(a["uncertainty"], 0.008, places=9)
		# the same difference with tight pairing is real
		self.assertEqual(assess(10, 1.005)["status"], "discrepancy")

	def test_unavailable_raw_clock_is_stated_with_its_reason(self):
		for bad in ({"unavailable": "CLOCK_MONOTONIC_RAW is read on Linux only (platform win32)"},):
			a = clocks.rate_assessment(bad, bad)
			self.assertEqual(a["status"], "unavailable")
			self.assertIn("Linux only", a["reason"])
			self.assertIsNone(a["discrepancy"])
		a = clocks.rate_assessment(obs(0), {"unavailable": "no raw"})
		self.assertEqual((a["status"], a["reason"]), ("unavailable", "end observation: no raw"))

	def test_a_missing_observation_is_incomplete(self):
		a = clocks.rate_assessment(obs(0), None)
		self.assertEqual(a["status"], "incomplete")
		self.assertEqual(a["reason"], "end observation: not recorded")
		self.assertEqual(clocks.rate_assessment(None, None)["status"], "incomplete")

	def test_malformed_or_misordered_observations_are_refused(self):
		bad = {"monotonic_ns": "x", "raw_ns": 1, "pair_gap_ns": 0}
		self.assertEqual(clocks.rate_assessment(bad, obs(0))["status"], "unavailable")
		self.assertEqual(clocks.rate_assessment({"monotonic_ns": True, "raw_ns": 1,
		                                         "pair_gap_ns": 0}, obs(0))["status"], "unavailable")
		backwards = clocks.rate_assessment(obs(30), obs(0))
		self.assertEqual(backwards["status"], "unavailable")
		self.assertIn("not in time order", backwards["reason"])

	def test_the_result_names_clocks_and_domain(self):
		a = assess(60, 1.0, domain="linux:boot:time:[1]")
		self.assertEqual(a["clocks"], {"monotonic": "CLOCK_MONOTONIC",
		                               "raw": "CLOCK_MONOTONIC_RAW", "domain": "linux:boot:time:[1]"})
		self.assertEqual((a["threshold"], a["min_interval_s"]), (0.001, 10.0))
		self.assertEqual(a["interval_monotonic_s"], 60.0)


class TestObservation(unittest.TestCase):

	@unittest.skipUnless(LINUX, "CLOCK_MONOTONIC_RAW is read on Linux")
	def test_a_real_observation_is_paired_closely(self):
		o = clocks.rate_observation()
		self.assertEqual(set(o), {"monotonic_ns", "raw_ns", "pair_gap_ns"})
		self.assertTrue(all(type(v) is int for v in o.values()))
		self.assertGreaterEqual(o["pair_gap_ns"], 0)
		self.assertLess(o["pair_gap_ns"], 50_000_000)      # not a descheduled pair
		later = clocks.rate_observation()
		self.assertGreaterEqual(later["raw_ns"], o["raw_ns"])
		self.assertGreaterEqual(later["monotonic_ns"], o["monotonic_ns"])

	@unittest.skipUnless(LINUX, "CLOCK_MONOTONIC_RAW is read on Linux")
	def test_the_tightest_of_several_pairs_is_kept(self):
		ticks = iter([0, 5, 100,       # gap 100
		              1_000, 1_001, 1_003,   # gap 3: kept
		              2_000, 2_001, 2_050])  # gap 50
		with mock.patch.object(time, "clock_gettime_ns", side_effect=lambda c: next(ticks)):
			o = clocks.rate_observation(attempts=3)
		self.assertEqual(o, {"monotonic_ns": 1_001, "raw_ns": 1_001, "pair_gap_ns": 3})

	def test_off_linux_it_is_unavailable_not_zero(self):
		with mock.patch.object(sys, "platform", "win32"):
			o = clocks.rate_observation()
		self.assertEqual(list(o), ["unavailable"])
		self.assertIn("win32", o["unavailable"])

	def test_a_python_without_the_raw_clock_is_unavailable(self):
		with mock.patch.object(sys, "platform", "linux"), \
				mock.patch.object(time, "CLOCK_MONOTONIC_RAW", create=True, new=None):
			o = clocks.rate_observation()
		self.assertIn("does not expose CLOCK_MONOTONIC_RAW", o["unavailable"])

	@unittest.skipUnless(LINUX, "needs the Linux clock calls")
	def test_an_unreadable_raw_clock_is_unavailable(self):
		def fail(clock):
			raise OSError(22, "Invalid argument")
		with mock.patch.object(time, "clock_gettime_ns", side_effect=fail):
			o = clocks.rate_observation()
		self.assertIn("could not be read", o["unavailable"])

	@unittest.skipUnless(LINUX, "CLOCK_MONOTONIC_RAW is read on Linux")
	def test_measure_rate_over_no_time_is_too_short(self):
		self.assertEqual(clocks.measure_rate(0)["status"], "too_short")


# -- recordings -----------------------------------------------------------

def write_recording(path, spans, start=None, end=None, with_rate=True, with_end=True,
                    clock="here"):
	"""A v2 spans file with session_start (+ its first observation), the spans
	and session_end (+ its observation)."""
	header = {"schema_version": 2, "record_type": "session_start", "session_id": "s",
	          "config": {}, "clock": clocks.provenance() if clock == "here" else clock}
	if with_rate:
		header["clock_rate"] = {"start": start}
	with open(path, "w") as f:
		f.write(json.dumps(header) + "\n")
		for s in spans:
			f.write(json.dumps(s) + "\n")
		if with_end:
			record = {"schema_version": 2, "record_type": "session_end", "session_id": "s",
			          "n_spans_written": len(spans)}
			if with_rate:
				record["clock_rate"] = {"end": end}
			f.write(json.dumps(record) + "\n")


@unittest.skipUnless(LINUX and clocks.monotonic_domain(), "needs a Linux clock domain")
class TestRecordedRate(Tmp):

	def recording(self, factor, seconds=60, **kw):
		write_recording(self.spans, [
			span("tool:a", (W0 + 1.0, W0 + 1.2), (M0 + 1 * S, M0 + 1 * S + S // 5)),
			span("llm:b", (W0 + 2.0, W0 + 2.2), (M0 + 2 * S, M0 + 2 * S + S // 5)),
		], start=obs(0), end=obs(seconds, factor), **kw)
		write_power(self.power, [(W0 + 0.0, M0 + 0 * S, 100.0), (W0 + 4.0, M0 + 4 * S, 100.0)])

	def attributed_bytes(self):
		with open(os.path.join(self.out, "spans_attributed.jsonl"), "rb") as f:
			return f.read()

	def test_the_summary_carries_the_assessment(self):
		self.recording(1.034)
		summary, _ = self.attribute()
		cr = summary["clock_rate"]
		self.assertEqual(cr["status"], "discrepancy")
		self.assertAlmostEqual(cr["discrepancy"], 0.034, places=9)
		self.assertEqual(cr["clocks"]["domain"], clocks.monotonic_domain())
		with open(os.path.join(self.out, "session_summary.json")) as f:
			self.assertEqual(json.load(f)["clock_rate"], cr)

	def test_detection_changes_no_value_and_keeps_monotonic_alignment(self):
		self.recording(1.0)
		ok_summary, _ = self.attribute()
		ok_bytes = self.attributed_bytes()
		self.recording(1.034)
		bad_summary, rows = self.attribute()
		# the attributed spans are byte-identical: nothing was rescaled
		self.assertEqual(self.attributed_bytes(), ok_bytes)
		self.assertEqual(ok_summary["clock_rate"]["status"], "ok")
		self.assertEqual(bad_summary["clock_rate"]["status"], "discrepancy")
		# still matched on CLOCK_MONOTONIC, not RAW
		self.assertEqual(bad_summary["timeline"]["alignment"]["clock"], "monotonic")
		self.assertAlmostEqual(rows["tool:a"]["estimates"]["gpu"]["energy_j"], 100.0 * 0.2, places=9)
		strip = lambda s: {k: v for k, v in s.items() if k != "clock_rate"}
		self.assertEqual(strip(bad_summary), strip(ok_summary))

	def test_the_report_warns_only_for_a_discrepancy(self):
		self.recording(1.034)
		self.attribute()
		rep = report.build(self.out)
		codes = {w["code"]: w["message"] for w in rep["warnings"]}
		self.assertIn("CLOCK_RATE", codes)
		msg = codes["CLOCK_RATE"]
		for part in ("3.400% fast", "CLOCK_MONOTONIC", "CLOCK_MONOTONIC_RAW", "0.1%",
		             "power × duration", "may be high by about 3.4%",
		             "Counter-measured joules are not affected", "detected, not fixed"):
			self.assertIn(part, msg)
		text = report.render_text(rep)
		self.assertIn("EXCEEDS 0.1%", text)
		self.assertIn("CLOCK_RATE", text)
		self.recording(1.0)
		self.attribute()
		rep = report.build(self.out)
		self.assertNotIn("CLOCK_RATE", {w["code"] for w in rep["warnings"]})
		self.assertIn("within 0.1%", report.render_text(rep))

	def test_a_slow_clock_says_estimates_may_be_low(self):
		self.recording(0.99)
		self.attribute()
		msg = {w["code"]: w["message"] for w in report.build(self.out)["warnings"]}["CLOCK_RATE"]
		self.assertIn("may be low by about 1.0%", msg)

	def test_a_short_session_is_reported_as_not_judged_without_a_warning(self):
		self.recording(1.5, seconds=3)
		summary, _ = self.attribute()
		self.assertEqual(summary["clock_rate"]["status"], "too_short")
		rep = report.build(self.out)
		self.assertNotIn("CLOCK_RATE", {w["code"] for w in rep["warnings"]})
		self.assertIn("not judged (too_short)", report.render_text(rep))

	def test_a_session_without_session_end_is_incomplete(self):
		self.recording(1.034, with_end=False)
		summary, _ = self.attribute()
		self.assertEqual(summary["clock_rate"]["status"], "incomplete")
		self.assertNotIn("CLOCK_RATE", {w["code"] for w in report.build(self.out)["warnings"]})
		self.assertIn("not checked (incomplete)", report.render_text(report.build(self.out)))

	def test_an_unavailable_raw_clock_is_reported_not_hidden(self):
		write_recording(self.spans, [span("tool:a", (W0 + 1, W0 + 1.2), (M0 + S, M0 + S + S // 5))],
		                start={"unavailable": "no raw clock"}, end={"unavailable": "no raw clock"})
		write_power(self.power, [(W0, M0, 100.0), (W0 + 4.0, M0 + 4 * S, 100.0)])
		summary, _ = self.attribute()
		self.assertEqual(summary["clock_rate"]["status"], "unavailable")
		self.assertIn("no raw clock", summary["clock_rate"]["reason"])
		self.assertIn("not checked (unavailable)", report.render_text(report.build(self.out)))

	def test_a_recording_without_the_observations_is_summarised_as_before(self):
		# written before rate detection: no key, no warning, no line
		write_recording(self.spans, [span("tool:a", (W0 + 1, W0 + 1.2), (M0 + S, M0 + S + S // 5))],
		                with_rate=False)
		write_power(self.power, [(W0, M0, 100.0), (W0 + 4.0, M0 + 4 * S, 100.0)])
		summary, _ = self.attribute()
		self.assertNotIn("clock_rate", summary)
		rep = report.build(self.out)
		self.assertNotIn("clock_rate", rep["measurement"])
		self.assertNotIn("CLOCK_RATE", {w["code"] for w in rep["warnings"]})
		self.assertNotIn("rate  ", report.render_text(rep))

	def test_a_legacy_recording_without_clocks_has_no_rate_either(self):
		write_spans(self.spans, [span("tool:a", (W0 + 1, W0 + 1.2), (M0 + S, M0 + S + S // 5),
		                              with_ns=False)], clock=None)
		write_power(self.power, [(W0, None, 100.0), (W0 + 4.0, None, 100.0)], clock=None,
		            column=False)
		summary, _ = self.attribute()
		self.assertNotIn("clock_rate", summary)
		self.assertNotIn("alignment", summary["timeline"])


@unittest.skipUnless(LINUX and clocks.monotonic_domain(), "needs a Linux clock domain")
class TestSessionRecordsObservations(Tmp):

	def test_a_session_writes_both_observations(self):
		with Session(self.spans, gpu=False) as s:
			with s.span("tool:x"):
				pass
		header = json.loads(open(self.spans).readline())
		self.assertEqual(list(header["clock_rate"]), ["start"])
		self.assertEqual(set(header["clock_rate"]["start"]),
		                 {"monotonic_ns", "raw_ns", "pair_gap_ns"})
		end = [json.loads(line) for line in open(self.spans)][-1]
		self.assertEqual(end["record_type"], "session_end")
		self.assertGreater(end["clock_rate"]["end"]["raw_ns"], header["clock_rate"]["start"]["raw_ns"])
		summary = __import__("agent_energy_profiler.attribution_v2", fromlist=["x"]).attribute_run(
			self.spans, self.out)
		# a session of milliseconds is observed, not judged
		self.assertEqual(summary["clock_rate"]["status"], "too_short")

	def test_a_forked_child_writes_no_observation_of_its_own(self):
		with Session(self.spans, gpu=False) as s:
			pid = os.fork()
			if pid == 0:
				try:
					s.close()          # not the owner: writes nothing
				finally:
					os._exit(0)
			os.waitpid(pid, 0)
		ends = [r for r in map(json.loads, open(self.spans)) if r["record_type"] == "session_end"]
		self.assertEqual(len(ends), 1)
		self.assertIn("raw_ns", ends[0]["clock_rate"]["end"])

	def test_the_session_does_not_depend_on_the_raw_clock(self):
		with mock.patch.object(clocks, "rate_observation",
		                       return_value={"unavailable": "no raw clock"}):
			with Session(self.spans, gpu=False) as s:
				with s.span("tool:x"):
					pass
		records = [json.loads(line) for line in open(self.spans)]
		self.assertEqual(records[0]["clock_rate"], {"start": {"unavailable": "no raw clock"}})
		self.assertEqual(records[-1]["clock_rate"], {"end": {"unavailable": "no raw clock"}})
		self.assertEqual(sum(r["record_type"] == "span" for r in records), 1)


# -- the HTML timeline ------------------------------------------------------

class TestHtmlTimelineClock(Tmp):
	"""view_model positions: monotonic where every span has stamps."""

	def stepped(self, **kw):
		"""a at +0 s, b at +2 s on the monotonic clock; the wall clock stepped
		back 1.7 s between them, so the wall stamps put b *before* a."""
		a = span("tool:a", (W0 + 10.0, W0 + 10.5), (M0, M0 + S // 2))
		b = span("llm:b", (W0 + 8.8, W0 + 9.3), (M0 + 2 * S, M0 + 2 * S + S // 2))
		return [a, b]

	def instances(self, view):
		return {r["name"]: r for r in view["instances"]}

	def test_new_recordings_are_positioned_on_the_monotonic_clock(self):
		write_recording(self.spans, self.stepped(), with_rate=False)
		view = view_model.build(self.spans)
		by = self.instances(view)
		self.assertEqual(view["run"]["timeline_clock"], "monotonic")
		self.assertEqual((by["tool:a"]["start_s"], by["tool:a"]["end_s"]), (0.0, 0.5))
		self.assertEqual((by["llm:b"]["start_s"], by["llm:b"]["end_s"]), (2.0, 2.5))
		self.assertEqual(view["run"]["wall_s"], 2.5)
		# the order the spans ran in is the order they are drawn in
		self.assertLess(by["tool:a"]["start_s"], by["llm:b"]["start_s"])

	def test_a_wall_step_cannot_make_a_span_negative_or_stretch_the_run(self):
		write_recording(self.spans, self.stepped(), with_rate=False)
		view = view_model.build(self.spans)
		for rec in view["instances"]:
			self.assertGreaterEqual(rec["start_s"], 0.0)
			self.assertGreaterEqual(rec["end_s"], rec["start_s"])
			self.assertAlmostEqual(rec["end_s"] - rec["start_s"], rec["duration_s"], places=9)
		# the wall-clock extent of the same spans is 10.5 - 8.8 = 1.7 s (wrong: 2.5 s ran)
		self.assertEqual(view["run"]["wall_s"], 2.5)

	def test_nested_spans_keep_their_hierarchy_across_a_step(self):
		parent = span("agent:run", (W0 + 10.0, W0 + 11.0), (M0, M0 + 3 * S), span_id="p")
		child = span("tool:a", (W0 + 9.0, W0 + 9.5), (M0 + S, M0 + S + S // 2),
		             parent="p", span_id="c")      # wall stepped back inside the parent
		write_recording(self.spans, [child, parent], with_rate=False)
		by = self.instances(view_model.build(self.spans))
		p, c = by["agent:run"], by["tool:a"]
		self.assertTrue(p["start_s"] <= c["start_s"] <= c["end_s"] <= p["end_s"])
		self.assertEqual((p["start_s"], p["end_s"], c["start_s"], c["end_s"]), (0.0, 3.0, 1.0, 1.5))

	def test_legacy_recordings_keep_the_wall_clock(self):
		spans = [span(s["name"], (s["start_unix_s"], s["end_unix_s"]), (0, 1), with_ns=False,
		              span_id=s["name"]) for s in self.stepped()]
		for s in spans:
			for k in ("start_monotonic_s", "end_monotonic_s"):
				s[k] = None
		write_spans(self.spans, spans, clock=None)
		view = view_model.build(self.spans)
		by = self.instances(view)
		self.assertEqual(view["run"]["timeline_clock"], "wall")
		# exactly the earlier behaviour: wall offsets from the earliest span
		self.assertAlmostEqual(by["llm:b"]["start_s"], 0.0, places=6)
		self.assertAlmostEqual(by["tool:a"]["start_s"], 1.2, places=6)
		self.assertAlmostEqual(view["run"]["wall_s"], 1.7, places=6)

	def test_one_span_without_stamps_keeps_the_whole_run_on_the_wall_clock(self):
		a, b = self.stepped()
		b.pop("start_monotonic_ns"), b.pop("end_monotonic_ns")
		b["start_monotonic_s"] = b["end_monotonic_s"] = None
		write_recording(self.spans, [a, b], with_rate=False)
		view = view_model.build(self.spans)
		self.assertEqual(view["run"]["timeline_clock"], "wall")
		self.assertEqual(self.instances(view)["tool:a"]["start_s"] is not None, True)

	def test_energy_attribution_is_untouched_by_the_timeline_clock(self):
		write_recording(self.spans, self.stepped(), with_rate=False)
		before = report.build(self.spans)
		view_model.build(self.spans)
		after = report.build(self.spans)
		self.assertEqual(before["operations"], after["operations"])
		self.assertEqual(before["totals"], after["totals"])
		self.assertEqual(before["run"]["wall_s"], after["run"]["wall_s"])   # the report's own


if __name__ == "__main__":
	unittest.main()
