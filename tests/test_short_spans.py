"""Spans shorter than the power sampling interval, and spans at the edges of
the hardware timeline.

Pins what the per-span GPU estimate is when fewer than two power samples fall
inside a span (one reading times the duration, not an interpolation), that
sequential short spans between the same two samples get the same power
whatever work they did, that the timeline's edges never extrapolate, and that
the brief report describes all this correctly. See docs/SHORT_SPANS.md.
"""

import json
import os
import tempfile
import time
import unittest

from agent_energy_profiler import attribution_v2, brief, sampling
from agent_energy_profiler.session import Session


def busy(seconds):
	"""Real CPU work for about `seconds` (a span that is not a sleep)."""
	end = time.perf_counter() + seconds
	while time.perf_counter() < end:
		pass


class Case(unittest.TestCase):

	def setUp(self):
		self._tmp = tempfile.TemporaryDirectory()
		self.d = self._tmp.name
		self.spans = os.path.join(self.d, "spans.jsonl")
		self.power_path = os.path.join(self.d, "power.csv")
		self.out = os.path.join(self.d, "out")

	def tearDown(self):
		self._tmp.cleanup()

	def record(self, plan):
		"""plan: [(label, seconds)], run back to back; returns spans by label."""
		with Session(self.spans, gpu=False, mode="sampled") as s:
			for label, seconds in plan:
				with s.span(label):
					busy(seconds)
		with open(self.spans) as f:
			recs = [json.loads(l) for l in f if '"record_type": "span"' in l]
		# each span's wall stamps on its monotonic clock, for placing readings
		self.stamps = {}
		for r in recs:
			self.stamps[r["start_unix_s"]] = r["start_monotonic_ns"]
			self.stamps[r["end_unix_s"]] = r["end_monotonic_ns"]
		self.ref = (recs[0]["start_unix_s"], recs[0]["start_monotonic_ns"])
		return {r["name"]: r for r in recs}

	def mono_ns(self, t):
		"""Wall time t on the spans' monotonic clock (no step in between): a
		span's own stamps exactly, anything else by the first span's offset."""
		if t in self.stamps:
			return self.stamps[t]
		return self.ref[1] + round((t - self.ref[0]) * 1e9)

	def power(self, rows, hz=None, wall_only=False):
		"""rows: [(t, watts)] or [(t, watts, t_mono_ns)]. Exact float timestamps
		(repr), GPU power only. As the sampler writes it: a t_mono_ns column
		(from mono_ns unless given) and a sidecar declaring the clock domain.
		wall_only: a timeline recorded before monotonic alignment (no column,
		no clock in the sidecar, which exists only with hz)."""
		with open(self.power_path, "w") as f:
			f.write("t,gpu0_w\n" if wall_only else "t,t_mono_ns,gpu0_w\n")
			for t, w, *mono in rows:
				if wall_only:
					f.write(f"{t!r},{w}\n")
				else:
					f.write(f"{t!r},{mono[0] if mono else self.mono_ns(t)},{w}\n")
		meta = sampling.power_meta([], hz=hz, counter_hz=0)
		if wall_only:
			meta.pop("clock")
		if hz is not None or not wall_only:
			with open(self.power_path + ".meta.json", "w") as f:
				json.dump(meta, f)

	def attribute(self, allow_uncovered=False):
		attribution_v2.attribute_run(self.spans, self.out, power=self.power_path,
		                             allow_uncovered=allow_uncovered)
		with open(os.path.join(self.out, "spans_attributed.jsonl")) as f:
			return {r["name"]: r for r in map(json.loads, f) if "span_id" in r}


