"""YAML loading, validation and container-reference resolution."""
import socket
import yaml
import re
from pathlib import Path

from .models import MAX_SEED
from .images import DEFAULT_VERSION, apptainer_reference, docker_reference
from .templates import _resource


def on_jupiter():
    """True on the JUPITER login node (short hostname 'jupiter')."""
    return socket.gethostname().lower().rstrip('.').split('.')[0] == 'jupiter'


def resolve_run_mode(mode):
    """Resolve only the local alias; explicit backends are preserved."""
    if mode != 'local':
        return mode
    return 'local-apptainer' if on_jupiter() else 'local-docker'


def get_config_options(config):
    config_options = []
    if 'options' in config:
        opts = config['options']
        if 'seed' in opts:
            if isinstance(opts['seed'], str) and opts['seed'].strip().upper() == 'RANDOM':
                config_options.append(f'set iseed = RANDOM')
            else:
                config_options.append(f'set iseed = {opts["seed"]}')
        if 'ecm' in opts:
            config_options.append(f'set ebeam1 = {float(opts["ecm"]) / 2}')
            config_options.append(f'set ebeam2 = {float(opts["ecm"]) / 2}')
        if 'use_syst' in opts:
            config_options.append(f'set use_syst = {opts["use_syst"]}')
        if 'extra' in opts:
            if isinstance(opts['extra'], str):
                config_options.append(opts['extra'])
            elif isinstance(opts['extra'], list):
                config_options.extend(opts['extra'])
        if 'user_cuts' in opts:
            config_options.append('set user_cut_module user_modules.py')

    return config_options


def reject_expert_options(config):
    """The removed 'expert' block fails explicitly with its run.cores replacement."""
    if 'expert' not in config:
        return
    expert = config['expert'] if isinstance(config['expert'], dict) else {}
    ncores = expert.get('ncores')
    if expert.get('mode') == 'multi' and type(ncores) is int and ncores > 1:
        hint = f'use run.cores: {ncores}'
    elif expert.get('mode') == 'multi' or str(ncores).lower() == 'all':
        hint = "remove it to use every CPU of the Condor slot (run.cores: slot, the default)"
    else:
        hint = ('remove it to use every CPU of the Condor slot (the default), '
                'or set run.cores: 1 to keep one core')
    raise ValueError(f"The 'expert' block ({config['expert']!r}) is no longer supported: {hint}. "
                     "Productions prepared earlier are not affected.")


MAX_CORES = 256
# The JUPITER login node has 6 physical cores (12 with hyperthreading) shared by
# every user; a local run there may use at most this many.
JUPITER_LOCAL_MAX_CORES = 6
CONDOR_MODES = ('condor', 'jupiter')
GRIDPACK_OUTPUTS = ('gridpack', 'log')


def gridpack_mode(config):
    """Return None, 'create' or 'run' for the configured gridpack stage."""
    value = config['run'].get('gridpack')
    if value is None or value is False:
        return None
    return 'create' if value == 'create' else 'run'


# Memory requested by each Condor job when run.memory is not set, in MB. The
# HTCondor default (128 MB) is far below what MadGraph/Pythia/Delphes jobs use;
# with a hard cgroup policy on partitionable slots it would kill them. This is
# a few times the peak of typical detector-level jobs and fits every JUPITER slot.
DEFAULT_CONDOR_MEMORY_MB = 2048
MAX_MEMORY_MB = 1024 * 1024


def resolve_memory(config, run_mode):
    """Memory (MB) requested by each Condor job, or None outside Condor."""
    run = config['run']
    if 'memory' not in run:
        return DEFAULT_CONDOR_MEMORY_MB if run_mode in CONDOR_MODES else None
    memory = run['memory']
    if type(memory) is not int or not 1 <= memory <= MAX_MEMORY_MB:
        raise ValueError(f'run.memory must be an integer number of MB from 1 to {MAX_MEMORY_MB}')
    if run_mode not in CONDOR_MODES:
        raise ValueError('run.memory is only used in Condor mode')
    return memory


