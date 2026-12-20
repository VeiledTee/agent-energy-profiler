"""One physical RAPL domain exposed by two powercap interfaces.

On an Intel host `intel-rapl` (MSR) and `intel-rapl-mmio` both list package-0
and its DRAM, and on current kernels the mmio zones are root-only. The
sampler records every zone it finds, so power.csv carries an always-empty
alias column beside the readable one. A domain group is summed only when every
column in it yields a delta, so the empty alias made a measured counter
`unavailable / insufficient_samples`. The reverse hazard is two readable
aliases being summed, which counts the same joules twice.

The fixtures below are written by hand: nothing here touches sysfs, a clock
or a sampler. The first test uses the exact column set of a recording from an
i7-10700 host (native Ubuntu 24.04, no GPU).
"""

import json
import os
import tempfile
import unittest

from agent_energy_profiler import attribution, attribution_v2, measurement as m
from agent_energy_profiler.attribution_v2 import Timeline

from test_clock_alignment import W0, span, write_spans

META = "agent_energy_profiler.power_meta"

# the recording's column set, in its order
PKG_MMIO = "rapl_package-0_intel-rapl-mmio:0_uj"
DRAM_MMIO = "rapl_dram_intel-rapl-mmio:0:0_uj"
PKG = "rapl_package-0_intel-rapl:0_uj"
CORE = "rapl_core_intel-rapl:0:0_uj"
UNCORE = "rapl_uncore_intel-rapl:0:1_uj"
DRAM = "rapl_dram_intel-rapl:0:2_uj"
PSYS = "rapl_psys_intel-rapl:1_uj"
PKG1 = "rapl_package-1_intel-rapl:1_uj"
PKG1_MMIO = "rapl_package-1_intel-rapl-mmio:1_uj"

N = 6                                     # rows, one per second: t = W0 + 0..5
EMPTY = [None] * N


def ramp(start_uj, watts):
	"""A cumulative counter (uJ) advancing `watts` joules per second."""
	return [start_uj + i * watts * 1e6 for i in range(N)]


class Recording(unittest.TestCase):

	def setUp(self):
		self._tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self._tmp.cleanup)
		self.d = self._tmp.name
		self.power = os.path.join(self.d, "power.csv")

	def write(self, columns, ranges=None):
		"""power.csv with these RAPL columns ({name: values, None = empty cell})
		and a sidecar declaring the given wrap ranges."""
		names = list(columns)
		with open(self.power, "w") as f:
			f.write(",".join(["t"] + names) + "\n")
			for i in range(N):
				cells = [repr(W0 + i)] + ["" if columns[n][i] is None else repr(columns[n][i])
				                         for n in names]
				f.write(",".join(cells) + "\n")
		with open(self.power + ".meta.json", "w") as f:
			json.dump({"format": META, "version": 2,
			           "rapl_max_energy_range_uj": ranges or {}}, f)

	def domain(self, name, t0=1.0, t1=4.0):
		tl = Timeline(self.power)
		return tl.rapl_domain(name, W0 + t0, W0 + t1)


