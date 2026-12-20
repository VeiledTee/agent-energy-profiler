# Short operations: what per-span values can and cannot show

**Question.** For operations from about 1 ms to 10 s, what does the profiler
measure reliably, what does it only estimate, and when does an estimate stop
carrying information about the operation itself?

**Short answer** (default `sampled` mode, development host):

- **Time is reliable at every duration tested.** A span costs ~16 µs. The
  sampler process did not measurably change the duration of 2 ms or 20 ms
  operations.
- **Per-span GPU energy of sub-second operations that alternate with other
  work carries no information about the operation.** A GPU-heavy and a
  CPU-only operation of the same length, run alternately, got the same
  estimated power at 2–50 ms (ratio 0.96–0.97) and at 500 ms (1.00). At
  200 ms the CPU operation got *more* (0.87). From 2 s they separate (1.55),
  and at 5 s more clearly (3.6), still well below the ~9–11 the counter shows
  for the same operations run in isolated blocks.
- **Totals over longer windows agree with the counter.** Summed over a whole
  12–30 s condition, the span estimates were 0.93–1.04 of the energy counter.
  Agreement in total does not make the split between operations right.
- **Short operations repeated back to back agree with the counter as a
  group.** In a 6 s block of 2 ms GPU operations, the per-operation estimate
  was 0.90–0.92 of the counter's per-operation value (0.95–0.98 for 15 s
  blocks), the same as for 500 ms operations.
- **A faster sampler does not help on this GPU.** The driver's averaged power
  changes only every 100 ms. At 50 Hz most samples repeat the previous value,
  and every result above was the same at 10 Hz and 50 Hz.
