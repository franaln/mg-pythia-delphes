"""Render and package frozen production inputs without launching work."""
import string
import shutil
import shlex
import subprocess
import re
from pathlib import Path
import copy
import hashlib
import secrets
from datetime import datetime, timezone
import uuid
from .images import pin_image
from .templates import _resource, create_file_from_template, create_file_from_script_template
from .models import MAX_SEED, PreparedProduction
from .storage import (
    execution_lock,
    file_sha256,
    plan_sha256,
    read_production_manifest,
    write_manifest,
)
from .config import (core_options, get_config_options, gridpack_mode, resolve_gridruns,
                     resolve_container_image, resolve_cores, resolve_disk, resolve_memory,
                     resolve_run_mode,
                     validate_config, write_added_models_locally)

RUN_MODE_CONDOR_ALIASES = ('condor', 'jupiter')

def allocate_seeds(seed, count):
    """A numeric seed starts a deterministic sequence; 0/RANDOM selects a start."""
    if count < 1 or count > MAX_SEED:
        raise ValueError(f'Production needs between 1 and {MAX_SEED} jobs')
    if seed is None or seed == 0 or (isinstance(seed, str) and seed.upper().strip() == 'RANDOM'):
        start = secrets.randbelow(MAX_SEED) + 1
    elif type(seed) is int and 1 <= seed <= MAX_SEED:
        start = seed
    else:
        raise ValueError(f'options.seed must be 0, RANDOM, or an integer from 1 to {MAX_SEED}')
    return [((start - 1 + index) % MAX_SEED) + 1 for index in range(count)]


def gridrun_seeds(seed, gridruns):
    """Seeds of a job's parallel gridruns; the worker derives the same sequence."""
    return [((seed - 1 + index) % MAX_SEED) + 1 for index in range(gridruns)]


def render_seeded_run(text, seed):
    """Replace seed overrides and insert one explicit seed before final done."""
    lines = [line for line in text.splitlines()
             if not re.match(r'^\s*set\s+iseed(?:\s|=)', line, re.IGNORECASE)]
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().lower() == 'done':
        lines.pop()
    return '\n'.join(lines + [f'set iseed = {seed}', 'done', ''])


GRIDPACK_SWITCH = re.compile(r'^\s*(shower|detector|analysis|madspin)\s*=', re.IGNORECASE)
GRIDPACK_SHOWER_CARD = re.compile(r'^\s*\S*(pythia8|delphes|madspin)\S*\.dat\s*$', re.IGNORECASE)
LAUNCH = re.compile(r'^\s*launch(\s|$)')
# madevent rebuilds its job pool from Cards/me5_configuration.txt (read after the
# image's global configuration, which sets run_mode 0 / nb_core 1); 'set' in the
# mg5 session alone leaves one worker. Saving both keys there before launch
# makes the session values effective.
SAVE_CORE_OPTIONS = 'save options RUN/Cards/me5_configuration.txt run_mode nb_core'
# MadGraph (2.9 to 3.5.17, and up to 3.8.1) adds two iterations to channels with more than
# one t-channel propagator, also in the partial jobs of a split integration (grid
# mode -2), which do exactly one: their cross section comes out 3 times too low.
# It affects loop-induced processes (split survey on several cores, and refine)
# and any process with survey_splitting. Reported as mg5amcnlo/mg5amcnlo#513,
# fixed in 3.5.18.
# grep selects only drivers with the original condition: nothing changes in a
# MadGraph that already has the fix, nor in NLO outputs, which have no driver.f.
FIX_SPLIT_TCHANNEL = (
    "shell grep -slF 'if (nb_tchannel.gt.1) then' RUN/SubProcesses/P*/driver.f | xargs -r sed -i"
    r" -e 's/^      integer nb_tchannel$/&\n      integer use_cut\n      common \/to_weight\/use_cut/'"
    " -e 's/if (nb_tchannel.gt.1) then/if (nb_tchannel.gt.1.and.use_cut.ne.-2) then/'")


HEPMC_OUTPUT_LINE = re.compile(r'^(\s*HEPMCoutput:file\s*=\s*)(\S*)(.*)$', re.IGNORECASE)
HEPMC_OUTPUTS = ('hepmc', 'hepmc0', 'all')


