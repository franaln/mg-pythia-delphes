# How a MadGraph run works inside mgpd

Background notes on what MadGraph 5 (LO `madevent`) does at each stage, how the
survey iterates, how gridpacks fit in and where the cores go. They explain the
behaviour mgpd builds on; they are not a specification of mgpd itself. Code
references are to MG5_aMC 3.5.6 as shipped in `mg-pythia-delphes-3.5.6-r2.sif`
(`/mg_pythia_delphes/MG5_aMC`); 3.3.2 behaves the same in the parts checked.

## Stages

Names in brackets are the stages reported by `mgpd status --stages`.

1. **Process generation** [`madgraph_setup`]. `import model`, `generate`,
   `add process`, `output RUN`: Feynman diagrams and Fortran matrix-element code,
   one `SubProcesses/P*` directory per subprocess (`PV*` holds the MadLoop part
   of loop-induced processes). `launch RUN` reads the cards and compiles.
   Loop-induced (`[noborn=QCD]`) generation and compilation are much heavier.
2. **Survey** [`survey`]. First Monte Carlo integration of every integration
   channel (`G1`, `G2`, … inside each `P*`, roughly one per dominant diagram).
   VEGAS adapts the sampling grid over several iterations. Result: approximate
   total cross section, each channel's share, optimised grids. Channels are
   independent jobs, so `nb_core` is used. Details below.
3. **Refine** [`event_generation`]. Decides how many points each channel needs
   from its weight and unweighting efficiency, runs the `ajob`s that produce
   weighted events, and a second pass for channels that fell short. Often the
   longest stage for expensive matrix elements.
4. **Combine and unweight** (end of [`event_generation`]). `combine_events`
   joins the channels and unweights (keeps events with probability proportional
   to their weight): `Events/run_01/unweighted_events.lhe.gz`. With
   `event_norm = average` every event carries weight σ. `store_events` closes
   with "End Parton".
5. **MadSpin** [`madspin`], optional. Decays resonances keeping spin
   correlations (unless `spinmode none`): estimates the maximum weight with
   trial points, then accept/reject per event. Output `run_01_decayed_1/`, with
   σ × BR in `<init>`. Practically single core.
6. **Pythia8** [`pythia8`]. Shower, hadronisation, underlying event; with MLM
   (`ickkw = 1`) also the matching that rejects events by `xqcut`/`qCut`.
   MadGraph splits the LHE file and showers the parts in parallel. Output HepMC
   (large).
7. **Delphes** [`delphes`]. Fast detector simulation from the Pythia8 output
   with the Delphes card: `*_delphes_events.root`; mgpd converts to LHCO when
   requested. Single core.

## Survey iterations

Iteration control is in `madgraph/madevent/gen_ximprove.py`
(`gensym.combine_iteration`, `resubmit_survey`).

Options: a normal run uses `points 1000`, `iterations 5`, `accuracy 0.1`
(loop-induced raises accuracy to 0.02); gridpack creation uses the fixed values
`accuracy 0.01`, `points 2000`, `iterations 8` (`madevent_interface.py`).

For each channel:

- At least **3 iterations** (`min_iterations = 3`), unless the channel error is
  already below accuracy/100 or the channel is below 10⁻⁶ of σ.
- From then on it continues **while the channel's relative error exceeds
  `accuracy`** (1 % for gridpacks), unless it is below 10⁻⁵ of σ.
- At most **`iterations`** (8 for gridpacks).
- **Every iteration doubles the points**: iteration *n* uses
  `2ⁿ⁻¹ × points`, divided among the split jobs; with `nhel = 1` (helicity
  sampling) it is further multiplied by `2^(nexternal//3)`. Run time doubles too:
  the 8th iteration alone costs as much as the first seven together, so one hard
  channel reaching 8 iterations dominates the survey.

The number of iterations therefore cannot be known in advance. It can be
estimated once the survey runs: a large fluctuation in the first iterations
(the log shows e.g. `Fluctuation … 81.4%`) marks a hard channel, and the error
after *k* iterations extrapolates to how many more doublings reach 1 %.

The error of a single iteration need not decrease although its points double.
When the integrand has rare regions of large weight, small samples miss them:
both the mean and its error come out too low. Larger samples hit them, the mean
jumps and the error grows. Per-iteration means that are mutually inconsistent
(large χ²/dof) signal that the early errors were underestimated, and such a
channel keeps iterating. Per iteration, read the
split-job lines `Iteration 1 Mean: … Fluctuation: <error> …` in
`G<n>_<i>/log.txt`; the third `Accuracy:` value is that job's relative error.

### `ERROR in OneLOop dilog2_r: r1,r2 = …, returning 0`

