# mg-pythia-delphes

Run MadGraph, optionally MadSpin, Pythia8 and Delphes from a YAML configuration,
locally with Docker/Apptainer or through HTCondor.


## Local Installation

Requires Linux/macOS and Python 3.9+. Install from the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install '.[validation]'
```

The `validation` extra enables Delphes ROOT checks. You also need Docker or
Apptainer and a [workflow container image](https://hub.docker.com/r/franaln/mg-pythia-delphes).
Condor execution requires access to an HTCondor scheduler.

## JUPITER

The package is already installed and you can directly use the `mgpd` command in either local or condor run scmode.


## Quick start

From the repository root, prepare the small parton-level example:

```bash
cd examples/example7_parton_only
mgpd prepare config.yml -o production --mode condor
```

Review the generated inputs in `production/`, then submit from your Condor
submission host:

```bash
mgpd execute production
mgpd status production
```

After the jobs finish, validate and merge their outputs:

```bash
mgpd validate-results production
mgpd merge production
```

Merged files and `merge-report.json` are written to `production/merged/`.
Use a new output directory for each production. To prepare and execute in one
step, use `mgpd run config.yml -o production-new --mode condor`.

See the [example catalog](examples/README.md) for Pythia, Delphes, MadSpin,
parameter scans and complete input directories.

## Configuration

Create a configuration directory with editable cards from a template:

```bash
mgpd create --list-templates
mgpd create my-config --template proc --level detector --mode condor
```

Choose `--level parton`, `particle`, or `detector` (default: `parton`).
The `proc` template contains an inline Standard Model process. Edit `my-config/config.yml` and the
files in `my-config/cards/` before preparing. These are Standard Model starter
configurations; adapt the process and cards for your analysis.
`mgpd prepare my-config` writes to `my-config/production/` by default.

Specify a process directly with `--process`, using either one command or a full
MadGraph block (Bash example):

```bash
mgpd create tau-pair --process "generate p p > ta+ ta-" --level detector --mode condor
mgpd create dileptons --process $'import model sm\ngenerate p p > e+ e-\nadd process p p > mu+ mu-'
```

The block is saved unchanged in `config.yml`. The bundled param card is
MadGraph's `sm` card. If the block imports any other model (including `sm`
restrictions such as `sm-full` or `sm-no_b_mass`), `mgpd create` leaves out
`cards.param` and prints a note: MadGraph then uses that model's default param
card. To change parameters, run once, copy `RUN/Cards/param_card.dat` from the
production into `cards/` and set `cards.param`. Other cards are not adapted to
the model, and creation does not check MadGraph syntax or that the model is
installed in the image.

`mgpd validate-config`, `prepare` and `run` warn (without failing) when the
process imports another model but `cards.param` is still the bundled `sm` card;
MadGraph would reject it or fill missing parameters with model defaults. Only
`import model` commands are inspected.

Do not put `output` or `launch` in the process block or in `cards.proc`. mgpd
adds `output RUN` and `launch RUN` itself, and another `output` would write a
second process directory, which is slow for loop-induced processes. A
`proc_card_mg5.dat` copied from MadGraph usually ends with `output ...`; remove
that line. Validation and preparation report the offending lines. A complete
`run.mg5` (`input_dir`, `input_dirs`, `input_files`) must contain exactly one
`output RUN`, because the workers read results from `RUN`.

To copy an existing configuration directory and optionally change its settings:

```bash
mgpd create another-config --copy my-config
mgpd create scan-point --copy my-config --name point-02 --njobs 10 --nevents 1000
mgpd create tau-copy --copy my-config --process "generate p p > ta+ ta-"
```

Only supplied options override the copied configuration. Omitted options preserve
its name, mode, image, event/job counts and seed. You can also override `--level`;
this adjusts shower/detector cards and outputs. Copies include editable files and
referenced inputs; prepared productions, Git metadata and virtual environments
are omitted. Symlinks are rejected. The source is unchanged and the destination
must not exist. Use either `--copy` or `--template`. An explicit `--process`
replaces the inline process and any `cards.proc` entry; omitting it preserves the
source process. Process overrides are unavailable for complete input-directory
or input-file configurations, whose process is already in `run.mg5`.

A minimal configuration uses an existing run card:

```yaml
run:
  name: dielectron
  mode: condor
  image: mg-pythia-delphes-3.5.6
  nevents: 100
  njobs: 2
  outputs: [lhe, log]