class TestSubIntervalEstimates(Case):

	def test_no_sample_inside_uses_the_next_reading_times_the_duration(self):
		spans = self.record([("gpu:a", 0.02), ("cpu:b", 0.02)])
		a, b = spans["gpu:a"], spans["cpu:b"]
		self.power([(a["start_unix_s"] - 0.5, 100.0), (b["end_unix_s"] + 0.5, 300.0)])
		out = self.attribute()
		for name, span in (("gpu:a", a), ("cpu:b", b)):
			est = out[name]["estimates"]["gpu"]
			self.assertEqual(est["status"], "estimated")
			# the reading after the span, not 100 W and not the ~200 W an
			# interpolation between the two readings would give
			self.assertAlmostEqual(est["energy_j"], 300.0 * span["duration_s"], delta=1e-3)

	def test_sequential_short_spans_between_two_readings_get_the_same_power(self):
		# Different work, same estimated power: the estimate cannot tell them
		# apart. Only their durations differ.
		spans = self.record([("gpu:a", 0.01), ("cpu:b", 0.03), ("tool:c", 0.005)])
		first, last = spans["gpu:a"], spans["tool:c"]
		self.power([(first["start_unix_s"] - 0.05, 50.0), (last["end_unix_s"] + 0.05, 420.0)])
		out = self.attribute()
		watts = {n: out[n]["estimates"]["gpu"]["energy_j"] / spans[n]["duration_s"] for n in spans}
		for name, w in watts.items():
			self.assertAlmostEqual(w, 420.0, delta=0.5, msg=name)

	def test_one_sample_inside_uses_that_reading(self):
		spans = self.record([("llm:x", 0.03)])
		x = spans["llm:x"]
		mid = (x["start_unix_s"] + x["end_unix_s"]) / 2
		self.power([(x["start_unix_s"] - 0.5, 100.0), (mid, 250.0), (x["end_unix_s"] + 0.5, 300.0)])
		out = self.attribute()
		self.assertAlmostEqual(out["llm:x"]["estimates"]["gpu"]["energy_j"],
		                       250.0 * x["duration_s"], delta=1e-3)

	def test_estimates_never_become_measured_energy(self):
		spans = self.record([("gpu:a", 0.01)])
		a = spans["gpu:a"]
		self.power([(a["start_unix_s"] - 0.5, 100.0), (a["end_unix_s"] + 0.5, 300.0)], hz=10)
		row = self.attribute()["gpu:a"]
		self.assertIsNone(row["energy"]["gpu"]["energy_j"])
		self.assertNotEqual(row["energy"]["gpu"]["status"], "measured")
		self.assertIsNone(row["total"]["energy_j"])