Loop-induced survey logs can fill with millions of these lines (gigabytes per
split job). OneLOop (the scalar-integral
library used by MadLoop, `HEPTools/oneloop/OneLOop-3.6/src/avh_olo_dilog.f90`)
computes `dilog2(x1,x2) = (Li2(1-x1) - Li2(1-x2))/(x1 - x2)`; when both
arguments are below `10*EPSN` (≈ 2 × 10⁻¹⁵ in double precision) it prints
this message and returns 0 instead of the limit (≈ log x, about −45 for
10⁻²⁰). Arguments of 10⁻²⁰–10⁻²² match (m_q²/s)² for loops of the very light
massive quarks. They appear when the param card gives the light quarks both
masses and Yukawas (`ymup`, `ymdo`, …), so MadLoop evaluates quark loops of
every flavour (each `MDL_MU` … `MDL_MT` appears in the loop code). Those
light-quark contributions are tiny, so the returned 0 is numerically
irrelevant; the extra flavours do cost CPU on every phase-space point. Zero light-quark Yukawas in a model restriction card
remove such diagrams at generation, but that is a physics/model choice to make
explicitly, not an infrastructure fix.

### Following a running survey

In `RUN/SubProcesses/P*/`:

| File | Meaning |
| --- | --- |
| `G<n>_<i>/input_app.txt` | First number: points per split job of the iteration in progress (gives *n* via the doubling rule) |
| `G<n>_<i>/log.txt` | Per-iteration mean, fluctuation and accuracy |
| `G<n>/results.dat` | Written when the channel is finished: σ, absolute error (twice), events, …, 6th field = number of iterations done |

Since each iteration doubles the points, the next iteration of a channel takes
about twice as long as the last one.

### Split survey for loop-induced processes

For loop-induced processes each channel iteration is split into
`splitted_grid` jobs whose grids are combined before the next iteration
(`G1_1`, `G1_2`, … next to `G1`):

```python
if loop_induced: splitted_grid = max(2, (nexternal - 2)**2)   # cluster mode
if MultiCore:    splitted_grid = int(nb_core**0.5)             # 4 or 8 cores → 2, 12 → 3
if run_card['survey_splitting'] != -1: splitted_grid = run_card['survey_splitting']
```

`survey_splitting` is a hidden run-card parameter (add the line
`  12 = survey_splitting` to `run_card.dat`); it is honoured during gridpack
creation and copied into the gridpack's run card. Total points per iteration are
unchanged, only divided further. Without `survey_splitting`, non-loop-induced
processes run one job per channel (grouped by `survey_nchannel_per_job`,
default 2) with the iterations inside the Fortran integrator.

The last line above applies to every process, not only loop-induced ones: when
`survey_splitting` is set and more than one core is used, `submit_to_cluster`
calls `submit_to_cluster_splitted` for any process.

### Partial jobs and t-channel propagators

Partial jobs run grid mode -2 with one iteration each. `madevent_driver.f` adds
two iterations to channels with more than one t-channel propagator, also in
these jobs, and `dsample.f` then weights the points for three iterations. The
job still stops after the first one and writes the unscaled sum to
`grid_information`, from which `combine_grid.py` computes the cross section
assuming one iteration, so those channels come out 3 times too low. In
`run1_app.log` it is seen as `Number of events and iterations 333 1 1`,
`T-channel found: 2`, then `about to integrate 10 333 3 1 10 1`; the cross
section printed in the partial logs is rescaled and looks right.

Three cases use partial jobs:

- the survey of loop-induced processes on more than one core;
- the refine of loop-induced processes, on any number of cores, so a correct
  one-core survey is not enough;
- the survey of any process with `survey_splitting` on more than one core.

Refine does not redo channels that already have enough events, so a wrong
survey reaches the events, and gridpacks store it. Channels with 0 or 1
t-channel propagators (for example all of gg > hh and gg > hhj) are not affected.

mgpd corrects `driver.f` before `launch` (`FIX_SPLIT_TCHANNEL` in
`preparation.py`): the two iterations are not added when the grid mode
(`use_cut`) is -2. Integrations that are not split do not change. MadGraph
3.5.18 includes the same change (issue 513), and mgpd leaves it untouched.

Splitting further trades some extra total CPU for shorter wall time. It helps
when the active channels are fewer than the cores, typically the tail of the
survey, where a single hard channel (even a tiny fraction of σ) can set the
survey time. mgpd therefore sets `survey_splitting` to the job's core count for
loop-induced processes (a `generate`/`add process` line with `[noborn=...]`)
whenever more than one core is used, unless the run card or `options.extra`
sets it. For loop-induced processes MadGraph splits the survey in multicore
mode anyway (`int(sqrt(nb_core))`, at least 2), so mgpd only changes how many
partial jobs there are. mgpd 0.7.0-0.7.4 set it for every process.