def drop_unrequested_hepmc(card_path, outputs):
    """Have MadGraph delete the Pythia8 HepMC events when no job returns them.

    Delphes still reads the uncompressed file; 'autoremove' only skips the
    single-threaded gzip of several GB that would then be discarded. Only the
    default 'auto' (or an absent setting) changes; other values are the user's.
    """
    if any(value in HEPMC_OUTPUTS for value in outputs):
        return False
    card_path = Path(card_path)
    lines = card_path.read_text().splitlines()
    note = '! mgpd: HepMC output not requested; MadGraph deletes it instead of compressing it'
    for index, line in enumerate(lines):
        match = HEPMC_OUTPUT_LINE.match(line)
        if match:
            if match.group(2).lower() != 'auto':
                return False
            lines[index:index + 1] = [note, f'{match.group(1)}autoremove{match.group(3)}']
            break
    else:
        lines += [note, 'HEPMCoutput:file = autoremove']
    card_path.write_text('\n'.join(lines) + '\n')
    print('- HepMC not requested: MadGraph will delete it after Delphes instead of compressing it')
    return True


def user_sets_run_card(name, run_cards, commands):
    """True when a run card line (value = name) or a MadGraph command sets name."""
    card_line = re.compile(r'^[ \t]*[^#!\s][^=\n]*=[ \t]*' + name + r'\b', re.MULTILINE)
    return (any(card_line.search(text) for text in run_cards)
            or any(re.search(r'\b' + name + r'\b', command) for command in commands))


def gridpack_keep_log_options(run_cards, commands):
    """'set keep_log none' for gridpack creation unless the user chose keep_log.

    The survey logs are not read by gridrun, but MadGraph packs every
    channel's log twice; for loop-induced processes they can be most of the
    gridpack (18.9 of 19.2 GB unpacked in a real gg > hh(j) case). An explicit
    keep_log in a run card or in the MadGraph commands is left as given.
    """
    if user_sets_run_card('keep_log', run_cards, commands):
        return []
    return ['set keep_log none']


LOOP_INDUCED_PROCESS = re.compile(
    r'^[ \t]*(?:generate|add[ \t]+process)\b[^#\n]*\[[^\]#\n]*\bnoborn\b', re.MULTILINE | re.IGNORECASE)


def is_loop_induced(texts):
    """True when a generate/add process line (not a comment) uses [noborn=...]."""
    return any(LOOP_INDUCED_PROCESS.search(text) for text in texts)


def survey_splitting_options(cores, run_cards, commands, loop_induced):
    """'set survey_splitting <cores>' for loop-induced processes, unless the user chose it.

    For loop-induced processes MadGraph splits each survey iteration of a
    channel into int(sqrt(nb_core)) jobs in multicore mode, so the tail of the
    survey, where one or two hard channels are left, keeps most cores idle.
    Splitting into as many jobs as cores keeps them busy, for a little extra
    total CPU. 'slot' becomes the MGPD_NB_CORE placeholder that the Condor
    wrapper fills with the slot CPUs.

    Other processes are left alone: MadGraph does not split their survey unless
    survey_splitting is set. The split jobs need FIX_SPLIT_TCHANNEL.
    """
    if (not loop_induced or cores is None or cores == 1
            or user_sets_run_card('survey_splitting', run_cards, commands)):
        return []
    return ['set survey_splitting ' + ('MGPD_NB_CORE' if cores == 'slot' else str(cores))]


def insert_before_launch(text, commands):
    """Insert MadGraph interface options before the first launch command."""
    if not commands:
        return text
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if LAUNCH.match(line):
            return '\n'.join(lines[:index] + commands + lines[index:]) + '\n'
    raise ValueError('run.mg5 has no launch command')