class TestTimelineEdges(Case):

	def test_a_span_straddling_the_timeline_start_is_refused(self):
		spans = self.record([("tool:early", 0.02), ("llm:inside", 0.02)])
		early, inside = spans["tool:early"], spans["llm:inside"]
		start = (early["start_unix_s"] + early["end_unix_s"]) / 2     # mid-span
		self.power([(start, 100.0), (inside["end_unix_s"] + 0.5, 200.0)])
		with self.assertRaisesRegex(ValueError, "1 of 2 spans fall outside"):
			attribution_v2.attribute_run(self.spans, self.out, power=self.power_path)
		self.assertFalse(os.path.exists(os.path.join(self.out, "spans_attributed.jsonl")))

	def test_allowed_straddling_span_is_not_covered_and_never_extrapolated(self):
		spans = self.record([("tool:early", 0.02), ("llm:inside", 0.02)])
		early, inside = spans["tool:early"], spans["llm:inside"]
		start = (early["start_unix_s"] + early["end_unix_s"]) / 2
		self.power([(start, 100.0), (inside["end_unix_s"] + 0.5, 200.0)])
		out = self.attribute(allow_uncovered=True)
		est = out["tool:early"]["estimates"]["gpu"]
		self.assertEqual(est["status"], "unavailable")
		self.assertIsNone(est["energy_j"])
		self.assertEqual(out["tool:early"]["energy"]["cpu_package"]["reason"], "not_covered")
		self.assertEqual(out["llm:inside"]["estimates"]["gpu"]["status"], "estimated")

	def test_a_clock_step_that_uncovers_spans_is_named_in_the_refusal(self):
		# a timeline recorded before monotonic alignment: the sampler's last
		# rows are stamped after a 0.8 s backward step, so the timeline ends
		# before the second span (as seen under WSL2)
		spans = self.record([("tool:a", 0.02), ("llm:b", 0.02)])
		a, b = spans["tool:a"], spans["llm:b"]
		self.power([(a["start_unix_s"] - 0.5, 100.0), (b["end_unix_s"] + 0.1, 200.0),
		            (b["end_unix_s"] - 0.7, 200.0)], wall_only=True)
		with self.assertRaisesRegex(ValueError, r"spans fall outside the hardware timeline; no "
		                                        r"energy is attributed\. The timeline's wall "
		                                        r"clock stepped backwards 1 time\(s\)"):
			attribution_v2.attribute_run(self.spans, self.out, power=self.power_path)

	def test_the_same_clock_step_cannot_uncover_spans_on_the_monotonic_clock(self):
		# the regression for the WSL2 failure: identical wall stamps, but the
		# sampler's monotonic column kept counting through the step
		spans = self.record([("tool:a", 0.02), ("llm:b", 0.02)])
		a, b = spans["tool:a"], spans["llm:b"]
		t_last = b["end_unix_s"] + 0.1
		self.power([(a["start_unix_s"] - 0.5, 100.0), (t_last, 200.0),
		            (b["end_unix_s"] - 0.7, 200.0, self.mono_ns(t_last) + 100_000_000)])
		out = self.attribute()
		with open(os.path.join(self.out, "session_summary.json")) as f:
			timeline = json.load(f)["timeline"]
		self.assertEqual(timeline["backward_steps"], 1)           # still counted
		self.assertEqual(timeline["alignment"]["clock"], "monotonic")
		for name, span in spans.items():
			est = out[name]["estimates"]["gpu"]
			self.assertEqual(est["status"], "estimated", name)
			# 200 W, the reading after both spans (not a shifted window)
			self.assertAlmostEqual(est["energy_j"], 200.0 * span["duration_s"], delta=1e-3)

	def test_a_span_ending_on_the_last_sample_is_covered(self):
		spans = self.record([("llm:x", 0.02)])
		x = spans["llm:x"]
		self.power([(x["start_unix_s"] - 0.5, 100.0), (x["end_unix_s"], 200.0)])
		out = self.attribute()
		self.assertEqual(out["llm:x"]["estimates"]["gpu"]["status"], "estimated")


def mid(span):
	return (span["start_unix_s"] + span["end_unix_s"]) / 2


def report_text(out):
	from agent_energy_profiler import report
	return report.render_text(report.build(out))