class TestRecordedHost(Recording):
	"""The i7-10700 recording: mmio aliases unreadable, core/uncore/psys too."""

	COLUMNS = {PKG_MMIO: EMPTY, DRAM_MMIO: EMPTY, PKG: ramp(145_016_615_084, 10),
	           CORE: EMPTY, UNCORE: EMPTY, DRAM: ramp(50_194_726_481, 2), PSYS: EMPTY}
	RANGE = 262_143_328_850

	def setUp(self):
		super().setUp()
		self.write(self.COLUMNS, {c: self.RANGE for c in self.COLUMNS})

	def test_package_and_dram_are_measured_from_the_readable_counters(self):
		pkg, dram = self.domain("cpu_package"), self.domain("dram")
		self.assertEqual(pkg["status"], m.MEASURED)
		self.assertAlmostEqual(pkg["energy_j"], 30.0)
		self.assertEqual(dram["status"], m.MEASURED)
		self.assertAlmostEqual(dram["energy_j"], 6.0)

	def test_the_columns_used_are_the_readable_ones(self):
		self.assertEqual([r["column"] for r in self.domain("cpu_package")["raw"]], [PKG])
		self.assertEqual([r["column"] for r in self.domain("dram")["raw"]], [DRAM])

	def test_the_left_out_alias_is_reported_not_hidden(self):
		pkg = self.domain("cpu_package")
		self.assertEqual(pkg["excluded_columns"], [{
			"column": PKG_MMIO, "reason": "unreadable_alternative", "same_domain_as": [PKG]}])
		self.assertEqual(self.domain("dram")["excluded_columns"][0]["column"], DRAM_MMIO)

	def test_core_stays_unavailable_and_diagnostic_and_is_not_zero(self):
		core = self.domain("cpu_core")
		self.assertIsNone(core["energy_j"])
		self.assertEqual(core["status"], m.UNAVAILABLE)
		self.assertEqual(core["reason"], "insufficient_samples")
		self.assertTrue(core["diagnostic"])

	def test_the_whole_program_window_is_measured(self):
		window, _ = attribution_v2.whole_window(
			Timeline(self.power), (W0 + 1, W0 + 4), (None, None), m.Resolution.unknown())
		self.assertEqual(window["domains"]["cpu_package"]["status"], m.MEASURED)
		self.assertAlmostEqual(window["domains"]["cpu_package"]["energy_j"], 30.0)
		self.assertAlmostEqual(window["domains"]["dram"]["energy_j"], 6.0)

	def test_a_span_is_attributed(self):
		spans = os.path.join(self.d, "spans.jsonl")
		write_spans(spans, [span("tool:a", (W0 + 1.0, W0 + 4.0), (10, 20))], clock=None)
		out = os.path.join(self.d, "out")
		attribution_v2.attribute_run(spans, out, power=self.power)
		with open(os.path.join(out, "spans_attributed.jsonl")) as f:
			rec = [json.loads(line) for line in f][-1]
		self.assertAlmostEqual(rec["energy"]["cpu_package"]["energy_j"], 30.0)
		self.assertAlmostEqual(rec["energy"]["dram"]["energy_j"], 6.0)
		self.assertEqual(rec["energy"]["cpu_package"]["status"], m.MEASURED)

	def test_the_summary_does_not_count_a_left_out_alias_as_missing_a_range(self):
		self.write(self.COLUMNS, {PKG: self.RANGE, DRAM: self.RANGE})
		# PKG_MMIO and DRAM_MMIO are left out; CORE, UNCORE and PSYS are
		# still counted, exactly as before
		self.assertEqual(Timeline(self.power).n_rapl_columns_without_range, 3)


class TestReadableAliases(Recording):

	def test_two_readable_interfaces_are_counted_once(self):
		self.write({PKG_MMIO: ramp(7, 10), PKG: ramp(9, 10),
		            DRAM_MMIO: ramp(3, 2), DRAM: ramp(5, 2)})
		pkg, dram = self.domain("cpu_package"), self.domain("dram")
		self.assertAlmostEqual(pkg["energy_j"], 30.0)      # not 60
		self.assertAlmostEqual(dram["energy_j"], 6.0)      # not 12
		self.assertEqual(pkg["excluded_columns"][0]["reason"], "duplicate_interface")
		self.assertEqual(pkg["excluded_columns"][0]["column"], PKG_MMIO)

	def test_the_msr_interface_is_preferred_when_both_are_readable(self):
		# different slopes, so the value shows which one was read
		self.write({PKG_MMIO: ramp(0, 99), PKG: ramp(0, 10)})
		self.assertAlmostEqual(self.domain("cpu_package")["energy_j"], 30.0)

	def test_the_choice_does_not_depend_on_column_order(self):
		self.write({PKG: ramp(0, 10), PKG_MMIO: ramp(0, 99)})
		self.assertAlmostEqual(self.domain("cpu_package")["energy_j"], 30.0)

	def test_the_mmio_counter_stands_in_when_the_msr_one_is_unreadable(self):
		self.write({PKG: EMPTY, PKG_MMIO: ramp(0, 10)})
		pkg = self.domain("cpu_package")
		self.assertAlmostEqual(pkg["energy_j"], 30.0)
		self.assertEqual(pkg["excluded_columns"][0]["column"], PKG)

	def test_an_alias_with_one_reading_is_not_usable(self):
		sparse = [None, None, 5.0, None, None, None]
		self.write({PKG: sparse, PKG_MMIO: ramp(0, 10)})
		self.assertAlmostEqual(self.domain("cpu_package")["energy_j"], 30.0)

	def test_no_exclusion_is_reported_when_there_is_no_alias(self):
		self.write({PKG: ramp(0, 10)})
		self.assertNotIn("excluded_columns", self.domain("cpu_package"))


