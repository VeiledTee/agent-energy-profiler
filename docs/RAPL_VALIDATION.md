# RAPL on native Linux: first validation

**Status: collection works on one native Linux machine. Accuracy is not
validated.** This records what a first run on real CPU/DRAM counters showed,
what it did not show, and one bug it found. It is not an accuracy result: no
value here was compared with a physical power measurement.

The GPU findings of this project (RTX 4090 under WSL2) are separate and are
unchanged: [NVML_COUNTER_VALIDATION.md](NVML_COUNTER_VALIDATION.md),
[SHORT_SPANS.md](SHORT_SPANS.md). WSL2 exposes no RAPL, so before this the CPU
and DRAM path had been tested only with synthetic counters.

## 1. Host and software

| | |
|---|---|
| Machine | one desktop-class server, Intel Core i7-10700 (one socket), no NVIDIA GPU |
| OS | Ubuntu 24.04, kernel 6.8.0-138-generic |
| Virtualisation | none: `systemd-detect-virt` returned `none` |
| Python | 3.12.3 |
| Profiler | commit `d6bd0bce3c1816065b134d2e822397ba50a16c23` (0.5.0 development) |
| Access | the package and DRAM `energy_uj` files were readable only after the operator temporarily changed their permissions; by default they are root-only |

Host name, user, paths and boot identifiers are deliberately not recorded.

## 2. What is claimed, and on what evidence

The evidence is kept in five separate levels. A higher level does not follow
from a lower one.

### 2.1 Counter detection and access (observed)

- The host lists these powercap zones, all with a declared wrap range of
  262,143,328,850 µJ: `intel-rapl:0` (package-0), `intel-rapl:0:0` (core),
  `intel-rapl:0:1` (uncore), `intel-rapl:0:2` (dram), `intel-rapl:1` (psys),
  and the memory-mapped duplicates `intel-rapl-mmio:0` (package-0) and
  `intel-rapl-mmio:0:0` (dram).
- In the 20 s recording of section 4, only `intel-rapl:0` and
  `intel-rapl:0:2` produced values (202 rows each). Core, uncore, psys and
  both `intel-rapl-mmio` zones were present in the file as empty columns.
- Package and DRAM were readable here only after a permission change. That
  change is the operator's, and its exact form was not recorded for this
  document. Without it the counters are unreadable to an ordinary user and the
  profiler reports CPU package and DRAM as `n/a`.

### 2.2 CPU package and DRAM energy collection (observed)

| | |
|---|---|
| Workload | `sum(i * i for i in range(100_000_000))` |
| Mode | sampled (auto) |
| Duration | 5.95 s |
| CPU package | 163.553 J, measured |
| DRAM | 5.511 J, measured |
| GPU | `n/a`: no NVIDIA GPU, correctly left out and not counted as zero |

Averages are about 27.5 W (package) and 0.93 W (DRAM) over the run. That is
arithmetic on the two figures above, not a check of them.

### 2.3 Operation-level attribution (observed, one recording)

Three nested spans, `workflow:complete` > `cpu:compute` > `cpu:verify`:

- CPU package was measured for 3 of 3 spans.
- Exclusive CPU energy: `cpu:compute` 163.550 J, the parent 0.003 J,
  `cpu:verify` displayed as 0.000 J (rounding; its value is smaller than the
  display precision).

Exclusive energy is a span's inclusive energy minus its direct children's
inclusive energy (`accounting.py`). The
three numbers sum to the whole-run package figure to within the displayed
precision. That the verification span is small is expected of the workload and
is not evidence that spans this short are measured accurately (section 5).

### 2.4 Internal arithmetic (verified)

The 20 s recording of section 4 was replayed through the profiler and
recomputed independently from its own CSV (linear interpolation of the raw
cumulative counter between the bracketing rows, wraparound unwrapped with the
declared range, written without profiler code). The two agreed exactly:

| Domain | Profiler | Independent | Column used | Samples in window |
|---|---|---|---|---|
| CPU package | 586.347179 J | 586.347179 J | `rapl_package-0_intel-rapl:0_uj` | 199 |
| DRAM | 18.628869 J | 18.628869 J | `rapl_dram_intel-rapl:0:2_uj` | 199 |

The program window was 20.009 s on the monotonic clock. The recording's rows
were non-decreasing on both clocks; no counter decrease occurred, so no wrap
was involved. Splitting the run into two halves gave two measured values that
summed to the whole. This verifies column selection, windowing and
arithmetic. Both calculations interpolate in the same way, so it does not
test whether interpolation is the right method.

### 2.5 Independent physical accuracy (not validated)

No external power meter, no wall meter and no second instrument was used. The
figures above are what the counters reported, converted to joules. Whether the
counters reflect the energy the machine drew is not known from this work.
Nothing here supports an uncertainty statement. See
[HARDWARE_VALIDATION_PROTOCOL.md](HARDWARE_VALIDATION_PROTOCOL.md), question
Q5.

### 2.6 The example workflow, `--rounds 10` (observed, same host)

`examples/cpu_workflow/workflow.py --rounds 10` was run on the same machine
with its existing profiler install (0.5.0, with the alias fix of section 3,
without the `interpolated` note below), Python 3.12.3. No permissions were
changed for this run and nothing was installed; the counters were still
readable from the earlier change.

| | |
|---|---|
| Run | 5.93 s of spans (6.36 s wall including start-up), 10 rounds, sampled mode |
| Spans | 71: one `pipeline:run` with 70 children (four stage and three `verify:` spans per round), all `ok` |
| CPU package | 147.488 J, measured for 71 of 71 spans (average 24.9 W) |
| DRAM | 8.450 J, measured for 71 of 71 spans (average 1.43 W) |
| GPU | `n/a` (`no_counter`) for all spans, never 0 |
| Checks | all verification steps passed (sort order, sieve against trial division, round trip); exit status 0 |
| Sources | `intel-rapl:0` and `intel-rapl:0:2` only; both `intel-rapl-mmio` aliases listed under `excluded_columns` |