def gridpack_creation_run(text):
    """Turn a full-chain run.mg5 into a parton-level gridpack creation.

    MadSpin/Pythia8/Delphes switches and cards are dropped: they run in the
    event-production stage (MadGraph cannot create a gridpack with a MadSpin
    card; gridrun decays events when the card is in the gridpack's Cards).
    """
    lines = [line for line in text.splitlines()
             if not GRIDPACK_SWITCH.match(line) and not GRIDPACK_SHOWER_CARD.match(line)]
    for index, line in enumerate(lines):
        if LAUNCH.match(line):
            lines.insert(index + 1, 'shower=OFF')
            return '\n'.join(lines) + '\n'
    raise ValueError('run.mg5 has no launch command')


def prepare_gridpack_run_inputs(config, output_dir):
    """Stage 2: copy the gridpack and shower cards; the worker runs gridrun."""
    run_name = config['run']['name']
    run_dir = Path(output_dir) / f'run_{run_name}'
    (run_dir / 'cards').mkdir(parents=True)
    shutil.copyfile(Path(config['run']['gridpack']), run_dir / 'gridpack.tar.gz')
    cards = config.get('cards', {})
    if 'madspin' in cards:
        shutil.copyfile(Path(cards['madspin']), run_dir / 'cards' / 'madspin_card.dat')
    if 'pythia' in cards:
        shutil.copyfile(Path(cards['pythia']), run_dir / 'cards' / 'pythia8_card.dat')
        drop_unrequested_hepmc(run_dir / 'cards' / 'pythia8_card.dat',
                               config['run'].get('outputs', ['lhe', 'lhco', 'log']))
    if 'delphes' in cards:
        shutil.copyfile(Path(cards['delphes']), run_dir / 'cards' / 'delphes_card.dat')
    cores = resolve_cores(config, config['run']['mode'])
    nb_core = 'MGPD_NB_CORE' if cores == 'slot' else (cores or '')
    (run_dir / 'mgpd_mode').write_text('gridpack-run\n')
    gridruns = resolve_gridruns(config)
    if gridruns > 1:
        (run_dir / 'merge_lhe.py').write_bytes(_resource('templates/merge_lhe.py').read_bytes())
    (run_dir / 'gridpack_run.cfg').write_text(
        f"nevents={config['run'].get('nevents', 10_000)}\nnb_core={nb_core}\n"
        + (f'gridruns={gridruns}\n' if gridruns > 1 else ''))
    return {run_name: str(run_dir)}


