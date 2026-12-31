# mg-pythia-delphes

Run MadGraph, optionally MadSpin, Pythia8 and Delphes from a YAML configuration,
locally with Docker/Apptainer or through HTCondor.

This page covers the usual workflow. The [user guide](docs/user-guide.md) has all
the options and details.

## Installation

On JUPITER (IFLP/HEP cluster) `mgpd` is already installed. Elsewhere you need Linux/macOS,
Python 3.9+, Docker or Apptainer, and a
[container image](https://hub.docker.com/r/franaln/mg-pythia-delphes). From the
repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install '.[validation]'
```

## Quick start

```bash
cd examples/example7_parton_only
mgpd prepare config.yml -o production --mode condor   # create the inputs, to review
mgpd execute production                               # submit the jobs
mgpd status production
mgpd validate-results production                      # when the jobs finish
mgpd merge production                                 # writes production/merged/
```

`mgpd run` prepares and executes in one step. Use a new output directory for each
production. The [example catalog](examples/README.md) covers Pythia, Delphes,
MadSpin, parameter scans and gridpacks.

## Configuration

Create a configuration with editable cards, then adapt `config.yml` and `cards/`:

```bash
mgpd create my-config --process "generate p p > ta+ ta-" --level detector --mode condor
mgpd create another-config --copy my-config --nevents 1000
mgpd validate-config my-config/config.yml
```

`--level` is `parton` (default), `particle` or `detector`. A minimal `config.yml`:

```yaml
run:
  name: dielectron
  mode: condor
  image: mg-pythia-delphes-3.5.18
  nevents: 100        # per job
  njobs: 2
  outputs: [lhe, log]

process: |
  import model sm
  generate p p > e+ e-

cards:
  run: run_card.dat   # relative to this file

options:
  seed: 1001
```

Do not put `output` or `launch` in the process: mgpd adds them.

| Setting | Usage |
| --- | --- |
| `run.mode` | `local` (default), `local-docker`, `local-apptainer` or `condor` |
| `run.image` | Docker image, Apptainer `.sif` path or Condor image name |
| `run.outputs` | `lhe`, `hepmc`, `hepmc0` (first job only), `root`, `lhco`, `log` |
| `run.cores`, `run.memory`, `run.disk` | Resources per job; see [Multicore jobs](#multicore-jobs) |
| `run.gridpack`, `run.gridruns` | See [Gridpacks](#gridpacks) |
| `run.email`, `run.requirements` | Condor notification address and requirements |
| `cards.param` | Parameter card, or a mapping of names to cards for a scan |
| `cards.pythia`, `cards.delphes`, `cards.madspin` | Enable each step |
| `options.seed` | First seed; omit it for a random one |
| `options.ecm`, `options.extra` | Energy in GeV and extra MadGraph commands |

More: [processes and models](docs/user-guide.md#processes-and-models),
[copying configurations](docs/user-guide.md#copying-a-configuration),
[outputs](docs/user-guide.md#outputs),
[custom cuts](docs/user-guide.md#custom-cuts).

## Multicore jobs

Condor jobs use all the CPUs of their slot by default. Set `run.cores: N` to
request N; local runs use one core unless you set it. `run.memory` (default 2048) and `run.disk` (default estimated from
`nevents`) are in MB. [Details](docs/user-guide.md#multicore-jobs).

> **Productions made before 0.7.6:** a MadGraph bug
> ([issue 513](https://github.com/mg5amcnlo/mg5amcnlo/issues/513)) made channels
> with two or more t-channel propagators 3 times too low, in loop-induced
> processes and, with mgpd 0.7.0-0.7.4, in multicore runs of any process. mgpd now
> corrects it, but affected productions and gridpacks must be prepared again.
> [Details](docs/user-guide.md#split-integration-bug).

## Gridpacks

A gridpack runs the slow integration once; many jobs then generate events from it. It is done in two parts:

1. Create it with `run.gridpack: create`, `njobs: 1` and
   `outputs: [gridpack, log]`, without MadSpin, Pythia8 or Delphes cards.
2. Set `run.gridpack: path/to/..._gridpack.tar.gz` in a second configuration, for
   Condor, with `nevents`, `njobs`, `outputs`, the seed and those cards if wanted.

Use the same image for both. See [example12_gridpack](examples/example12_gridpack)
and the [details](docs/user-guide.md#gridpacks), including parallel generation
with `run.gridruns`.

## Status, validation and recovery

```bash
mgpd status production --stages           # estimate the stage of each running job
mgpd validate-results production          # check files, event counts, seeds, cross section
mgpd recover production --plan            # list the jobs that can be recovered
mgpd recover production -o retry-01       # prepare them again, same inputs and seeds
mgpd execute retry-01
```

A completed job can still have missing outputs: always validate. Keep the original
and retry directories in place.
[Validation](docs/user-guide.md#status-and-validation) and
[recovery](docs/user-guide.md#selective-recovery) options.

## Merging

Merge from the original production directory; valid recovered jobs are included:

```bash
mgpd merge production
mgpd merge production --formats lhe root  # only these formats
```

Missing or invalid jobs stop the merge unless you pass `--allow-partial`. HepMC
files are not merged. [Details](docs/user-guide.md#merging).

## Analysis

```bash
mgpd create-analysis                      # writes analysis.yml, to edit
mgpd analyse production/merged --config analysis.yml -o analysis-results
```

The starter selects dileptons in Delphes ROOT files; use `--format lhe` or `lhco`
for the others.

## Using an assistant

The optional [MCP adapter](packages/mg-pythia-delphes-mcp/README.md) lets an
assistant run the same Condor workflow.