process: |
  import model sm
  generate p p > e+ e-

cards:
  run: run_card.dat

options:
  seed: 1001
  use_syst: false
```

Input paths are relative to the **directory containing the YAML file**. Use
`--base-directory` with `prepare`, `run`, or `validate-config` to choose another
input base. Explicit `-o` paths are relative to your current working directory.
`nevents` is per job; `njobs` is per sample. A positive `seed` gives a
repeatable sequence; omit it or use `RANDOM` for a random starting point.

| Setting | Usage |
| --- | --- |
| `run.mode` / `--mode` | `local`, `local-docker`, `local-apptainer`, or `condor` |
| `run.image` | Docker image reference, Apptainer `.sif` path, or supported Condor image name |
| `run.outputs` | Select `lhe`, `hepmc`, `hepmc0`, `root`, `lhco`, or `log` |
| `cards.pythia`, `cards.delphes` | Enable showering and detector simulation |
| `cards.madspin` | Enable MadSpin decays |
| `cards.param` | Parameter card, or a mapping of names to cards for a scan |
| `run.email`, `run.requirements` | Condor notification address and requirements expression |
| `options.ecm`, `options.extra` | Centre-of-mass energy in GeV and additional MadGraph commands |
| `run.cores` | Cores per job: `slot` (Condor default) or an integer; see [Multicore jobs](#multicore-jobs) |
| `run.memory` | Condor only: memory requested per job, as an integer number of MB (default 2048) |
| `run.disk` | Condor only: scratch disk requested per job, as an integer number of MB (default estimated from `run.nevents`) |
| `run.gridpack` | `create`, or a gridpack file to produce events from; see [Gridpacks](#gridpacks) |
| `run.gridruns` | Parallel `gridrun` processes per gridpack event job (default 1); see [Gridpacks](#gridpacks) |

The container image is not sent with each Condor job: the `.sif` file pinned at
preparation (for example `/opt/images/mg-pythia-delphes-3.3.2-r2.sif`) must
exist at the same path, with the same contents, on every worker. Jobs run in
the worker's local scratch directory. Where their `output_*.tar.gz` goes back
depends on the production directory:

- Under `/mnt/R5` (shared with the workers on JUPITER), each job copies its
  archive directly into the production directory when it finishes; the job
  fails if that copy fails.
- Anywhere else, such as `/home`, Condor returns the archive to the production
  directory, as it does for the `.out`, `.err` and `.log` files.

A recovery decides this again from its own directory.

`local` is the default: it selects Apptainer on hostname `jupiter`, Docker
elsewhere. Choose an image appropriate for that backend; local jobs run
sequentially. For example:

```bash
mgpd prepare config.yml -o production-local --mode local-apptainer
```

ROOT/LHCO output requires a Delphes card. `hepmc0` keeps HepMC only from the
first job of each sample in Condor mode. Use explicit output types when you
intend to validate results; `outputs: [all]` is not supported by validation.

When no output asks for HepMC (`hepmc`, `hepmc0` or `all`), the prepared copy
of the Pythia8 card sets `HEPMCoutput:file = autoremove` in place of the
default `auto`. Delphes still reads the events; MadGraph then deletes the file
instead of compressing several GB that would be thrown away. Any other value
in your card is kept, and your source card is not changed.

For LHCO conversion, choose a Delphes card that writes the branches required by
`root2lhco`: Event, Track, Tower, Photon, Electron, Muon, Jet and MissingET.
In particular, `TreeWriter` must enable `add Branch Calorimeter/towers Tower Tower`
when that collection is provided by the card. mgpd does not modify your detector
card automatically.

Each requested output is prepared independently. A missing file or a failure to
prepare ROOT, LHE, HepMC, logs or LHCO emits a warning and preserves the other
available outputs. If renaming a native file fails, Condor returns it under its
original name when available. Failed LHCO conversion or assembly never publishes
the partial file as final LHCO. If no requested file can be prepared, Condor
returns an empty archive.

Input preparation, simulation and final archive creation failures remain fatal.
Successful execution does not establish output completeness: run
`mgpd validate-results` to check the requested outputs. This behavior applies to
newly prepared jobs; saved preparations retain their frozen wrappers.

## Multicore jobs

MadGraph runs survey/refine channels and splits the Pythia8 shower over
`nb_core` cores. `run.cores` sets this per job:

| Value | Submit file | `run.mg5` |
| --- | --- | --- |
| `slot` (Condor default) | no `request_cpus`; passes `$$(Cpus)` to the worker | `set run_mode 2`, `set nb_core` = CPUs of the matched slot |
| integer `N` | `request_cpus = N` | `set run_mode 2`, `set nb_core N` |

JUPITER slots are static (2–4 CPUs): a job owns its whole slot whatever it
requests, so `slot` uses every CPU there without restricting where jobs run.
An integer only matches slots with at least `N` CPUs. Local modes keep the image
default unless an integer is given. On the JUPITER login node, shared by all
users and with 6 physical cores, a local run may use at most 6 cores (Condor
jobs are not limited). Each parallel channel is a separate
process, so memory use grows with the core count.

Condor jobs request 2048 MB of memory (`request_memory`) unless `run.memory`
gives another value in MB; without it HTCondor requests only 128 MB. On
JUPITER's static slots a job may use the whole slot's memory whatever it
requests, so the request mainly selects slots; raise it for processes that need
more than the default, so that jobs only match slots that have it.

Scratch disk use grows with the number of events. Unless `run.disk` gives a
value in MB, each job requests 2048 MB plus 512 KB per event when it runs
Pythia8 or Delphes, or when it uses its own `run.mg5`, and 64 KB per event at
parton level. For example, 20000 detector-level events per job request
12048 MB. The size per event depends on the process and the requested outputs,
so set `run.disk` from the `Disk (KB)` usage that finished jobs report in their
`.log` files. A request larger than every slot leaves jobs idle.

The images' global MadGraph configuration sets `run_mode = 0` and `nb_core = 1`,
which madevent reads after the `set` commands of the mg5 session. New
preparations therefore also write both values into the process configuration
(`save options RUN/Cards/me5_configuration.txt run_mode nb_core` before
`launch`). Without it, channels run one at a time whatever `nb_core` says.

For loop-induced processes (`[noborn=QCD]`) MadGraph splits each survey
iteration of a channel into only `int(sqrt(nb_core))` jobs, so when one or two
slow channels are left most cores sit idle. With more than one core, mgpd adds
`set survey_splitting` with the core count (`slot` uses the slot's CPUs) to
loop-induced processes only, so those channels use every core, for slightly more
total CPU. A `survey_splitting` line in the run card or `options.extra` is
respected instead.

MadGraph (2.9 to 3.8.1 at least) has a bug in the integrations it splits into
partial jobs: channels with two or more t-channel propagators get a cross
section 3 times too low, which biases both the total and the event mix. It
affects loop-induced processes, on any number of cores, and any other process
that sets `survey_splitting`
([issue 513](https://github.com/mg5amcnlo/mg5amcnlo/issues/513)). mgpd corrects
the generated Fortran code (`RUN/SubProcesses/P*/driver.f`) with a `shell`
command between `output RUN` and `launch RUN`; it changes nothing if MadGraph
already has the fix. Productions and gridpacks prepared with earlier versions
keep the error if they have such channels: loop-induced processes in every
earlier version, and processes without loops run on more than one core in
0.7.0-0.7.4. Prepare them again, including the gridpacks.

The former `expert` block (`expert.mode`, `expert.ncores`) has been removed;
preparation and validation reject it with the `run.cores` replacement. Remove
the block to use the slot default, or replace `mode: multi` + `ncores: N`
with `run.cores: N`. Saved productions and their recoveries
are not affected and keep the settings they were prepared with.

## Gridpacks

A gridpack production runs the survey once and lets every job generate events
from the resulting grids. It has two separate productions; the event production
is Condor only, while the gridpack can also be created locally:

1. `run.gridpack: create` with `njobs: 1` and `outputs: [gridpack, log]`. The
   job runs the survey (multicore, see above) and returns
   `output_<sample>_<cluster>_0_gridpack.tar.gz`. Do not give MadSpin, Pythia8
   or Delphes cards here: MadGraph cannot create a gridpack with a MadSpin card.
   mgpd adds `set keep_log none`, so MadGraph leaves the survey logs (not
   needed to generate events, but packed twice per channel and often most of
   a loop-induced gridpack) out of the gridpack. A `keep_log` line in the run
   card or `options.extra` is respected instead.
2. `run.gridpack: path/to/..._gridpack.tar.gz` for the event production. Give
   only `nevents`, `njobs`, `outputs`, `options.seed` and optional
   `cards.madspin`, `cards.pythia`, `cards.delphes`: the process and the run and
   parameter cards are fixed by the gridpack. Each job runs `gridrun` with
   its own seed, then MadSpin, Pythia8 and Delphes as usual.

```bash
mgpd prepare create.yml -o create-production --mode condor
mgpd execute create-production
mgpd validate-results create-production
tar -xzf create-production/output_tt_gridpack_*.tar.gz --wildcards '*_gridpack.tar.gz'
# set run.gridpack in events.yml to the extracted file
mgpd prepare events.yml -o events-production --mode condor
```

To use several cores for event generation, set `run.gridruns: N` together
with an integer `run.cores` of at least N in the event production. Each job then
runs N `gridrun` processes in parallel, each on its own copy of the gridpack
with about `nevents`/N events and its own seed, and merges their LHE files (and
MadSpin-decayed files) with MadGraph's `merge.pl` before a single
Pythia8/Delphes step. A job still returns one sample with `nevents` events.

- The seeds are frozen in the plan: a job uses N consecutive seeds starting
  from the seed recorded for it (`gridrun_seeds` in the manifest), so
  `njobs` × N must not exceed 30080. Recovery reruns the same seeds.
- Each gridrun reports its own cross-section estimate. `merge.pl` combines
  them (event-weighted mean, combined uncertainty) and gives every event the
  new weight, which is correct for `event_norm = average`, the MadGraph
  default; other conventions in the gridpack's run card fail the job. The
  job's LHE header is that of the first gridrun. Per-event systematic weights
  (`use_syst`) are kept as each gridrun wrote them.
  `merge.pl` refuses estimates that differ by more than 5%, so give each
  gridrun enough events for a stable estimate.
- The gain is in the parton-level generation (refine) only, so it matters
  when that dominates, as for loop-induced processes. Each copy of the gridpack
  takes disk space and memory in the job, and a job needs a slot with at least
  `run.cores` CPUs.

To create the gridpack on the local machine instead (for example on more cores
than a Condor slot has), use `mode: local-apptainer` or `local-docker` with an
integer `run.cores` in the creation configuration (at most 6 on the JUPITER
login node); without it MadGraph uses the image default of one core. The gridpack is left at
`RUN/Events/run_01/<sample>_gridpack.tar.gz` in the job directory, and
`mgpd validate-results` checks it. Set `run.gridpack` of the Condor event
production to that file; there is nothing to extract.

```bash
mgpd run create.yml -o create-production --mode local-apptainer
mgpd validate-results create-production
```

See [example12_gridpack](examples/example12_gridpack). The event production
records the gridpack's SHA256 and copies it into its inputs, so later changes
to the file do not affect it. Use the same image for both stages.

Limitations (MadGraph 3.3.2 and 3.5.6):

- Event generation from a gridpack is single-core: `gridrun` forces one core.
  Without `run.gridruns`, `run.cores` only speeds up the Pythia8 shower.
- The survey uses fixed gridpack precision (`accuracy 0.01`, 8 iterations).
  The cross section recorded in each job is MadGraph's estimate from that
  job's own events, so it varies between jobs within its uncertainty.
- Loop-induced (`[noborn=QCD]`) processes and MLM matching are supported.

## Status and validation

```bash
mgpd validate-config config.yml
mgpd status production --json
mgpd validate-results production --json > results.json
```

Run status queries from the submission host with the same user account.
`completed` describes job execution; validate results separately.

`mgpd status production --stages` also estimates where each running Condor job
is, from the last 16 KiB of its stdout (`condor_tail`): `preparation`,
`madgraph_setup`, `survey`, `event_generation`, `gridpack_creation`, `madspin`,
`pythia8`, `delphes`, `outputs` or `finished`, with MadGraph or Pythia8 job
progress when printed, and the last `ERROR` lines of the log:

```text
  test_gg_hhj_00000 [136.0]: running (stage: event_generation, jobs 15 done/4 running/4 idle [26h 16m], estimated)