def prepare_sample_inputs(config, output_dir):
    """Copy sample inputs and render unseeded MG commands; never run physics tools."""
    output_dir = Path(output_dir)

    stage = gridpack_mode(config)
    if stage == 'run':
        return prepare_gridpack_run_inputs(config, output_dir)
    resolved_cores = resolve_cores(config, config['run'].get('mode', 'local'))
    cores = core_options(resolved_cores)

    # Inputs
    run_name = config['run']['name']
    run_nevents = config['run'].get('nevents', 10_000)
    run_dirs = {}

    #  Custom input
    if 'input_files' in config or 'input_dir' in config or 'input_dirs' in config:

        if 'input_dirs' in config:

            for name, input_dir in config['input_dirs'].items():

                model_name = f'{run_name}_{name}'
                run_dir_model = output_dir / f'run_{model_name}'
                run_dirs[model_name] = run_dir_model

                shutil.copytree(Path(input_dir), run_dir_model)

        elif 'input_dir' in config:

            run_dir = output_dir / f'run_{run_name}'
            run_dirs[run_name] = run_dir

            shutil.copytree(Path(config['input_dir']), run_dir)

        else:

            run_dir = output_dir / f'run_{run_name}'
            run_dirs[run_name] = run_dir

            run_dir.mkdir(exist_ok=True)
            for f in config['input_files']:
                shutil.copy(Path(f), run_dir)


        for name, run_dir in run_dirs.items():

            if not (run_dir / 'run.mg5').exists():
                raise Exception('Error in input files: run.mg5 not found in input dir')

            run_mg5_str = (run_dir / 'run.mg5').read_text()

            options = [
                f'set run_tag = {name}',
                f'set nevents = {run_nevents}',
            ]

            options += get_config_options(config)
            run_cards = [path.read_text(errors='replace') for path in sorted(run_dir.rglob('*run_card*.dat'))]
            process_texts = [run_mg5_str] + [path.read_text(errors='replace')
                                             for path in sorted(run_dir.rglob('*proc_card*.dat'))]
            options += survey_splitting_options(resolved_cores, run_cards, options + [run_mg5_str],
                                                is_loop_induced(process_texts))
            if stage == 'create':
                options.append('set gridpack True')
                options += gridpack_keep_log_options(run_cards, options + [run_mg5_str])
                run_mg5_str = gridpack_creation_run(run_mg5_str)
            run_mg5_str = insert_before_launch(
                run_mg5_str, cores + ([SAVE_CORE_OPTIONS] if cores else []) + [FIX_SPLIT_TCHANNEL])

            options_str = '\n'.join(options)

            print('Adding the following options to run.mg5')
            print(options_str)
            if 'done' in run_mg5_str:
                run_mg5_str = run_mg5_str.replace('done', '')

            run_mg5_str += options_str
            run_mg5_str += '\n\ndone\n'

            (run_dir / 'run.mg5').write_text(run_mg5_str)


    else:

        #  Cards
        config_cards = config['cards']

        run_madspin = False
        run_pythia = False
        run_delphes = False

        ## Param card
        ## FIX: param card could be optional
        ## allow loop through param cards
        if 'param' in config_cards and isinstance(config_cards['param'], dict):

            for name, card in config_cards['param'].items():
                model_name = f'{run_name}_{name}'
                run_dir_model = output_dir / f'run_{model_name}'

                run_dirs[model_name] = run_dir_model

                run_dir_model.mkdir(exist_ok=True)
                (run_dir_model / 'cards').mkdir(exist_ok=True)

                shutil.copyfile(Path(card), run_dir_model / 'cards' / 'param_card.dat')

        else:
            run_dir = output_dir / f'run_{run_name}'
            run_dirs[run_name] = run_dir

            #if not os.path.exists(inputs_dir):
            run_dir.mkdir(exist_ok=True)
            (run_dir / 'cards').mkdir(exist_ok=True)

            if 'param' in config_cards:
                shutil.copyfile(Path(config_cards["param"]), run_dir / 'cards' / 'param_card.dat')

        ## Other cards
        run_madspin = 'madspin' in config_cards
        run_pythia  = 'pythia' in config_cards
        run_delphes = 'delphes' in config_cards

        for name, run_dir in run_dirs.items():
            shutil.copyfile(Path(config_cards['run']), run_dir / 'cards' / 'run_card.dat')
            if run_madspin:
                shutil.copyfile(Path(config_cards["madspin"]), run_dir / 'cards' / 'madspin_card.dat')
            if run_pythia:
                shutil.copyfile(Path(config_cards["pythia"]),  run_dir / 'cards' / 'pythia8_card.dat')
                drop_unrequested_hepmc(run_dir / 'cards' / 'pythia8_card.dat',
                                       config['run'].get('outputs', ['lhe', 'lhco', 'log']))
            if run_delphes:
                shutil.copyfile(Path(config_cards["delphes"]), run_dir / 'cards' / 'delphes_card.dat')

        cards_str = 'cards/run_card.dat\n'
        if 'param' in config_cards:
            cards_str += 'cards/param_card.dat\n'
        if run_madspin:
            cards_str += 'cards/madspin_card.dat\n'
        if run_pythia:
            cards_str += 'cards/pythia8_card.dat\n'
        if run_delphes:
            cards_str += 'cards/delphes_card.dat\n'


        # -------------
        #  MG Run file
        # -------------
        print(f'- Preparing run.mg5 file')
        if 'proc' in config_cards:
            print(f'- Using proc_card from {config_cards["proc"]}')
            process_str = Path(config_cards['proc']).read_text()
        elif 'process' in config:
            print(f'- Using process from config file')
            process_str = config['process']
        process_str, added_models = write_added_models_locally(process_str)
        for command, replacement in added_models:
            print(f'- The image is read-only: replacing "{command}" with "{"; ".join(replacement)}"')

        config_options = get_config_options(config)
        mg_core_options = cores
        run_cards = [Path(config_cards['run']).read_text(errors='replace')] if 'run' in config_cards else []
        config_options += survey_splitting_options(resolved_cores, run_cards, config_options + [process_str],
                                                   is_loop_induced([process_str]))
        if stage == 'create':
            config_options.append('set gridpack True')
            config_options += gridpack_keep_log_options(run_cards, config_options + [process_str])

        if 'set run_card custom_fcts /local/user_cuts.f' in config_options:
            # copy user cut module to each run dir
            shutil.copyfile(Path('user_cuts.f'), run_dir / 'user_cuts.f')

        for name, run_dir in run_dirs.items():

            options = [
                f'set run_tag = {name}',
                f'set nevents = {run_nevents}',
            ]

            options += config_options

            replace_dict = {
                'process': process_str,
                'run_madspin': 'madspin=ON' if run_madspin else '', #madspin=OFF',
                'run_pythia': 'shower=Pythia8' if run_pythia else 'shower=OFF',
                'run_delphes': 'detector=Delphes' if run_delphes else '',
                'cards': cards_str,
                'options': '\n'.join(options),
                'core_options': '\n'.join(mg_core_options)
            }

            create_file_from_template('run.mg5', run_dir / 'run.mg5', replace_dict)
            text = (run_dir / 'run.mg5').read_text()
            (run_dir / 'run.mg5').write_text(insert_before_launch(
                text, ([SAVE_CORE_OPTIONS] if mg_core_options else []) + [FIX_SPLIT_TCHANNEL]))


    if stage == 'create':
        for directory in run_dirs.values():
            (Path(directory) / 'mgpd_mode').write_text('gridpack-create\n')

    return {name: str(directory) for name, directory in run_dirs.items()}


