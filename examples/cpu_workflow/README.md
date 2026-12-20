# Example 1: CPU-only workflow (and a RAPL test for your own Linux machine)

Four stages of ordinary CPU and memory work, each a span, each followed by a
check of its result, all inside one `pipeline:run` span:

| Span | Work | Checked by |
|---|---|---|
| `data:generate` | 1,000,000 seeded random floats | (input of the next stages) |
| `compute:sort` | sort them | `verify:sort`: same length, min first, max last, non-decreasing |
| `compute:primes` | sieve of Eratosthenes up to 4,000,000 | `verify:primes`: trial division on every integer up to 20,000, a spread sample of the primes found, and every integer after the last one |
| `io:serialize` | JSON-encode and zlib-compress the results | `verify:roundtrip`: decompress and compare |

It uses only the standard library and the core package. It needs no GPU,
model, network or account, and it stops with a non-zero exit status if any
check fails, so a run that printed energy also did correct work.

**This is a way to test your machine, not a result.** What was observed on one
Intel machine is in [docs/RAPL_VALIDATION.md](../../docs/RAPL_VALIDATION.md).
Running this example shows whether the profiler can read your counters and
what it reports from them. It says nothing about whether those counters are
accurate: no external meter is involved.

## Test RAPL on your Linux machine

1. **Install.** The example script is in the repository, so clone it (the
   package has no dependencies):

   ```bash
   git clone https://github.com/VeiledTee/agent-energy-profiler
   cd agent-energy-profiler
   python3 -m venv .venv
   .venv/bin/pip install .
   ```

   To install only the package, `pip install "agent-energy-profiler @
   git+https://github.com/VeiledTee/agent-energy-profiler"` works too; then
   save `examples/cpu_workflow/workflow.py` from the repository.

2. **Check your counters** (reads each zone twice, 0.2 s apart; changes
   nothing):

   ```bash
   .venv/bin/python examples/cpu_workflow/workflow.py --check-rapl
   ```

   It prints, for CPU package and DRAM, which counter is readable and which
   duplicate it ignored (`intel-rapl-mmio` beside `intel-rapl`), or why
   neither is readable. Exit status 0 means both can be measured. For
   everything the host offers, including the GPU:
   `.venv/bin/agent-energy-profiler validate`.

3. **If it says NOT READABLE**, the kernel is probably restricting
   `/sys/class/powercap/*/energy_uj` to root, which is the default on current
   kernels. Nothing in this project changes permissions for you, and you do
   not need to run the profiler as root. Pick one:

   - *Make the files readable until the next reboot* (any local user can then
     read the machine's energy counters, which is why the default is
     restrictive; undo it when you are done, and do not leave it on a shared
     machine):

     ```bash
     sudo find /sys/class/powercap -name energy_uj -exec chmod a+r {} +
     # undo
     sudo find /sys/class/powercap -name energy_uj -exec chmod go-r {} +
     ```

   - *Run only this command as root*, leaving everything else as it is:
     `sudo .venv/bin/python examples/cpu_workflow/workflow.py --rounds 10`
     (the run directory it creates is then owned by root).

   Then repeat step 2. Counters in a virtual machine, a container or WSL2 are
   usually absent altogether; the example still runs and reports CPU package
   and DRAM as `n/a`, never as 0.

4. **Run it.** One round takes well under a second on a current desktop, which
   is shorter than a few sampler intervals, so repeat it. `--rounds` lengthens
   the run without growing memory (`--scale` grows both):

   ```bash
   .venv/bin/python examples/cpu_workflow/workflow.py --rounds 10 --out-dir runs/cpu
   ```

   `--out-dir` is where the run is written (it is created, and an existing
   directory is refused, never overwritten). Without it, a new
   `agent-energy-profiler-runs/cpu_workflow-<timestamp>/` is made in the
   current directory. The brief summary is printed to stderr when the run ends.

5. **View it.**

   ```bash
   .venv/bin/agent-energy-profiler report runs/cpu --brief              # the summary again
   .venv/bin/agent-energy-profiler report runs/cpu                      # the full report
   .venv/bin/agent-energy-profiler report runs/cpu --html cpu.html     # one offline file
   ```

   The HTML file is self-contained (no network, no external scripts): open it
   in a browser, or copy it off the machine.

To also record whole-program energy (interpreter start-up included), run it
under the profiler instead; `run` starts the sampler and prints the full
report:

```bash
.venv/bin/agent-energy-profiler run --out-dir runs/cpu -- \
    .venv/bin/python examples/cpu_workflow/workflow.py --rounds 10
```

## What you should see, and what to be careful of

On a machine with readable counters and no NVIDIA GPU, the summary shows CPU
package and DRAM as `measured` and GPU as `n/a`. Operations are ranked by
measured CPU package energy, exclusive: a parent keeps only what its children
do not cover, so nothing is counted twice, and the exclusive values add up to
the root span's energy. No particular number of joules is expected: it depends
on the CPU, its frequency policy, what else is running and the Python build.