Exclusive accounting was consistent: the root keeps only what its children do
not cover (0.150 J package, 0.0087 J DRAM), and the exclusive values of all 71
spans sum exactly to the root's inclusive energy. An independent recomputation
from the recording's CSV agreed with the profiler to 0.0 J for the root and
three leaf spans in both domains. As in 2.4, that checks column selection and
arithmetic with the same interpolation, not physical accuracy.

**This is not an isolated-workload benchmark.** A game server (PalServer) was
running on the host at about 114% of one core during this run. RAPL reports the
whole package and its DRAM, so the figures above are device-wide readings under
that background load, and include it. They say what the machine drew while the
workflow ran, not what the workflow cost, and another run under different
load would differ.

The brief on the server did not mark short spans, because that install
predates the `interpolated` note. Replaying the recording through the current
code marks `verify:primes` (about 42 ms), `io:serialize` (about 3.6 ms) and
`verify:roundtrip` (about 0.9 ms), which are shorter than the 100 ms sampling
interval. Those spans' values are interpolated between two counter readings
and are not precisely known.

## 3. The `intel-rapl` and `intel-rapl-mmio` alias bug

On Intel hosts the same package and DRAM counters are listed under two powercap
control types: `intel-rapl` (MSR) and `intel-rapl-mmio` (memory-mapped). Their
zone numbering differs (DRAM is `:0:2` on MSR and `:0:0` on mmio). The sampler
records every zone it finds.

**Failure.** On this host the mmio zones are unreadable, so `power.csv` carried
two always-empty columns beside the readable ones. A RAPL group is summed only
when every column in it can be differenced, which is correct for several
sockets. The empty alias therefore made package and DRAM
`unavailable / insufficient_samples` for the whole program, every span and the
reports, although the readable columns had 199 in-window samples. The run
that exposed it is the 20 s recording of section 4; its original result was
`insufficient_samples` for both domains.

A second defect in the same rule would have appeared on a host where both
interfaces are readable: the same joules would have been summed twice.

**Fix** (`d6bd0bc`, `select_rapl_sources`). Columns are aliases of one physical
domain only if they are in the same domain group, name the same socket (the
first number of the zone path) and come from different control types. One
control type is used: `intel-rapl` first, then others, taking the first whose
columns can all be differenced. Columns left out are reported as
`excluded_columns` on the domain (`unreadable_alternative` or
`duplicate_interface`). Columns of one control type are never collapsed, so
several sockets still sum and a socket with no readable counter still makes the
total unavailable. See [PROVENANCE.md](PROVENANCE.md) and
[CHANGELOG.md](../CHANGELOG.md) for the full statement and what did not change.

**Tested with synthetic fixtures** (`tests/test_rapl_aliases.py`): unreadable
and readable aliases, two packages, wraparound, missing domains. **Not tested
on hardware:** two readable interfaces on one host (the selection prefers
`intel-rapl` and does not compare the two), and more than one socket.

## 4. The recordings

| | Purpose | Where |
|---|---|---|
| 5.95 s nested-span run | section 2.2 and 2.3 | not archived in this repository; the figures are as reported by the operator |
| 20 s `python -c` busy loop, 202 rows at 10 Hz | alias bug and replay, section 2.4 and 3 | not archived: its sidecar carries a boot identifier |
| `cpu_workflow --rounds 10`, 62 rows at 10 Hz | section 2.6 | not archived (same reason) |

Neither recording is stored here, so the figures in 2.2 and 2.3 cannot be
re-derived from this repository. The 20 s recording had been made by profiler
0.5.0 before the fix; the replay used the code of `d6bd0bc`. The replay's
operation-level check used three synthetic spans built from the recording's
own stamps, since that run had no spans of its own.

## 5. Limitations

- One CPU, one socket, one native Linux machine. Nothing is known about other
  Intel generations, AMD (`amd_energy` is handled but unexercised on real
  hardware here) or multi-socket hosts.
- No real multi-socket test: summation across sockets is tested only with
  synthetic counters.
- The two RAPL interfaces were never both readable on the same run, so they
  were not compared with each other.
- No GPU measurement on this host. The GPU findings come from a different
  machine and are not combined with these.
- RAPL reports the energy of hardware domains: the whole package and its
  DRAM, including other processes, the kernel and idle draw. It is not the
  consumption of the profiled process.
- One successful nested-span recording does not show that short spans are
  accurate. The counter's update interval was not characterised on this host
  (`rapl_update_interval_s` stays null), and the span-level 0.000 J above is
  a rounding of a value below the display precision, not a measured zero.
- The `--rounds 10` run of section 2.6 was made with another process using
  the CPU. Its readings are device-wide under that load, not a measurement of
  the workload alone.
- The operator's permission change is a precondition. Without it the same
  profiler reports `n/a`.

## 6. Testing your own machine

This page is a record of one machine. To see whether the profiler can read and
report the counters on yours, use
[examples/cpu_workflow](../examples/cpu_workflow/README.md) (`--check-rapl`,
then a run with a brief and an offline HTML report). That shows collection, not
accuracy.

## 7. What would extend this

In order of value: an external meter on the CPU rails or a calibrated wall
meter ([HARDWARE_VALIDATION_PROTOCOL.md](HARDWARE_VALIDATION_PROTOCOL.md)); a
host where both interfaces are readable, to compare them; a multi-socket host;
a measurement of the RAPL update interval, to say what a short span can
resolve.