def prepare_job_plan(config, output_dir, run_dirs, run_mode):
    """Freeze seeds; write local commands or a shared Condor seed template."""

    output_dir = Path(output_dir)

    run_njobs = config['run'].get('njobs', 1)
    run_nevents = config['run'].get('nevents', 10_000)
    run_outputs = config['run'].get('outputs', ['lhe', 'lhco', 'log'])
    # Each parallel gridrun of a job has its own seed: a job takes a block of
    # consecutive seeds and is identified by the first (see resolve_gridruns).
    gridruns = resolve_gridruns(config)
    block_seeds = allocate_seeds(config.get('options', {}).get('seed'), len(run_dirs) * run_njobs * gridruns)
    seeds = iter(block_seeds[::gridruns])

    planned_jobs = []
    local_dirs = {}

    for sample, directory in run_dirs.items():
        directory = Path(directory)
        # A gridpack event production has no run.mg5: the seed is a gridrun argument.
        text = (directory / 'run.mg5').read_text() if (directory / 'run.mg5').exists() else None
        if run_mode in RUN_MODE_CONDOR_ALIASES and text is not None:
            (directory / 'run.mg5').write_text(render_seeded_run(text, 'XXXX'))
        for index in range(run_njobs):
            seed = next(seeds)
            job_id = f'{sample}_{index:05d}'
            outputs = [value for value in run_outputs if value != 'hepmc0']
            if 'hepmc0' in run_outputs and index == 0 and 'hepmc' not in outputs:
                outputs.append('hepmc')
            if run_mode in RUN_MODE_CONDOR_ALIASES:
                seed_path = None
            else:
                job_directory = directory if run_njobs == 1 else directory.with_name(f'{directory.name}_job{index:05d}')
                if job_directory != directory:
                    shutil.copytree(directory, job_directory)
                local_dirs[job_id] = (sample, str(job_directory))
                seed_path = job_directory / 'run.mg5'
            if seed_path is not None:
                seed_path.write_text(render_seeded_run(text, seed))

            planned_jobs.append({'job_id': job_id, 'sample': sample, 'index': index,
                                 'seed': seed, 'nevents': run_nevents, 'outputs': outputs or ['log'],
                                 **({'gridrun_seeds': gridrun_seeds(seed, gridruns)} if gridruns > 1 else {}),
                                 **({'run_file': str(seed_path.relative_to(output_dir))} if seed_path is not None else {})})

    if local_dirs and run_njobs > 1:
        for directory in run_dirs.values():
            shutil.rmtree(directory)

    return planned_jobs, local_dirs