- **`n/a` is missing data, never zero.** The coverage lines say how many spans
  lacked a value and the reason code: `no_counter` (no such column in the
  timeline), `insufficient_samples` (a column exists but never held a value,
  which is what an unreadable counter looks like), `counter_discontinuity`
  (the counter went backwards in a way a wraparound cannot explain).
- **RAPL measures hardware, not your process.** CPU package and DRAM energy
  include the whole socket: other processes, the kernel and idle draw. Close
  other work first, and compare runs rather than reading one number as the
  cost of the code.
- **Short spans are marked, not made precise.** The counters are read at the
  sampler's rate (10 Hz by default), so time is resolved only to that
  interval, and a span's value is interpolated between readings. A span
  shorter than that interval (`io:serialize` and the `verify:` spans are often
  milliseconds) shows the `interpolated` note: its value reflects when and how
  long it ran more than what it did. The note is a statement about temporal
  resolution only. Its absence does not mean a longer span's value is
  accurate: per-span accuracy has not been validated against anything
  independent. Judge operations by the repeated, longer ones (`compute:sort`,
  `compute:primes`), and read all of them as device-wide readings.
- **Where both interfaces exist**, `intel-rapl` and `intel-rapl-mmio` are the
  same physical counter, and only one is used
  ([docs/RAPL_VALIDATION.md](../../docs/RAPL_VALIDATION.md#3-the-intel-rapl-and-intel-rapl-mmio-alias-bug)).
- **Accuracy is not established.** Comparing with a wall or rail meter is what
  would do that ([docs/HARDWARE_VALIDATION_PROTOCOL.md](../../docs/HARDWARE_VALIDATION_PROTOCOL.md)).

## Output

The run directory contains:

| File | What |
|---|---|
| `spans.jsonl` | the raw schema-v2 spans written by the program |
| `power.csv`, `power.csv.meta.json` | the sampler's hardware timeline |
| `spans_attributed.jsonl` | spans with CPU/DRAM energy, estimates, totals and accounting |
| `session_summary.json` | totals, window measurement, per-label rollups |
| `report.txt`, `report.json` | the full report |
| `run.json` | the command, exit code and whole-program energy (only under `run`) |

## A GPU host's report (earlier version of this example)

This report is from an RTX 4090 under WSL2, which has no RAPL, recorded by an
early version of this example (four stages, no `verify:` spans) that read the
GPU counter at every span boundary (what `--mode direct` does now), so its
per-span GPU values are measured. With the default mode and no hardware report
saying those reads are harmless, a current run is `sampled`: per-span GPU
values are estimates (`~`, in an `est. gpu J` column), and spans as short as
these are `limited` in the brief summary. On this host frequent counter reads
lower the counter (docs/NVML_COUNTER_VALIDATION.md), so read the GPU values
below as an illustration of the report, not as reference values:

```
MEASURED ENERGY (hardware counters; basis: root spans)
  gpu                          6.609 J
  cpu_package                    n/a    1 of 1 top-level spans lack a measured value
  dram                           n/a    1 of 1 top-level spans lack a measured value
INDEPENDENT WINDOW MEASUREMENT
  sampler timeline over the session window: gpu 7.374 J, cpu_package n/a J, dram n/a J

BY OPERATION (energy: exclusive; top 5 by total time)
  operation                       n     total ...       gpu J   cpu_pkg J
  pipeline:run                    1  351.0 ms ...       0.000         n/a
  compute:sort                    1  134.5 ms ...       2.224         n/a
  compute:primes                  1  125.4 ms ...       2.291         n/a
  data:generate                   1   65.8 ms ...       2.094         n/a
  io:serialize                    1    3.4 ms ...       0.000         n/a
WARNINGS
  [BELOW_RESOLUTION] 2 of 5 measured GPU values (40.0%) come from spans shorter than the counter's update interval (~102.4 ms) ...
  [ZERO_READINGS] 1 spans read exactly 0 J of GPU energy ...
  [DOMAIN_UNAVAILABLE] cpu_package was not measured for any span ...
```

- **Why is there GPU energy for CPU work?** The GPU counter measures the whole
  device, which draws power (here ~19 W) while idle. That energy is real and
  is attributed to whatever span is open. It is not the cost of the CPU work.
- **`cpu_package` is n/a** on WSL2, VMs and most containers: there is no RAPL
  interface.
- **`io:serialize` reads 0 J** because it lasted 3.4 ms and the GPU counter
  updates every ~102 ms. That zero is quantisation, flagged below resolution,
  not "no energy".
- **`pipeline:run` exclusive 0.000 J**: its children ran back to back and
  cover almost all of its time, so its own share is what the counter saw
  outside them.
- The whole-program figure in `run.json` is larger than the spans' total: it
  also covers interpreter start-up and imports.