class TestMissingAndUnreadable(Recording):

	def test_both_aliases_unreadable_is_unavailable_not_zero(self):
		self.write({PKG: EMPTY, PKG_MMIO: EMPTY, DRAM: ramp(0, 2)})
		pkg = self.domain("cpu_package")
		self.assertIsNone(pkg["energy_j"])
		self.assertEqual(pkg["status"], m.UNAVAILABLE)
		self.assertEqual(pkg["reason"], "insufficient_samples")
		self.assertAlmostEqual(self.domain("dram")["energy_j"], 6.0)

	def test_a_missing_domain_has_no_counter(self):
		self.write({PKG: ramp(0, 10)})
		dram = self.domain("dram")
		self.assertIsNone(dram["energy_j"])
		self.assertEqual(dram["status"], m.UNAVAILABLE)
		self.assertEqual(dram["reason"], "no_counter")

	def test_no_rapl_columns_at_all(self):
		self.write({})
		for name in ("cpu_package", "dram", "cpu_core"):
			d = self.domain(name)
			self.assertIsNone(d["energy_j"])
			self.assertEqual(d["reason"], "no_counter")

	def test_a_single_unreadable_column_without_an_alias_stays_unavailable(self):
		self.write({PKG: EMPTY, DRAM: ramp(0, 2)})
		self.assertIsNone(self.domain("cpu_package")["energy_j"])

	def test_a_counter_going_backwards_without_a_range_stays_invalid(self):
		values = [0.0, 10e6, 20e6, 5e6, 15e6, 25e6]
		self.write({PKG: values, PKG_MMIO: EMPTY})
		pkg = self.domain("cpu_package")
		self.assertIsNone(pkg["energy_j"])
		self.assertEqual(pkg["status"], m.INVALID)
		self.assertEqual(pkg["reason"], "counter_discontinuity")

	def test_a_readable_alias_does_not_repair_a_discontinuous_counter(self):
		# the alias choice is about readability, not about agreement: the
		# chosen counter's own defect is reported, not papered over
		values = [0.0, 10e6, 20e6, 5e6, 15e6, 25e6]
		self.write({PKG: values, PKG_MMIO: ramp(0, 10)})
		self.assertEqual(self.domain("cpu_package")["status"], m.INVALID)


class TestMultiplePackages(Recording):

	def test_two_packages_sum_and_each_alias_is_left_out(self):
		self.write({PKG: ramp(0, 10), PKG1: ramp(0, 4),
		            PKG_MMIO: ramp(0, 10), PKG1_MMIO: ramp(0, 4)})
		pkg = self.domain("cpu_package")
		self.assertAlmostEqual(pkg["energy_j"], 42.0)      # (10 + 4) W * 3 s
		self.assertEqual([r["column"] for r in pkg["raw"]], [PKG, PKG1])
		self.assertEqual({r["column"] for r in pkg["excluded_columns"]},
		                 {PKG_MMIO, PKG1_MMIO})

	def test_two_packages_without_aliases_are_unchanged(self):
		self.write({PKG: ramp(0, 10), PKG1: ramp(0, 4)})
		self.assertAlmostEqual(self.domain("cpu_package")["energy_j"], 42.0)

	def test_a_package_with_no_readable_counter_makes_the_total_unavailable(self):
		# socket 1 has no readable interface at all: socket 0's counter alone
		# would present half the machine as the whole
		self.write({PKG: ramp(0, 10), PKG_MMIO: EMPTY, PKG1: EMPTY, PKG1_MMIO: EMPTY})
		pkg = self.domain("cpu_package")
		self.assertIsNone(pkg["energy_j"])
		self.assertEqual(pkg["reason"], "insufficient_samples")

	def test_each_socket_picks_its_own_readable_interface(self):
		self.write({PKG: ramp(0, 10), PKG_MMIO: EMPTY, PKG1: EMPTY, PKG1_MMIO: ramp(0, 4)})
		self.assertAlmostEqual(self.domain("cpu_package")["energy_j"], 42.0)