def package_sample_inputs(output_dir, run_dirs, run_mode):
    """Package shared Condor inputs, retaining local directories in local modes."""
    output_dir = Path(output_dir)
    if run_mode in RUN_MODE_CONDOR_ALIASES:
        for name, run_dir in run_dirs.items():
            archive_path = output_dir / f'run_{name}.tar.gz'
            print(f'- Compressing input files here: {archive_path}')
            subprocess.run(['tar', '-czf', str(archive_path), '-C', str(run_dir), '.'], check=True)
            shutil.rmtree(run_dir)
    else:
        print('- Running locally, no need to compress input files')


def prepare_wrappers(output_dir, local_dirs, run_mode, outputs=None):
    """Write executable wrappers without starting containers or submitting jobs."""

    output_dir = Path(output_dir)

    if run_mode in ('condor', 'jupiter'):
        script_path = output_dir / 'run_mgpd_condor.sh'
        print(f'- Preparing run script: {script_path}')
        create_file_from_script_template('run_mgpd_condor.sh', script_path)
        script_path.chmod(0o755)
    elif run_mode in ('local-docker', 'local-apptainer'):
        for name, run_dir in local_dirs.values():
            script_path = Path(run_dir) / 'run_mgpd_local.sh'
            print(f'- Preparing run script: {script_path}')
            create_file_from_script_template(
                'run_mgpd_local.sh',
                script_path,
                { '# MGPD_LOCAL_OUTPUTS': 'outputs=' + shlex.quote(' '.join(outputs or [])) }
            )
            script_path.chmod(0o755)


def condor_resources(cores):
    """Submit-file lines and extra wrapper argument for the resolved cores.

    'slot' passes the matched slot's CPU count ($$(Cpus), substituted by
    HTCondor at match time) to the worker, which writes it into run.mg5.
    """
    if cores == 'slot':
        return '# MadGraph uses every CPU of the matched slot: $$(Cpus) at match time', ' $$(Cpus)'
    if type(cores) is int:
        return f'request_cpus = {cores}', ''
    return '', ''


# Directories that every Condor worker mounts, at the same path, inside the
# job's container (JUPITER binds only /mnt/R5; /home is not visible there).
# Jobs of a production under one of them copy their archive there themselves.
SHARED_OUTPUT_ROOTS = ('/mnt/R5',)


def on_shared_filesystem(directory, roots=None):
    """Whether the resolved directory is inside one of the shared roots."""
    directory = Path(directory).expanduser().resolve()
    for root in SHARED_OUTPUT_ROOTS if roots is None else roots:
        root = Path(root).resolve()
        if directory == root or root in directory.parents:
            return True
    return False


def condor_delivery(directory, execution=None):
    """execution entries 'shared_filesystem' and 'worker_image' for a Condor plan.

    execution is the parent plan's saved execution block for a recovery, None
    for a new plan. Plans that record 'shared_filesystem' (True or False) carry
    a wrapper able to copy its own output, so their recoveries decide again from
    their own directory; older plans keep returning outputs through HTCondor.
    """
    if execution is not None and 'shared_filesystem' not in execution:
        return {}
    return {'shared_filesystem': on_shared_filesystem(directory), 'worker_image': True}