- **The brief report ranks an estimate only when the timeline holds a
  reading of the span's own power.** That means the GPU's reported power
  changed inside every span of the operation
  ([policy](#how-the-brief-report-ranks-estimates)). This is a check of
  temporal information, not of accuracy. On this data it leaves every
  operation of 50 ms or less unranked, and it does not catch the 200 ms
  inversion.

### Counter agreement is not accuracy

Every ratio in this document compares two readings of the same device
through the same driver: the cumulative energy counter and the averaged
power value. Agreement between them is **internal consistency**. It shows
that the estimate and the counter tell the same story, not that either is
correct. Both come from the board's own power monitoring, so a bias they
share would not show at all. The counter is used here as a *reference for
comparison*, not as ground truth. On long steady windows the two already
differ by 2–4% ([NVML_COUNTER_VALIDATION.md](NVML_COUNTER_VALIDATION.md)),
and nothing here says which is closer. **External accuracy** needs an
independent instrument (a wall meter or an in-line DC power meter on the GPU's
supply) measuring the same windows. None was used. No value in this
document is an accuracy claim.

## What holds on every host, and what was measured on one

| Finding | Scope | Evidence |
|---|---|---|
| A span with fewer than two power readings inside gets one reading (the first at or after its start) × its duration; it is not interpolated | every host: it is the attribution method | `tests/test_short_spans.py` |
| Sequential spans between the same two readings get the same estimated power, whatever they did | every host | `tests/test_short_spans.py` |
| A span partly outside the sampler's timeline is refused, or with `--allow-uncovered` marked `not_covered`; it is never extrapolated | every host | `tests/test_short_spans.py` |
| Estimates never fill a measured field or a total | every host | `tests/test_short_spans.py`, `tests/test_measurement_modes.py` |
| The brief and HTML reports rank an estimate only when the reported power changed inside every span of the operation (eligibility, not accuracy); without the matching timeline, estimates are `unverified` and unranked | every host: a report rule | `tests/test_short_spans.py` (`TestBriefRanking`) |
| Averaged power updates every 100 ms, lags load changes by hundreds of ms | RTX 4090, driver 610.88, WSL2 | this experiment; M4 step test |
| The separation ratios, overhead and sampler numbers below | the same host | this experiment |
| Per-span counter reads (`direct`) lower the counter ~10 ms per read | the same host | [NVML_COUNTER_VALIDATION.md](NVML_COUNTER_VALIDATION.md) |

Other GPUs and drivers may update averaged power at a different rate, or
average over a different window. On those the duration thresholds below move.
Run the experiment there before applying these numbers.

## Experiment

`tools/short_span/experiment.py` (collect) and `tools/short_span/analyze.py`
(summarise). Summary: [results/short_span/summary.md](../results/short_span/summary.md).
A compact copy of the raw data is in `results/short_span/raw/`. `analyze.py`
reproduces the summary from it byte for byte.

- **Host:** NVIDIA RTX 4090, driver 610.88, WSL2, AMD Ryzen 7 7800X3D,
  Python 3.12.3, PyTorch 2.14.1+cu130, profiler 0.5.0 (working tree). No
  RAPL (WSL2), so only GPU energy.
- **Operations, real work, no sleeps.** `gpu`: back-to-back 2048×2048 fp16
  matrix multiplies (111.7 µs each), then `torch.cuda.synchronize()`. `cpu`:
  a SHA-256 chain (234 ns per hash); the GPU does nothing. Each is calibrated
  to target durations 2 ms, 5 ms, 20 ms, 50 ms, 200 ms, 500 ms, 2 s and 5 s.
  The realised medians were within 6% of target below 1 s. The 2 s and 5 s
  GPU operations ran 5–11% long. Every result below uses realised durations.
- **Mode `sampled`**, the mode `auto` selects on this host (its disturbance
  verdict is `DISTURBED`). `direct` was not used. The sampler read the
  counter on its first and last row only and averaged power on every row,
  at 10 Hz (the default) or 50 Hz.
- **Designs.** *Interleaved*: `gpu`, `cpu`, `gpu`, `cpu` ... back to back,
  ≥ 6 s of each kind per condition (3 pairs for 2 s and 5 s). *Blocked*: all
  `gpu` operations, then all `cpu` operations (order alternating by
  repetition), ≥ 6 s per block. The script read the energy counter
  immediately before and after each block and each interleaved condition.
  That is two reads per ≥ 6 s; Milestone 4 found no detectable effect at
  1 Hz.
- **Order.** 3 repetitions. Within each repetition the four (rate, design)
  sessions were shuffled, and within each session the eight durations were
  shuffled (seed 20261124), with a 3 s rest before each condition.
- **GPU state.** Before the run the GPU was in P8 at 31 W (Windows desktop
  composition keeps it at ~25% utilisation at the lowest clock). 3 s rests
  were not long enough to return to P8 after GPU work: 8 of 12 sessions
  started in P2–P5 at 66–82 W. This matters for the CPU blocks (below). It
  is a property of the device, not of the profiler.

## Results by duration

Separation = estimated GPU power of the `gpu` spans ÷ that of the `cpu`
spans in the same condition. 1.0 means the estimate cannot tell them apart.
Means of 3 repetitions; the per-repetition values were within ±0.02 of the
mean below 2 s and within ±0.05 at 2 s and 5 s. The blocked columns compare
blocks of each kind run separately; their ratio varies with block order
(see [Repeatability](#repeatability)).

| Duration | Power readings inside a span (10 Hz / 50 Hz) | Separation, interleaved (10 / 50 Hz) | Separation, blocked, 10 Hz (estimate / counter) |
|---|---|---|---|
| 2 ms | none in 98% / none in 90% | 0.97 / 0.97 | 6.6 / 8.8 |
| 5 ms | none in 95% / none in 75% | 0.97 / 0.97 | 7.1 / 9.8 |
| 20 ms | none in 80% / median 1 | 0.96 / 0.97 | 6.4 / 9.3 |
| 50 ms | none in 50% / median 2 | 0.96 / 0.97 | 6.4 / 9.3 |
| 200 ms | 2 / 10 | **0.87 / 0.88** | 6.2 / 9.3 |
| 500 ms | 5 / 25 | 1.00 / 1.00 | 6.2 / 9.2 |
| 2 s | 22 / 110 | 1.55 / 1.56 | 6.4 / 9.2 |
| 5 s | 52 / 261 | 3.59 / 3.58 | 9.0 / 10.9 |

### 1–10 ms

- **Time:** reliable. The span adds ~16 µs. Bare vs spanned operations
  differed by 54–74 µs in the median (≤ 2.8% at 2 ms). That is more than
  the empty-span cost; the difference was not investigated further.
- **GPU energy per span:** not measurable here. Most spans contain no power
  reading. The estimate is then the next reading × the duration: a property
  of *when* the span ran. Interleaved GPU and CPU operations got the same
  value.
- **Counter per span (`direct`):** not useful even where allowed. The counter
  updates every ~100 ms, so a 1–10 ms difference is 0 or one whole update
  (`below_resolution`). On this host each read also costs 2–4.5 ms of wall
  time and ~10 ms of counter accumulation (Milestones 4–5).
- **What works:** repeat the operation back to back for ≥ 6 s under one label,
  then read the operation's total or mean. In blocks, 2 ms GPU operations were
  estimated at 0.90–0.92 of the counter. The block's own power, not the
  single operation's, is what is resolved.

### 10–100 ms

As 1–10 ms. At 50 Hz a 20 ms span contains one reading, but the value only
changes every 100 ms, so separation stays at 0.97. Timing overhead is below
0.6% from 20 ms.

### 100 ms–1 s

Several readings fall inside each span, but averaged power trails the load.
Alternating every 200 ms put a GPU operation's energy into the CPU operation
after it: separation 0.87, *below* 1, in all 6 sessions. At 500 ms the two
effects cancelled (1.00). An estimate in this range can rank operations in
the wrong order when they alternate. In isolated blocks it separated them
(6.2 vs the counter's 9.2), i.e. it compressed the difference.

### 1–10 s

Estimates start to follow the operation: separation 1.55 at 2 s and 3.6 at
5 s. Still below the counter's ~9–11, because of the same lag at each
transition. A 15 s GPU block was estimated at 0.95–0.98 of the counter.

## Window totals and counter vs integrated power

| Window | Estimate (or integrated power) ÷ counter |
|---|---|
| Interleaved condition, all spans, 12–30 s | 0.93–1.04 (all durations, both rates) |
| GPU block, 6 s, after rest | 0.90–0.93 |
| GPU block, 15 s | 0.95–0.98 |
| CPU block, 6 s, right after a GPU block | 1.45–1.79 |
| CPU block, 15 s, right after a GPU block | 1.33–1.39 |
| CPU block, first in its pair | 0.99–1.03 |

The CPU-after-GPU row is the lag at its largest. Board power stays high for
seconds after GPU work stops. Averaged power reports that late, and assigns
to the next operation energy that the counter assigns to the previous one.
Which of the two is right is not established: these are ratios between two
readings of the same device, not errors against an independent instrument.

## Repeatability

- Interleaved separation: within ±0.02 across repetitions below 2 s, ±0.05
  at 2 s and 5 s.
- GPU blocks: counter power CV ≤ 1.6%, estimate CV ≤ 1.3% across repetitions.
- CPU blocks: CV 10–29%. This was not random. When a 6 s CPU block followed a
  GPU block the counter showed 53–61 W; when it came first, 32–37 W. **What
  ran before an operation changes its device-level energy.** Repeat runs and
  fixed orders are needed to compare such operations.

## Overhead

| Quantity | Result |
|---|---|
| Empty span, `sampled`, 10 Hz sampler running | 15.7 µs (5 × 20,000 spans; 15.3–16.0) |
| Bare vs spanned operation, median difference | 2 ms: +54–56 µs (≤ 2.8%); 5 ms: +57–74 µs (≤ 1.5%); 20 ms: +113–119 µs (0.6%); 50 ms: +214–831 µs (noise; 0.4–1.7%) |
| Operation duration with no sampler / 10 Hz / 50 Hz (median, 3 reps) | 2 ms CPU 1.95 / 1.93 / 1.94 ms; 2 ms GPU 2.01 / 2.00 / 2.00 ms; 20 ms CPU 19.51 / 19.54 / 19.54 ms; 20 ms GPU 19.96 / 19.97 / 19.98 ms: no effect beyond run-to-run variation |
| p99 of 2 ms GPU operations | 18–20 ms *with or without* a sampler: WSL2/driver scheduling, not the profiler |
| Sampler CPU time | 10 Hz: below the 10 ms resolution of `/proc` over ~6 s (< 0.2% of a core); 50 Hz: ~0.5% |
| Sampler row interval (median, p99) | 10 Hz: 100.0, 101.0 ms; 50 Hz: 20.0, 21.0 ms (rows are stamped to the ms) |
| Averaged power update interval (polled at ~800 Hz) | 100.0 ms, idle and under a 50 ms on/off load |

`direct` mode (not run here) adds 1.9–4.5 ms per span on this host
([MEASUREMENT_MODES.md](MEASUREMENT_MODES.md#measured-effect-of-the-modes-development-host)).

## What to do with short operations

1. **Trust the times.** Span durations and counts are reliable to tens of
   microseconds.
2. **Do not read the GPU estimate of one sub-second span as that span's
   energy.** When short operations of different kinds alternate, their
   estimates mostly reflect duration and the device's recent load. The brief
   report lists them as `limited` and does not rank them.
3. **Group them.** Wrap a batch of short operations in one span. A span long
   enough to contain power updates is ranked. Many short spans under one
   label keep their summed estimate, shown but not ranked.
4. **Compare totals, not splits.** Whole-run and window totals agree with the
   counter within a few percent (agreement between two readings of the same
   device, not accuracy).
5. **Do not raise the sampler rate for this.** At least on this GPU, averaged
   power does not change faster than every 100 ms.
6. **Validate your own GPU.** `agent-energy-profiler validate` reports the
   counter's update interval, and `validate --counter-disturbance` whether
   per-span counter reads are safe. Both differ between devices and drivers.

## How the brief report ranks estimates

This applies when estimated GPU energy is the basis: the `sampled` mode,
which `auto` selects unless a hardware report says per-span counter reads are
safe. The HTML report applies the same rule, to operations and to hierarchy
paths.

**What the rule is, and is not.** It decides *ranking eligibility* from
temporal information: does the timeline contain a power value reported
while each span ran? It is a heuristic, not an accuracy test, and it can be
wrong in both directions:

- A `limited` estimate can still be useful. A steady load reported as the
  same value, or many back-to-back runs of one operation, can give a sum
  close to what a reference would show. The rule cannot recognise that, so
  it does not rank it.
- An eligible (ranked) estimate can still mislead. Averaged power lags the
  load, so a span can contain new values that mostly describe the work
  before it. In this experiment that inverted the order of 200 ms
  operations, and those passed the rule.

Neither `limited` nor a rank says anything about how close an estimate is
to the energy actually used. Only a reference over the same windows could
say that ([Counter agreement is not accuracy](#counter-agreement-is-not-accuracy)).

**Rule.** An operation is ranked by estimate only when, inside every one of
its spans, the GPU's reported power changed at least once. A change is a
reading in the sampler's timeline that differs from the reading before it.
With several GPUs, every GPU must show one. An operation that fails the check
is listed after the ranked ones. Its summed estimate is shown with `~`, its
note is `limited` (or `limited k/n` when k of its n spans lack a change), and
it gets no share. When no operation passes, the brief says why for each one,
as for the other unranked notes.

**Why changes and not the sampler interval.** The sampler can read faster
than the hardware updates. A reading that repeats the previous value is not
new evidence. In this experiment, the 50 Hz sessions took ~6,900 readings
each, but only ~1,400 (20%) were new values, as many as at 10 Hz. Counting
readings inside a span would have judged a 20 ms span at 50 Hz as covered.
Counting changes finds that 80% of 20 ms spans had none at either rate. The
check uses only the run's own timeline. It assumes no update interval for any
device.

**Why no duration or accuracy threshold.** The duration at which estimates
start to follow the operation depends on the device's update interval and on
how long its averaging lags. Both were measured on one GPU and driver only.
A rule such as "rank only spans over 2 s" would encode this host. The check
above asks only for the minimum temporal information: a power value that
was reported while the span ran.

**Insufficient evidence is not a confirmed error.** `limited` means the
timeline has no reading of the span's own power. It does not mean the
estimate is wrong. It may be close, for example for an operation repeated
back to back for seconds. The profiler cannot confirm an estimation error
for a span. In `sampled` mode no per-span reference exists. Its window-level
comparisons (the run counter, `counter_intervals` in the session summary)
show agreement between two readings of the same device, not accuracy (see
[Counter agreement is not accuracy](#counter-agreement-is-not-accuracy)).
A confirmed error needs an independent reference over the same window.

**Aggregates are kept, not promoted.** The summed estimate of a `limited`
operation is shown, and the whole-run and window totals are unchanged.
Repeated back-to-back runs can make the sum informative: blocks of 2 ms
operations agreed with the counter within 10% here. The profiler cannot tell
such a block from short operations interleaved with other work. Timing alone
does not show whose load a reading reflects, and the interleaved sums here
were indistinguishable (separation 0.97). So a sum is never ranked because
it is large or has many spans. To rank a group, wrap it in one span.

**A ranked estimate is still an unvalidated estimate.** Eligibility is not
accuracy. Averaged power lags the load, and the check cannot see that.
Applied to this experiment's recorded timelines, the rule gives:

| Operation duration | Spans with a power change inside (10 Hz and 50 Hz, both designs) | Ranked by the brief |
|---|---|---|
| 2 ms | 2% | no, in every session |
| 5 ms | 5% | no, in every session |
| 20 ms | 19–21% | no, in every session |
| 50 ms | 42–56% | no, in every session |
| 200 ms, 500 ms, 2 s, 5 s | 100% | yes, in every session |

The rule removes every ranking that rested on no evidence (≤ 50 ms). It
keeps the 200 ms rankings, where interleaved operations were ranked in the
wrong order (separation 0.87), and the 500 ms ones, where they could not be
told apart (1.00). Those are lag, not missing samples. The `~`, the
`ESTIMATED` basis line and this document are the only warning there.

**Limits of the check.**

- It needs the power timeline the estimates came from. The brief looks for
  the file the attribution recorded. For a moved run directory, it then looks
  for a file of the same name beside the attributed spans, but only when the
  recorded sample count can confirm it is the same file. Its row count must
  match. When the timeline is missing, unreadable, has no GPU power column or
  does not match, eligibility is **unverified**. The estimates are still
  shown (`~`), but no operation is ranked by estimate, and each row's note
  gives the reason, e.g. `unverified (timeline not found)`. Missing evidence
  never falls back to ranking everything.
- The check uses the clock attribution aligned the run on. Recordings that
  declare a shared monotonic clock domain are checked on the monotonic
  clock, which a wall-clock step does not move (SCHEMA_V2.md section 8).
  Recordings matched by wall-clock time (made before that, as this
  experiment's were) cannot be checked across a step: when the timeline's
  wall clock stepped backwards (attribution records `backward_steps`),
  which readings fell inside a span is not known, so every estimate is
  `unverified (timeline clock stepped backwards)` and the reports warn
  `TIMELINE_CLOCK_STEP`.
- Hardware that reports power in coarse steps can repeat a value while the
  real power changes. Repeats are not counted as changes, so the check then
  errs toward not ranking. A constant synthetic timeline (as in the test
  suite's fake GPU) leaves every estimate unranked.
- It changes no value. Estimates, measured values, stored files and the
  full report are the same as before. Only the brief's and the HTML view's
  `ranked`, `share` and `notes` change.

## Not established

- Accuracy against an external meter (no meter was used).
- Any other GPU, driver or bare-metal Linux. The 100 ms update interval and
  the lag are properties of this device and driver.
- CPU package and DRAM (RAPL): not available on WSL2, and never measured on
  real hardware in this project. RAPL counters are commonly described as
  updating about every millisecond, which would resolve far shorter spans
  than the GPU counter, but that is unverified here.
- The host clock's rate. Durations come from the OS monotonic clock, and
  "reliable" above means repeatable, not checked against a reference
  clock. On a later boot of the same machine (2026-11-27), WSL2's
  `CLOCK_MONOTONIC` ran 2.2–3.4% fast against the Windows clock (the
  kernel tick was set to 10337 µs instead of 10000 µs; `CLOCK_MONOTONIC_RAW`
  agreed with Windows to 0.003%), and systemd-timesyncd stepped the wall
  clock back by ~0.7–1.1 s at each 32 s poll. This experiment's 12 timelines
  (140 s each) contain no backward step, which is consistent with an
  accurate clock but does not prove it: the clock rate during the
  experiment was not measured. A rate error of that size would scale every
  duration and every power-integration estimate by the same factor; the
  counter (in mJ) would not change. Sessions recorded after clock-rate
  detection compare `CLOCK_MONOTONIC` with `CLOCK_MONOTONIC_RAW` and the
  report warns `CLOCK_RATE` above 0.1% over 10 s or more
  ([SCHEMA_V2.md](SCHEMA_V2.md), section 8.1). That detects the problem; it
  does not correct any estimate, and this experiment's recordings predate it,
  so its figures remain uncorrected and unchecked for rate.
- Concurrent operations: overlapping spans are `shared` and never split
  (tested in `tests/test_brief.py` and `tests/test_accounting.py`). This
  experiment ran one operation at a time.

## Reproduce

```bash
# an interpreter with torch + CUDA + nvidia-ml-py; ~40 minutes, needs an idle GPU
python tools/short_span/experiment.py --out build/short_span/raw
python tools/short_span/analyze.py build/short_span/raw --out results/x --pack results/x/raw
# the published summary, from the packed data
python tools/short_span/analyze.py results/short_span/raw --out /tmp/check
cmp /tmp/check/summary.md results/short_span/summary.md
```

The experiment refuses to start when median board power is above
`--idle-max-w` (default 40 W) and stops at `--max-temp-c` (83 °C). Results
from another machine are new data, not a reproduction of these.