class TestWraparound(Recording):

	RANGE = 100_000_000          # 100 J

	def test_a_wrap_is_unwrapped_with_the_chosen_counters_own_range(self):
		# 40 J/s over a 100 J range: 0, 40, 80, 20(wrap), 60, 100->0
		wrapped = [0.0, 40e6, 80e6, 20e6, 60e6, 0.0]
		self.write({PKG: wrapped, PKG_MMIO: EMPTY},
		           {PKG: self.RANGE, PKG_MMIO: self.RANGE})
		self.assertAlmostEqual(self.domain("cpu_package")["energy_j"], 120.0)

	def test_a_wrap_in_one_alias_is_not_added_to_the_other(self):
		wrapped = [0.0, 40e6, 80e6, 20e6, 60e6, 0.0]
		self.write({PKG: wrapped, PKG_MMIO: [v + 5e6 for v in wrapped]},
		           {PKG: self.RANGE, PKG_MMIO: self.RANGE})
		self.assertAlmostEqual(self.domain("cpu_package")["energy_j"], 120.0)

	def test_two_packages_wrap_with_their_own_ranges(self):
		small = 50_000_000
		# socket 0 draws 15 J/s through a 50 J range and wraps at rows 2 and 5;
		# socket 1 draws 5 J/s and never wraps
		self.write({PKG: [30e6, 45e6, 10e6, 25e6, 40e6, 5e6],
		            PKG1: ramp(0, 5)},
		           {PKG: small, PKG1: self.RANGE})
		self.assertAlmostEqual(self.domain("cpu_package")["energy_j"], 3 * 15.0 + 3 * 5.0)


class TestSelectRaplSources(unittest.TestCase):

	def test_columns_it_cannot_parse_are_left_alone(self):
		cols = {"rapl_Esocket0_hwmon3_uj": [1.0, 2.0], "rapl_Esocket1_hwmon3_uj": [1.0, 2.0],
		        "rapl_Ecore0_hwmon3_uj": [None, None]}
		kept, excluded = attribution.select_rapl_sources(cols)
		self.assertEqual(kept, cols)
		self.assertEqual(excluded, [])

	def test_one_control_type_is_never_collapsed(self):
		# two dram sub-zones of one socket on a single interface are two counters
		cols = {"rapl_dram_intel-rapl:0:2_uj": [1.0, 2.0],
		        "rapl_dram_intel-rapl:0:3_uj": [None, None]}
		kept, excluded = attribution.select_rapl_sources(cols)
		self.assertEqual(kept, cols)
		self.assertEqual(excluded, [])

	def test_the_input_is_not_modified(self):
		cols = {PKG: [1.0, 2.0], PKG_MMIO: [None, None]}
		attribution.select_rapl_sources(cols)
		self.assertEqual(list(cols), [PKG, PKG_MMIO])

	def test_classification_still_drops_psys_and_never_adds_core(self):
		cols = {PKG: [1.0, 2.0], CORE: [1.0, 2.0], PSYS: [1.0, 2.0], DRAM: [1.0, 2.0]}
		pkg, core, dram, excluded = attribution.classify_rapl_sources(cols)
		self.assertEqual((list(pkg), list(core), list(dram)), ([PKG], [CORE], [DRAM]))
		self.assertEqual(excluded, [])

	def test_the_legacy_v1_sum_counts_the_domain_once(self):
		ts = [float(i) for i in range(N)]
		cols = {PKG: ramp(0, 10), PKG_MMIO: ramp(0, 10)}
		pkg, _, _, _ = attribution.classify_rapl_sources(cols)
		self.assertAlmostEqual(attribution.sum_domain(ts, pkg, 1.0, 4.0), 30.0)


if __name__ == "__main__":
	unittest.main()