def prepare_condor_submission(config, output_dir, container_image_path, planned_jobs, production_id=None,
                              resources=None, shared_filesystem=False, worker_image=None):
    """Render the submit file; no scheduler access is performed here.

    resources is the saved execution['resources'] (None for older plans).
    shared_filesystem is the saved execution['shared_filesystem'] (False for
    older plans, whose frozen wrapper cannot copy its own output, and for
    production directories that the workers do not mount): when True, the
    wrapper copies its output archive into the submit directory ($$([Iwd]))
    itself, instead of returning it through the scheduler.
    worker_image is the saved execution['worker_image']; when True, workers
    use their local copy of the image (transfer_container = false). Plans
    saved before that key used it exactly when shared_filesystem was True.
    """
    output_dir = Path(output_dir)
    config_run = config['run']
    run_name = config_run['name']
    run_email = config_run.get('email', '')
    job_replace_dict = {}
    if worker_image is None:
        worker_image = shared_filesystem

    job_replace_dict['container_image'] = container_image_path
    if worker_image:
        # The image must exist at this path on every worker; HTCondor would
        # otherwise send it from the submit host to each job.
        job_replace_dict['transfer_container'] = 'transfer_container = false'
    else:
        job_replace_dict['transfer_container'] = ''
    if shared_filesystem:
        # The wrapper writes the archive to the production directory itself;
        # an empty list returns nothing else (stdout, stderr and the log still return).
        job_replace_dict['transfer_outputs'] = 'transfer_output_files = ""'
    else:
        job_replace_dict['transfer_outputs'] = 'transfer_output_files = $(output_name).tar.gz'

    if run_email:
        job_replace_dict['notifications'] = f"notification = always\nnotify_user = {run_email}"
    else:
        job_replace_dict['notifications'] = ''


    # job requirements
    if 'requirements' in config_run:
        requirements = config_run['requirements']
        job_replace_dict['requirements'] = f'requirements = {requirements}'
    else:
        job_replace_dict['requirements'] = ''

    job_replace_dict['input_file'] = 'run_$(run_name).tar.gz'
    legacy = all('run_file' in job for job in planned_jobs)
    if not legacy and any('run_file' in job for job in planned_jobs):
        raise ValueError('Cannot mix legacy and numeric-seed Condor jobs')
    request, cores_argument = condor_resources((resources or {}).get('cores'))
    # Plans saved before run.memory/run.disk have no such entries and request none.
    memory = (resources or {}).get('memory')
    disk = (resources or {}).get('disk')
    lines = [request] if request else []
    if memory is not None:
        lines.append(f'request_memory = {memory}')
    if disk is not None:
        lines.append(f'request_disk = {disk} MB')
    request = '\n'.join(lines)
    job_replace_dict['resources'] = request
    arguments = ('$(run_name) $(input_file) $(outputs) $(output_name) ' +
                 ('$(seed_file)' if legacy else '$(seed)') + cores_argument)
    if shared_filesystem:
        if legacy:
            raise ValueError('Legacy Condor plans cannot copy outputs from the worker')
        # Sixth argument '-' means no slot CPU count; the seventh is the
        # submit directory, evaluated from the job ad at match time.
        arguments += ('' if cores_argument else ' -') + ' $$([Iwd])'
    job_replace_dict['arguments'] = arguments
    job_replace_dict['transfer_inputs'] = '$(input_file),$(seed_file)' if legacy else '$(input_file)'

    # A single itemdata queue statement: HTCondor >= 25 rejects submit files
    # with statements after a queue, so one 'queue 1' block per job no longer
    # parses. Items are submitted in order, keeping the -terse ID mapping.
    # 'outputs' goes last because the last variable takes the rest of the line
    # (its value contains commas).
    seed_var = 'seed_file' if legacy else 'seed'
    rows = []
    for job in planned_jobs:
        if legacy:
            seed_value = str(job['run_file'])
        else:
            if type(job['seed']) is not int or not 1 <= job['seed'] <= MAX_SEED:
                raise ValueError('Invalid frozen job seed')
            seed_value = str(job['seed'])
        row = [job['job_id'], job['sample'], seed_value]
        for value in row:
            if not value or re.search(r'[\s,()"]', value):
                raise ValueError(f'Unsafe Condor itemdata value: {value!r}')
        rows.append(' '.join(row + [','.join(job['outputs'])]))

    jobs = ''
    if production_id:
        jobs += f'+MGProductionId = "{production_id}"\n'
        jobs += '+MGJobId = "$(mg_job_id)"\n'
    jobs += f'queue mg_job_id, run_name, {seed_var}, outputs from (\n'
    jobs += ''.join(f'{row}\n' for row in rows)
    jobs += ')\n'

    job_replace_dict['jobs'] = jobs

    # Save job.sub file
    job_file = f'job_{run_name}.sub'
    output_path = output_dir / job_file

    print(f'- Saving job submission description in {output_path}')
    create_file_from_template('job.sub', output_path, job_replace_dict)

    return job_file