```

The stage is an estimate and `unknown` when the tail has no recognizable line;
the scheduler state stays authoritative, and a failed `condor_tail` changes
neither the state nor the exit code. At most 50 running jobs are inspected per
call. Result states
are `valid`, `incomplete`, `invalid`, or `unavailable` when a required dependency
is missing. Cross sections from repeated jobs are not added together.

Validation defaults to the planned event count and seed and a positive cross
section. Override these policies when appropriate:

```bash
mgpd validate-results production --event-count nonempty \
  --allow-nonpositive-cross-section --skip-seed-check
```

`--event-count` accepts `exact`, `nonempty`, or `ignore`. Execution refuses changed
prepared inputs and repeated attempts. If submission has an unknown outcome,
inspect the scheduler before attempting recovery.

## Selective recovery

Plan recovery, then prepare only the eligible jobs you select:

```bash
mgpd recover production --plan --json
mgpd recover production -o retry-01 --job-id JOB_ID
mgpd execute retry-01
mgpd status retry-01
mgpd validate-results retry-01
```

Recovery preparation does not execute jobs; review the child before calling
`execute`. Repeat `--job-id` for multiple jobs; omit it to select all eligible jobs.
Use the same validation policies for planning and preparation. Recovery keeps
the original inputs and seeds and preserves good results. Keep parent and retry
directories in place. Active, held, or unknown Condor jobs cannot be recovered.
If a retry fails, plan the next recovery from that retry directory.

## Merging

Always merge from the original production directory to include its recoveries:

```bash
mgpd merge production
mgpd merge production --sample dielectron -o merged-dielectron
```

One valid attempt is selected per job. Different samples are kept separate,
under `merged/<sample>/` when several samples are selected. Repeat `--sample`
to choose several. Existing destinations are never overwritten.

Missing or invalid outputs and unfinished jobs block merging by default. The
error identifies affected jobs, formats and execution states. Use `--allow-partial` explicitly
for an incomplete dataset; omissions are recorded in `merge-report.json`.
To merge only selected formats, for example when LHCO conversion failed but all
jobs have valid LHE and ROOT, use:

```bash
mgpd merge production --formats lhe root
```

Only the selected formats are required, copied and merged. Other outputs do not
block this merge; they are excluded explicitly in `merge-report.json`. Every
logical job must still have a stopped, valid attempt for all selected formats.
`--allow-partial` separately permits omitting jobs that fail that requirement.
Formats from different attempts of the same job are never combined. The original
production manifest and full `validate-results` checks remain unchanged. This
option applies to production directories, not explicit archive merging.

`--backend local-apptainer` or `--backend local-docker` and `--image` override
the merge container. `--extract-lhe` decompresses LHE output; `--keep-all`
retains the input files. LHE, ROOT and LHCO are merged; HepMC is not.

For manually selected archives from **one sample and distinct jobs**:

```bash
mgpd merge output_sample_*.tar.gz -o merged.tar.gz \
  --backend local-apptainer --image /path/to/image.sif