# Scratch disk requested by each Condor job when run.disk is not set: a fixed
# part for the MadGraph process directory plus a part per event. Showered and
# detector-level jobs keep HepMC, ROOT and the output archive at once, and
# measured detector-level jobs peaked below 0.5 MB per event; parton-level jobs
# keep only LHE files. A user-supplied run.mg5 may run any level, so it is
# counted as showered. HTCondor's default (about the size of the inputs) is
# far smaller. The estimate is not a limit: run.disk replaces it.
DISK_BASE_MB = 2048
DISK_KB_PER_EVENT = {'parton': 64, 'shower': 512}
MAX_DISK_MB = 1024 * 1024 * 1024


def resolve_disk(config, run_mode):
    """Scratch disk (MB) requested by each Condor job, or None outside Condor."""
    run = config['run']
    if 'disk' in run:
        disk = run['disk']
        if type(disk) is not int or not 1 <= disk <= MAX_DISK_MB:
            raise ValueError(f'run.disk must be an integer number of MB from 1 to {MAX_DISK_MB}')
        if run_mode not in CONDOR_MODES:
            raise ValueError('run.disk is only used in Condor mode')
        return disk
    if run_mode not in CONDOR_MODES:
        return None
    cards = config.get('cards', {})
    user_run = any(key in config for key in ('input_dir', 'input_dirs', 'input_files'))
    level = 'shower' if user_run or {'pythia', 'delphes'} & set(cards) else 'parton'
    nevents = run.get('nevents', 10000)
    return DISK_BASE_MB + -(-nevents * DISK_KB_PER_EVENT[level] // 1024)


def resolve_cores(config, run_mode):
    """Cores used by MadGraph in each job.

    Returns None (keep the image default), an
    integer (request that many CPUs and use them) or 'slot' (Condor only: use
    every CPU of the matched slot, read from the machine ad at match time).
    New Condor preparations default to 'slot': JUPITER slots are static, so a
    job owns its whole slot regardless of request_cpus. Gridpack event
    generation is single-core in MadGraph; there the cores parallelize the
    Pythia8 shower and any parallel gridruns (see resolve_gridruns).
    """
    run = config['run']
    if 'cores' in run:
        cores = run['cores']
    else:
        cores = 'slot' if run_mode in CONDOR_MODES else None
    if cores is None:
        return None
    if cores == 'slot':
        if run_mode not in CONDOR_MODES:
            raise ValueError("run.cores: slot is only available in Condor mode; use an integer locally")
    elif type(cores) is not int or not 1 <= cores <= MAX_CORES:
        raise ValueError(f"run.cores must be 'slot' or an integer from 1 to {MAX_CORES}")
    elif (cores > JUPITER_LOCAL_MAX_CORES and resolve_run_mode(run_mode) not in CONDOR_MODES
          and on_jupiter()):
        raise ValueError(f'run.cores: a local run on jupiter may use at most '
                         f'{JUPITER_LOCAL_MAX_CORES} cores (the login node is shared)')
    return cores


def resolve_gridruns(config):
    """Parallel gridrun processes per gridpack event job (default 1).

    The count is frozen in the plan because it determines the events of each
    job (each gridrun has its own seed); it therefore needs a fixed integer
    run.cores of at least that many CPUs rather than the matched slot size.
    """
    run = config['run']
    if 'gridruns' not in run:
        return 1
    value = run['gridruns']
    if type(value) is not int or not 1 <= value <= MAX_CORES:
        raise ValueError(f'run.gridruns must be an integer from 1 to {MAX_CORES}')
    if gridpack_mode(config) != 'run':
        raise ValueError('run.gridruns requires run.gridpack set to a gridpack file')
    cores = run.get('cores')
    if value > 1 and (type(cores) is not int or cores < value):
        raise ValueError(f'run.gridruns: {value} requires an integer run.cores of at least {value}')
    if value > run.get('nevents', 10_000):
        raise ValueError('run.gridruns cannot exceed run.nevents')
    return value


def core_options(cores):
    """MadGraph interface options for resolved cores (see resolve_cores).

    Multicore mode also covers one core: MadGraph cannot run loop-induced
    processes in single-core mode and switches to run_mode 2 itself.
    """
    if cores is None:
        return []
    return ['set run_mode 2', 'set nb_core ' + ('MGPD_NB_CORE' if cores == 'slot' else str(cores))]


def validate_gridpack(config, outputs):
    """Check the two-stage gridpack options; returns the gridpack file, if any."""
    run = config['run']
    stage = gridpack_mode(config)
    if stage is None:
        if 'gridpack' in outputs:
            raise ValueError('The gridpack output requires run.gridpack: create')
        return None
    if stage == 'create':
        if run.get('njobs', 1) != 1:
            raise ValueError('A gridpack is created by one job per sample: set run.njobs: 1')
        if 'gridpack' not in outputs or set(outputs) - set(GRIDPACK_OUTPUTS):
            raise ValueError('Gridpack creation outputs must include gridpack and may add log')
        cards = config.get('cards', {})
        # MadGraph 3.3/3.5 fail to write the gridpack when a MadSpin card is
        # present (decay_events runs before any events exist).
        if isinstance(cards, dict) and {'madspin', 'pythia', 'delphes'} & set(cards):
            raise ValueError('MadSpin/Pythia8/Delphes cards belong to the gridpack event-production stage')
        return None
    # Creation also runs locally (one job, e.g. on more cores than a slot);
    # event production splits into jobs and stays on Condor.
    if run.get('mode', 'local') not in CONDOR_MODES:
        raise ValueError('Gridpack event production (run.gridpack: FILE) is only supported in Condor mode; '
                         'gridpack creation (run.gridpack: create) also runs locally')
    value = run['gridpack']
    if not isinstance(value, str) or not value.strip().endswith(('.tar.gz', '.tgz')):
        raise ValueError("run.gridpack must be 'create' or the path of a gridpack .tar.gz file")
    if 'gridpack' in outputs:
        raise ValueError('Gridpack event production cannot return a gridpack output')
    cards = config.get('cards', {})
    if not isinstance(cards, dict):
        raise ValueError('cards must be a mapping')
    forbidden = [key for key in ('input_dir', 'input_dirs', 'input_files', 'process') if key in config]
    forbidden += [f'cards.{key}' for key in cards if key not in ('madspin', 'pythia', 'delphes')]
    if forbidden:
        raise ValueError('The gridpack fixes the process and the run/param cards; '
                         f'remove {", ".join(forbidden)} from the event-production configuration')
    options = config.get('options', {})
    if isinstance(options, dict) and set(options) - {'seed'}:
        raise ValueError('Gridpack event production only accepts options.seed')
    if any(x in outputs for x in ('root', 'lhco')) and 'delphes' not in cards:
        raise ValueError('ROOT/LHCO output requires a Delphes card')
    if 'delphes' in cards and 'pythia' not in cards:
        raise ValueError('A Delphes card requires a Pythia8 card')
    if 'hepmc' in outputs or 'hepmc0' in outputs:
        if 'pythia' not in cards:
            raise ValueError('HepMC output requires a Pythia8 card')
    return value


def validate_config(config, base_directory=None):
    """Validate inputs without creating directories or submitting work.

    Relative input paths retain the CLI's historical current-directory semantics.
    """
    if not isinstance(config, dict) or not isinstance(config.get('run'), dict):
        raise ValueError("Configuration must contain a 'run' mapping")

    run = config['run']

    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', str(run.get('name', ''))):
        raise ValueError('run.name must be a nonempty filesystem-safe name')

    for key in ('nevents', 'njobs'):
        value = run.get(key, 10000 if key == 'nevents' else 1)
        if type(value) is not int or value <= 0:
            raise ValueError(f'run.{key} must be a positive integer')

    modes = ('local', 'local-docker', 'local-apptainer', 'condor', 'jupiter')
    if run.get('mode', 'local') not in modes:
        raise ValueError(f'run.mode must be one of {modes}')

    outputs = run.get('outputs', ['lhe', 'lhco', 'log'])
    if not isinstance(outputs, list) or not outputs or any(
        x not in ('lhe', 'lhco', 'root', 'hepmc', 'hepmc0', 'log', 'all', 'gridpack') for x in outputs
    ):
        raise ValueError('run.outputs must be a nonempty list of supported outputs')

    options = config.get('options', {})
    if not isinstance(options, dict):
        raise ValueError('options must be a mapping')

    seed = options.get('seed')
    if not (seed is None or type(seed) is int and 0 <= seed <= MAX_SEED
            or isinstance(seed, str) and seed.strip().upper() == 'RANDOM'):
        raise ValueError(f'options.seed must be 0, RANDOM, or an integer from 1 to {MAX_SEED}')

    samples = len(config.get('input_dirs', {})) if 'input_dirs' in config else 1
    if isinstance(config.get('cards', {}).get('param'), dict):
        samples = len(config['cards']['param'])
    if not 1 <= samples * run.get('njobs', 1) <= MAX_SEED:
        raise ValueError(f'Production must contain between 1 and {MAX_SEED} jobs')
    reject_expert_options(config)
    gridpack = validate_gridpack(config, outputs)
    gridruns = resolve_gridruns(config)
    if samples * run.get('njobs', 1) * gridruns > MAX_SEED:
        raise ValueError(f'run.njobs times run.gridruns must not exceed {MAX_SEED} (one seed per gridrun)')
    resolve_cores(config, run.get('mode', 'local'))
    resolve_memory(config, run.get('mode', 'local'))
    resolve_disk(config, run.get('mode', 'local'))
    paths = []
    if gridpack is not None:
        paths.append(Path(gridpack))
        paths.extend(Path(card) for card in config.get('cards', {}).values())
    elif 'input_dirs' in config:
        if not isinstance(config['input_dirs'], dict) or not config['input_dirs']:
            raise ValueError('input_dirs must be a nonempty name-to-directory mapping')
        for name, directory in config['input_dirs'].items():
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', str(name)):
                raise ValueError('input_dirs names must be filesystem-safe')
            paths.append(Path(directory) / 'run.mg5')
    elif 'input_dir' in config:
        paths.append(Path(config['input_dir']) / 'run.mg5')
    elif 'input_files' in config:
        paths.extend(Path(x) for x in config['input_files'])
        if not any(x.name == 'run.mg5' for x in paths):
            raise ValueError('input_files must include run.mg5')
    else:
        cards = config.get('cards')
        if not isinstance(cards, dict) or 'run' not in cards:
            raise ValueError('cards.run is required')
        if 'proc' not in cards and not config.get('process'):
            raise ValueError('process or cards.proc is required')
        for card in cards.values():
            paths.extend(Path(x) for x in (card.values() if isinstance(card, dict) else [card]))
        if any(x in outputs for x in ('root', 'lhco')) and 'delphes' not in cards:
            raise ValueError('ROOT/LHCO output requires a Delphes card')

    for path in paths:
        if base_directory is not None and not path.is_absolute():
            path = Path(base_directory) / path
        if not path.is_file():
            raise ValueError(f'Input file does not exist: {path}')

    if gridpack is None:
        check_madgraph_commands(config, base_directory)

    return config


MG_COMMAND = re.compile(r'^\s*(output|launch)(?=\s|$)(?:\s+(\S+))?', re.IGNORECASE)


def _commands(text):
    """(line number, command, first argument, line) for output/launch commands."""
    for number, line in enumerate(text.splitlines(), 1):
        match = MG_COMMAND.match(line.split('#', 1)[0])
        if match:
            yield number, match[1].lower(), match[2], line.strip()


def check_madgraph_commands(config, base_directory=None):
    """Reject output/launch commands that duplicate or break the generated ones.

    The process block or proc card is wrapped with 'output RUN' and
    'launch RUN'; another output writes a second process directory (slow for
    loop-induced processes) and another launch runs a second generation.
    A complete run.mg5 must create exactly the RUN directory the workers read.
    """
    def resolve(path):
        path = Path(path)
        return Path(base_directory) / path if base_directory is not None and not path.is_absolute() else path

    if 'input_dirs' in config or 'input_dir' in config or 'input_files' in config:
        if 'input_dirs' in config:
            files = [resolve(directory) / 'run.mg5' for directory in config['input_dirs'].values()]
        elif 'input_dir' in config:
            files = [resolve(config['input_dir']) / 'run.mg5']
        else:
            files = [resolve(path) for path in config['input_files'] if Path(path).name == 'run.mg5']
        for path in files:
            commands = list(_commands(path.read_text()))
            outputs = [command for command in commands if command[1] == 'output']
            if len(outputs) != 1 or outputs[0][2] != 'RUN':
                found = '; '.join(f'line {number}: {line}' for number, _, _, line in outputs) or 'none'
                raise ValueError(f'{path} must contain exactly one "output RUN" command '
                                 f'(the workers read results from RUN); found {found}')
        return

    if 'proc' in config.get('cards', {}):
        source = resolve(config['cards']['proc'])
        text, name = source.read_text(), f'Process card {source}'
    else:
        text, name = str(config.get('process', '')), 'The process block'
    commands = list(_commands(text))
    if commands:
        found = '; '.join(f'line {number}: {line}' for number, _, _, line in commands)
        raise ValueError(f'{name} must not contain output/launch commands ({found}): mgpd adds '
                         '"output RUN" and "launch RUN" itself. Remove those lines.')


# MadGraph guesses the format of 'import NAME': without one of these words it is a model.
MODEL_IMPORT = re.compile(r'^\s*import\s+(?:model\s+)?(?!(?:model|model_v4|proc_v4|command|banner)(?:\s|$))(\S+)',
                          re.IGNORECASE)
MODEL_ADD = re.compile(r'^(\s*)add\s+model\s+([^\s-]\S*)(.*)$', re.IGNORECASE)
MODELNAME_OPTION = re.compile(r'(?:^|\s)--?modelname(?=\s|$)')
BUNDLED_PARAM_CARD = 'cards/param_card.dat'


def imported_model(text):
    """Model in use after the last 'import model' or 'add model', or 'sm' (MadGraph's default)."""
    model = 'sm'
    for line in write_added_models_locally(text)[0].splitlines():
        command = line.split('#', 1)[0].rstrip()
        imported, output = MODEL_IMPORT.match(command), None
        if MODEL_ADD.match(command):
            output = re.search(r'\s--output=(\S+)', command)
        if imported or output:
            model = (imported or output)[1]
    return model


def _split_restriction(model):
    """Split 'path/name-restriction', the last '-' of the name, as MadGraph does."""
    head, slash, name = model.rstrip('/').rpartition('/')
    name, dash, restriction = name.rpartition('-') if '-' in name else (name, '', '')
    return head + slash + name, restriction


def write_added_models_locally(text):
    """Make 'add model' write to the job directory; return (text, changes).

    'add model X' merges X into the current model and writes the result in
    MadGraph's models directory, which is read-only in the images. With
    --output it can write elsewhere, but it then drops the restriction of the
    current model, so the merged model is imported again with it. This gives the
    same model as the original command in a writable MadGraph. Lines with an
    explicit --output are the user's choice and stay as they are.
    """
    model, options = 'sm', ''
    lines, changes = [], []
    for line in str(text).splitlines():
        command = line.split('#', 1)[0].rstrip()
        imported, added = MODEL_IMPORT.match(command), MODEL_ADD.match(command)
        if imported:
            model = imported[1]
            options = ' --modelname' if MODELNAME_OPTION.search(command) else ''
        elif added and ';' not in command and '--fock_states_only' not in command:
            output = re.search(r'\s--output=(\S+)', command)
            if output:
                model = output[1]
            elif not model.startswith('-'):  # not 'import model --last'
                base, restriction = _split_restriction(model)
                merged = f'./{Path(base).name}__{Path(added[2]).name}'
                model = f'{merged}-{restriction}' if restriction else merged
                new = [f'{command} --output={merged}', f'{added[1]}import model {model}{options}']
                lines += new
                changes.append((command.strip(), [x.strip() for x in new]))
                continue
        lines.append(line)
    return ('\n'.join(lines) + '\n' if changes else str(text)), changes


def lost_restrictions(text):
    """'add model' lines whose --output drops a restriction that is not imported again."""
    model, pending, lost = 'sm', None, []
    for line in str(text).splitlines():
        command = line.split('#', 1)[0].rstrip()
        imported, added = MODEL_IMPORT.match(command), MODEL_ADD.match(command)
        if imported:
            model, pending = imported[1], None
        elif added and '--fock_states_only' not in command:
            output = re.search(r'\s--output=(\S+)', command)
            restriction = _split_restriction(model)[1]
            if output:
                if restriction:
                    pending = (command.strip(), restriction, f'import model {output[1]}-{restriction}')
                model = output[1]
        elif pending and re.match(r'\s*(generate|add\s+process)\s', command, re.IGNORECASE):
            lost.append(pending)
            pending = None
    return lost


def uses_bundled_param_card_model(model):
    """The bundled param card is MadGraph's sm restrict_default card.

    MadGraph rejects it for other sm restrictions with different blocks (for
    example sm-full) and, for other models, fills missing parameters with
    model defaults or fails. Only plain sm is known to match it.
    """
    return model == 'sm'


def is_bundled_param_card(path):
    try:
        return Path(path).read_bytes() == _resource(BUNDLED_PARAM_CARD).read_bytes()
    except OSError:
        return False


def config_warnings(config, base_directory=None):
    """Non-blocking problems MadGraph would only report after submission.

    Currently: the process imports a model other than sm while cards.param is
    the bundled sm card, or 'add model --output' drops the restriction of the
    model. Complete input directories/files are not inspected.
    """
    if any(key in config for key in ('input_dirs', 'input_dir', 'input_files')):
        return []
    cards = config.get('cards')
    if not isinstance(cards, dict):
        return []

    def resolve(path):
        path = Path(path)
        return Path(base_directory) / path if base_directory is not None and not path.is_absolute() else path

    if 'proc' in cards:
        try:
            text = resolve(cards['proc']).read_text()
        except OSError:
            return []
    else:
        text = config.get('process', '')
    warnings = [f'"{command}" drops the restriction {restriction} of the model. Add "{fix}" after it to keep it.'
                for command, restriction, fix in lost_restrictions(text)]
    model = imported_model(text)
    if 'param' not in cards or uses_bundled_param_card_model(model):
        return warnings
    param = cards['param']
    entries = param.items() if isinstance(param, dict) else [(None, param)]
    for sample, card in entries:
        if is_bundled_param_card(resolve(card)):
            key = 'cards.param' if sample is None else f'cards.param.{sample}'
            warnings.append(f'The process imports model {model}, but {key} ({card}) is the bundled sm '
                            'param card. MadGraph will reject it or fill missing parameters with model '
                            f'defaults. Remove {key} to use the default card of {model}, or provide a '
                            f'param card for {model}.')
    return warnings


def load_config(config_file, run_mode=None):
    """Load and validate YAML. Relative inputs retain current-directory semantics."""
    with open(config_file) as source:
        config = yaml.safe_load(source)
    if run_mode is not None and isinstance(config, dict) and isinstance(config.get('run'), dict):
        config['run']['mode'] = run_mode
    return validate_config(config)


def resolve_container_image(config_run, run_mode):
    """Resolve a configured image without modifying the caller's configuration."""

    reference = config_run.get('image')
    if run_mode == 'local-docker':
        return docker_reference(reference or DEFAULT_VERSION)
    if run_mode in ('condor', 'jupiter', 'local-apptainer'):
        return apptainer_reference(reference or DEFAULT_VERSION)
    raise ValueError(f'Unsupported execution mode: {run_mode}')