def _prepare_production(config, output, force=False):
    """Prepare files and return an execution plan, without launching work.

    Does not mutate config or change the process working directory. Relative
    inputs are resolved from the caller's cwd, matching the historical CLI.
    """

    validate_config(config)

    original_config = copy.deepcopy(config)
    config = copy.deepcopy(config)

    run_mode = resolve_run_mode(config['run'].get('mode', 'local'))
    config['run']['mode'] = run_mode

    image, image_identity = pin_image(resolve_container_image(config['run'], run_mode), run_mode)

    output_dir = Path(output).expanduser().absolute()

    print(f'- Using working/output dir: {output_dir}')
    if output_dir.exists():
        if not force:
            raise FileExistsError(f'Output directory already exists: {output_dir}')
        print('Output dir already exists. Removing it.')
        shutil.rmtree(output_dir)
    output_dir.mkdir()

    cores = resolve_cores(config, run_mode)
    stage = gridpack_mode(config)
    run_dirs = prepare_sample_inputs(config, output_dir)
    jobs, local_dirs = prepare_job_plan(config, output_dir, run_dirs, run_mode)

    prepared_files = {}
    for path in sorted(output_dir.rglob('*')):
        if path.is_file():
            prepared_files[str(path.relative_to(output_dir))] = hashlib.sha256(path.read_bytes()).hexdigest()

    manifest = {
        'schema_version': 2,
        'production_id': uuid.uuid4().hex,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'state': 'prepared',
        'config': original_config,
        'image': image,
        'mode': run_mode,
        'image_identity': image_identity,
        'jobs': jobs,
        'prepared_input_sha256': prepared_files
    }

    package_sample_inputs(output_dir, run_dirs, run_mode)
    prepare_wrappers(output_dir, local_dirs, run_mode, config['run'].get('outputs', ['lhe', 'lhco', 'log']))

    execution = {}
    resources = {}
    if cores is not None:
        resources['cores'] = cores
    memory = resolve_memory(config, run_mode)
    if memory is not None:
        resources['memory'] = memory
    disk = resolve_disk(config, run_mode)
    if disk is not None:
        resources['disk'] = disk
    if resources:
        execution['resources'] = resources
    if stage == 'run':
        gridpack = Path(config['run']['gridpack'])
        execution['gridpack'] = {'stage': 'run', 'source': str(gridpack.absolute()),
                                 'sha256': file_sha256(gridpack)}
    elif stage == 'create':
        execution['gridpack'] = {'stage': 'create'}

    submit_file = None
    if run_mode in RUN_MODE_CONDOR_ALIASES:
        execution.update(condor_delivery(output_dir))
        if not execution['shared_filesystem']:
            print(f'- Output directory is not under {", ".join(SHARED_OUTPUT_ROOTS)}: '
                  'HTCondor returns the output archives')
        submit_file = prepare_condor_submission(config, output_dir, image, jobs, manifest['production_id'],
                                                resources=execution.get('resources'),
                                                shared_filesystem=execution['shared_filesystem'],
                                                worker_image=execution['worker_image'])
    manifest['execution'] = {'submit_file': submit_file, **execution}
    manifest['execution_input_sha256'] = {
        str(path.relative_to(output_dir)): file_sha256(path)
        for path in sorted(output_dir.rglob('*')) if path.is_file()
    }
    manifest['plan_sha256'] = plan_sha256(manifest)

    write_manifest(output_dir, manifest)

    return PreparedProduction(str(output_dir), manifest, local_dirs, submit_file)


def prepare_production(config, output, force=False):
    """Prepare a new plan; --force cannot erase an execution attempt."""

    output_dir = Path(output).expanduser().resolve()

    if output_dir.exists() and force:

        with execution_lock(output_dir):
            manifest_path = output_dir / 'manifest.json'
            if manifest_path.exists():
                saved = read_production_manifest(output_dir)
                if saved.get('recovery') or saved.get('recoveries'):
                    raise ValueError('Cannot overwrite a production with recovery ownership; use a new output directory')
                if saved.get('execution_attempt') or saved.get('state') != 'prepared':
                    raise ValueError('Cannot overwrite an attempted production; use a new output directory')

            return _prepare_production(config, output_dir, force=True)

    return _prepare_production(config, output_dir, force=force)