Gridpacks keep each channel's survey log twice (`G<n>/default_log.txt` and
`run_01_log.txt`). With the OneLOop messages above these can reach gigabytes,
and every event job transfers and unpacks them. The hidden run-card parameter
`keep_log` (`none`, `minimal`, `normal` default, `debug`) controls this: with `none` MadGraph deletes the
logs when storing the run, so none reach the gridpack (they are still written
while the survey runs). mgpd adds `set keep_log none` to gridpack creations
unless the run card or `options.extra` sets `keep_log`.

## Event weights since MadGraph 3.8.1

Unweighting picks a maximum weight that a few events exceed. Up to 3.8.0 those
events were written with the common weight, which slightly depletes the regions
they come from. 3.8.1 writes them with their larger weight and rescales the
sample so that the average is still the cross section (`event_norm = average`).
For example, 15 of 2000 `u d > u d g` events had weights up to 2.2 times the
common one. "Unweighted" files from 3.8.1 therefore need their weights:

- `mgpd analyze`: use `input.weights.mode: nominal`, not `unit`;
- LHCO files store no weights, so they cannot recover them: use LHE or ROOT;
- merging: the `merge.pl` of older versions gives every event the same weight.
  Merging a production uses its own image; for loose archives pass the 3.8.1
  image with `--image`, because the default is 3.5.18. Parallel gridruns use the
  `merge.pl` in the gridpack.

## Where the time goes: CPU, not disk

Survey jobs evaluate the matrix element at millions of phase-space points and
read/write only small files (grids, `results.dat`, logs); system CPU time is a
small fraction of a percent of user time. A faster disk (NVMe) does not shorten the
survey. Disk speed matters somewhat for compilation, gridpack tarring and the
HepMC file between Pythia8 and Delphes, and much more if the run directory is
on network storage. What shortens the survey is more busy cores, which the tail
limits.

## Gridpacks

- **Creation** (`run.gridpack: create`): process generation and the survey with
  the fixed gridpack options above, then packing the compiled code and grids
  into `<sample>_gridpack.tar.gz`. There is **no refine**, so `nevents` does not
  matter here. Runs in Condor (slots of 2–4 CPUs on Jupiter) or locally
  (`local-apptainer`/`local-docker`, any `run.cores`).
- **Event generation** (`run.gridpack: FILE`, Condor): each job runs
  `gridrun N seed granularity`, which restores the grids and runs a special
  refine without re-adapting them, then combine, MadSpin, Pythia8, Delphes.
  That refine is **single core**: `GridPackCmd` forces `run_mode 0`,
  `refine4grid` sets `cluster_mode 0` and `gen_ximprove_gridpack` uses
  `onecore.launch_and_wait`.
- **`run.gridruns: N`** works around it: N `gridrun`s with consecutive seeds on
  copies of the gridpack, merged by MadGraph's `merge.pl` (event-weighted σ
  average, combined errors, unit weights rewritten; refuses estimates differing
  by more than 5 %; requires `event_norm average`). Each gridrun reports its own
  σ from its own events, not the survey value.
- Advantage: the survey is done once rather than in every job, and is not
  repeated when a job is evicted.

## Cores per stage

| Stage | Parallelism |
| --- | --- |
| Survey | multicore (channels, and split jobs for loop-induced) |
| Refine (normal run) | multicore |
| Refine in a gridpack `gridrun` | one core; `run.gridruns` runs several |
| MadSpin | practically one core |
| Pythia8 | parallel over parts of the LHE file |
| Delphes | one core |

## MadGraph cluster mode (not supported by mgpd)

With `run_mode 1` and `cluster_type condor`, a master `mg5_aMC` submits every
survey/refine job with `condor_submit` and polls `condor_q` (`CondorCluster`
in `madgraph/various/cluster.py`; `submit` assumes a shared disk, `submit2`
transfers files). This would let one survey use the whole pool instead of one
machine or one slot, but on Jupiter:

- the image has no `condor_submit`: Condor binaries and configuration would have
  to be bound into the container, or bridged;
- `madevent` is compiled in the image (Ubuntu 20.04, gfortran 9) and the hosts
  are RHEL 9, so every job must run under `apptainer exec` — a MadGraph cluster
  plugin subclassing `CondorCluster` would have to wrap it;
- the run directory must be visible from the nodes (`/mnt/R5` is NFS), where
  many small-file jobs make storage matter;
- the master must live for the whole survey, normally on the login node (single
  schedd), and mgpd would have to track and cancel the jobs it submits.

`survey_splitting` addresses the tail on one machine without any of this; try
it first.