```

With explicit archives, select one validated attempt per job yourself. An output
ending in `.tar.gz` creates an archive; any other name creates a directory.

## Fix models addition and restriction permission

As you don't have permission to modify /models inside MG directory you need to use a tmp models directory:

```
import model sm-lepton_masses
add model taudecay_UFO --output=./models_tmp
import ./models_tmp-lepton_masses
```


## Using custom cuts

- Prepare a file "user_cuts.f" with the cuts in the same directory as the run.mg5
- You can use input parameters defined in the run card
- Then add to run card, for example:

```
## Custom cuts
user_cuts.f = custom_fcts
0 = min_mtata
20 = max_mtata
```

## Using an assistant

The optional [MCP adapter](packages/mg-pythia-delphes-mcp/README.md) provides
SSH configuration and an end-to-end example for the same Condor workflow.

## Starting an analysis

Create an editable analysis YAML, using the basic Delphes ROOT example:

```bash
mgpd create-analysis
# Edit analysis.yml: objects, variables, cuts and histograms.
mgpd analyse production/merged --config analysis.yml -o analysis-results
```

`create-analysis` defaults to `analysis.yml` and never overwrites an existing
file. Choose another path or input format with
`mgpd create-analysis my-analysis.yml --format lhe` (also `root` or `lhco`).
The starter uses example dilepton selections; adapt them to your sample.
`analyse`, `analyze` and `ana` invoke the same analysis command.