class TestBriefRanking(Case):
	"""The brief ranks an estimate only when the GPU's reported power changed
	inside every span of the operation. The estimates themselves are the
	attribution's, unchanged."""

	def around(self, spans, inside=(), before=100.0, after=300.0):
		"""Readings 1 s before the first span and 1 s after the last, plus
		`inside`: [(t, watts)] placed by the caller."""
		first = min(s["start_unix_s"] for s in spans.values())
		last = max(s["end_unix_s"] for s in spans.values())
		return sorted([(first - 1.0, before), (first - 0.5, before + 1)] + list(inside)
		              + [(last + 0.5, after), (last + 1.0, after + 1)])

	def brief(self):
		out = self.attribute()
		b = brief.build(self.out)
		return out, b, {r["operation"]: r for r in b["rows"]}, " ".join(brief.render(b).split())

	def test_no_reading_inside_any_span_lists_estimates_without_ranking(self):
		spans = self.record([("gpu:a", 0.02), ("cpu:b", 0.02)])
		self.power(self.around(spans), hz=10)
		out, b, rows, text = self.brief()
		self.assertEqual(b["basis"], ("gpu", "estimated"))
		for name in spans:
			self.assertFalse(rows[name]["ranked"], name)
			self.assertIsNone(rows[name]["share"], name)
			self.assertEqual(rows[name]["notes"], ["limited"], name)
			# the value is the attribution's estimate, kept, not replaced
			self.assertEqual(rows[name]["energy_j"], out[name]["estimates"]["gpu"]["energy_j"])
		self.assertIn("Not ranked by energy", text)
		self.assertIn("2 of 2 have spans during which the GPU's reported power never changed "
		              "(limited)", text)
		self.assertIn("This is a check of time resolution, not of accuracy", text)
		self.assertIn("the estimate is kept and may be close", text)

	def test_a_power_update_inside_every_span_ranks_the_operations(self):
		spans = self.record([("gpu:a", 0.02), ("cpu:b", 0.02)])
		self.power(self.around(spans, [(mid(spans["gpu:a"]), 250.0),
		                               (mid(spans["cpu:b"]), 120.0)]), hz=10)
		out, b, rows, text = self.brief()
		self.assertTrue(all(r["ranked"] for r in rows.values()))
		self.assertEqual([r["operation"] for r in b["rows"]], ["gpu:a", "cpu:b"])
		self.assertIn("Operations ranked by ESTIMATED GPU energy (~)", text)
		# still shorter than the 10 Hz sampling interval: flagged, and the
		# estimate described as one reading times the duration
		for r in rows.values():
			self.assertEqual(r["notes"], ["short"], r["operation"])
		self.assertIn("one power reading", text)
		self.assertNotIn("limited", text)

	def test_repeated_readings_inside_a_span_are_not_updates(self):
		# a sampler faster than the hardware: several readings inside the span,
		# all repeating the value reported before it
		spans = self.record([("llm:x", 0.03)])
		x = spans["llm:x"]
		inside = [(x["start_unix_s"] + k * 0.005, 101.0) for k in range(1, 5)]
		self.power(self.around(spans, inside), hz=200)
		_, _, rows, _ = self.brief()
		self.assertFalse(rows["llm:x"]["ranked"])
		self.assertEqual(rows["llm:x"]["notes"], ["limited"])
		# one of those readings changes: the hardware reported a new value
		inside[2] = (inside[2][0], 140.0)
		self.power(self.around(spans, inside), hz=200)
		_, _, rows, _ = self.brief()
		self.assertTrue(rows["llm:x"]["ranked"])

	def test_one_span_without_an_update_unranks_the_operation_but_keeps_its_sum(self):
		spans = self.record([("tool:t", 0.02), ("llm:x", 0.02), ("tool:t2", 0.02)])
		# tool:t and tool:t2 share a label below; only tool:t gets an update
		with open(self.spans) as f:
			text = f.read().replace('"tool:t2"', '"tool:t"')
		with open(self.spans, "w") as f:
			f.write(text)
		self.power(self.around(spans, [(mid(spans["tool:t"]), 180.0),
		                               (mid(spans["llm:x"]), 260.0)]), hz=10)
		out, b, rows, text = self.brief()
		tool = rows["tool:t"]
		self.assertFalse(tool["ranked"])
		self.assertIn("limited 1/2", tool["notes"])
		with open(os.path.join(self.out, "spans_attributed.jsonl")) as f:
			ests = [r["estimates"]["gpu"]["energy_j"] for r in map(json.loads, f)
			        if r.get("name") == "tool:t"]
		self.assertEqual(len(ests), 2)
		self.assertAlmostEqual(tool["energy_j"], sum(ests), places=12)
		self.assertTrue(rows["llm:x"]["ranked"])
		self.assertEqual(rows["llm:x"]["share"], 1.0)      # of the ranked only

	def test_every_gpu_must_report_a_change(self):
		spans = self.record([("llm:x", 0.03)])
		x = spans["llm:x"]
		first, last = x["start_unix_s"], x["end_unix_s"]
		with open(self.power_path, "w") as f:
			f.write("t,t_mono_ns,gpu0_w,gpu1_w\n")
			for t, w0, w1 in ((first - 1.0, 100.0, 30.0), (first - 0.5, 101.0, 31.0),
			                  (mid(x), 200.0, 31.0), (last + 0.5, 210.0, 32.0)):
				f.write(f"{t!r},{self.mono_ns(t)},{w0},{w1}\n")
		with open(self.power_path + ".meta.json", "w") as f:
			json.dump(sampling.power_meta([], hz=10, counter_hz=0), f)
		_, _, rows, _ = self.brief()
		self.assertEqual(rows["llm:x"]["notes"], ["limited"])    # gpu1 repeated 31.0

	def test_a_moved_timeline_is_found_beside_the_spans_and_a_missing_one_is_reported(self):
		spans = self.record([("gpu:a", 0.02)])
		self.power(self.around(spans), hz=10)
		self.attribute()
		os.replace(self.power_path, os.path.join(self.out, "power.csv"))
		b = brief.build(self.out)
		self.assertIsNone(b["power_update_check_skipped"])
		self.assertEqual(b["rows"][0]["notes"], ["limited"])
		os.remove(os.path.join(self.out, "power.csv"))
		b = brief.build(self.out)
		text = " ".join(brief.render(b).split())
		# without the timeline: the estimate is kept, its eligibility unverified,
		# and it is not ranked (never a silent return to ranking everything)
		row = b["rows"][0]
		self.assertFalse(row["ranked"])
		self.assertIsNone(row["share"])
		self.assertIsNotNone(row["energy_j"])
		self.assertEqual(row["notes"], ["unverified (timeline not found)"])
		self.assertEqual(b["power_update_check_skipped"], "timeline not found")
		self.assertIn("1 of 1 have estimates whose power timeline could not be checked "
		              "(unverified)", text)
		self.assertIn("could not be checked (reason in the note), so the estimate (~) is "
		              "kept but not ranked", text)

	def test_a_timeline_that_is_not_the_one_attributed_is_unverified(self):
		spans = self.record([("gpu:a", 0.02), ("cpu:b", 0.02)])
		self.power(self.around(spans, [(mid(spans["gpu:a"]), 250.0),
		                               (mid(spans["cpu:b"]), 120.0)]), hz=10)
		out = self.attribute()
		with open(self.power_path, "a") as f:          # one more row than attributed
			t = max(s['end_unix_s'] for s in spans.values()) + 2.0
			f.write(f"{t!r},{self.mono_ns(t)},90.0\n")
		b = brief.build(self.out)
		for r in b["rows"]:
			self.assertFalse(r["ranked"], r["operation"])
			self.assertEqual(r["notes"], ["unverified (timeline differs from the one attributed)"])
			self.assertEqual(r["energy_j"], out[r["operation"]]["estimates"]["gpu"]["energy_j"])

	def test_a_timeline_whose_clock_stepped_back_is_unverified_and_warned(self):
		# a timeline recorded before monotonic alignment, with a wall-clock
		# step back after the spans (as WSL2 time sync does): the readings
		# inside the spans would pass, but matching by wall-clock time is no
		# longer trustworthy anywhere in the run
		spans = self.record([("gpu:a", 0.02), ("cpu:b", 0.02)])
		last = max(s["end_unix_s"] for s in spans.values())
		rows = self.around(spans, [(mid(spans["gpu:a"]), 250.0), (mid(spans["cpu:b"]), 120.0)])
		rows.insert(-1, (last + 0.2, 305.0))           # after last + 0.5: a backward step
		self.power(rows, hz=10, wall_only=True)
		out, b, by_op, text = self.brief()
		self.assertEqual(b["power_update_check_skipped"], "timeline clock stepped backwards")
		for name in spans:
			self.assertFalse(by_op[name]["ranked"], name)
			self.assertEqual(by_op[name]["notes"], ["unverified (timeline clock stepped backwards)"])
			self.assertEqual(by_op[name]["energy_j"], out[name]["estimates"]["gpu"]["energy_j"])
		self.assertIn("TIMELINE_CLOCK_STEP", b["warnings"])
		from agent_energy_profiler import report
		full = report.render_text(report.build(self.out))
		self.assertIn("stepped backwards 1 time(s)", " ".join(full.split()))
		# without the step: no warning, and the same spans are ranked
		del rows[-2]
		self.power(rows, hz=10, wall_only=True)
		_, b, by_op, _ = self.brief()
		self.assertNotIn("TIMELINE_CLOCK_STEP", b["warnings"])
		self.assertTrue(all(r["ranked"] for r in by_op.values()))

	def test_a_wall_clock_step_does_not_unverify_a_monotonic_timeline(self):
		# the same stepped wall stamps, recorded with the monotonic column:
		# spans are matched on the monotonic clock, which the step never moved
		spans = self.record([("gpu:a", 0.02), ("cpu:b", 0.02)])
		last = max(s["end_unix_s"] for s in spans.values())
		rows = self.around(spans, [(mid(spans["gpu:a"]), 250.0), (mid(spans["cpu:b"]), 120.0)])
		# a row 0.7 s on the monotonic clock after the one before it, stamped
		# 0.3 s earlier on the wall clock
		rows = [(t, w, self.mono_ns(t)) for t, w in rows]
		rows.insert(-1, (last + 0.2, 305.0, rows[-2][2] + 200_000_000))
		rows[-1] = (rows[-1][0], rows[-1][1], rows[-2][2] + 300_000_000)
		self.power(rows, hz=10)
		out, b, by_op, text = self.brief()
		with open(os.path.join(self.out, "session_summary.json")) as f:
			self.assertEqual(json.load(f)["timeline"]["backward_steps"], 1)
		self.assertIsNone(b["power_update_check_skipped"])
		self.assertNotIn("TIMELINE_CLOCK_STEP", b["warnings"])
		self.assertTrue(all(r["ranked"] for r in by_op.values()))
		full = " ".join(report_text(self.out).split())
		self.assertIn("clocks spans matched to the timeline on the monotonic clock", full)

	def test_the_share_line_gives_its_denominator(self):
		# one ranked operation is 100% of the ranked total, not of the run
		spans = self.record([("gpu:a", 0.02), ("cpu:b", 0.02)])
		self.power(self.around(spans, [(mid(spans["gpu:a"]), 250.0)]), hz=10)
		_, b, rows, text = self.brief()
		self.assertEqual(rows["gpu:a"]["share"], 1.0)
		total = format(rows["gpu:a"]["energy_j"], ",.3f")
		self.assertIn(f"share: of ~{total} J, the total of the 1 ranked operation (estimated "
		              f"GPU); not of the whole run or of unranked rows.", text)

	def test_ranked_and_limited_wording_never_claims_accuracy(self):
		spans = self.record([("gpu:a", 0.02), ("cpu:b", 0.02)])
		self.power(self.around(spans, [(mid(spans["gpu:a"]), 250.0)]), hz=10)
		_, b, rows, text = self.brief()
		self.assertTrue(rows["gpu:a"]["ranked"])
		self.assertFalse(rows["cpu:b"]["ranked"])
		self.assertIn("a time-resolution check, not an accuracy check", text)
		self.assertIn("ranked estimates are not validated either", text)
		for claim in ("accurate", "validated estimate", "verified estimate", "reliable"):
			self.assertNotIn(claim, text.lower())

	def test_the_html_view_applies_the_same_rule_to_hierarchy_paths(self):
		from agent_energy_profiler import view_model
		spans = self.record([("gpu:a", 0.02), ("cpu:b", 0.02)])
		self.power(self.around(spans, [(mid(spans["gpu:a"]), 250.0)]), hz=10)
		self.attribute()
		view = view_model.build(self.out)
		ops = {r["name"]: r for r in view["operations"]}
		paths = {tuple(r["path"]): r for r in view["paths"]}
		self.assertTrue(ops["gpu:a"]["ranked"] and paths[("gpu:a",)]["ranked"])
		self.assertFalse(ops["cpu:b"]["ranked"] or paths[("cpu:b",)]["ranked"])
		self.assertIn("limited", paths[("cpu:b",)]["notes"])
		self.assertIn("limited", view["legend"])


if __name__ == "__main__":
	unittest.main()
