"""Explicit create/prepare/execute/validate/recover/merge CLI commands."""
import argparse
from contextlib import nullcontext, redirect_stdout
import json
import os
from pathlib import Path
import subprocess
import sys
import shlex
import tarfile
import yaml

from ._version import __version__
from .projects import copy_project, create_project, load_project_config, prepare_project, project_config_path
from .execution import execute_production, load_prepared_production
from .condor import production_status
from .results import validate_production
from .recovery import plan_recovery, prepare_recovery
from .merge import merge_outputs
from .production_merging import merge_production
from .config import config_warnings, resolve_run_mode
from .images import list_sif_images, list_docker_images
from .analysis import plan_analysis, run_analysis, render_analysis, analysis_example, create_analysis_config, DEFAULT_CHUNK_SIZE

RUN_MODES = ['local', 'local-docker', 'local-apptainer', 'condor', 'jupiter']

BOLD, RESET = "\033[1m", "\033[0m"
UNDERLINE, NO_UNDERLINE = "\033[4m", "\033[24m"
# leading symbol of a status line (format.ICONS["cli"]) -> color
COLOR_OK = "\033[32m"
COLOR_WARN = "\033[33m"
COLOR_ERROR = "\033[31m"


def _style(text, *codes):
    """Apply terminal styles, only when a person reads the output."""
    if not sys.stdout.isatty() or os.environ.get('NO_COLOR'):
        return text
    return ''.join(codes) + text + RESET


def print_images(entries, show_path=False):
    """List recommended images first, then all the others."""
    if not entries:
        print('No images found')
        return

    def label(path):
        path = Path(path)
        return str(path) if show_path else path.name[:-len('.sif')] if path.suffix == '.sif' else path.name

    rows = []
    for entry in entries:
        if 'target' in entry:  # SIF file; Docker entries have a digest instead
            rows.append((entry, label(entry['reference']), label(entry['target'])))
        else:
            rows.append((entry, entry['reference'], entry.get('digest')))

    recommended = [row for row in rows if row[0]['recommended']]
    others = [row for row in rows if not row[0]['recommended']]
    if recommended:
        print(_style('Recommended:', COLOR_OK, UNDERLINE))
        width = max(len(name) for _, name, _ in recommended)
        for entry, name, target in recommended:
            available = entry.get('available', True)
            print(_style(name, COLOR_OK if available else COLOR_ERROR) + ' ' * (width - len(name))
                  + (f' -> {target}' if target else '') + ('' if available else ' [missing target]'))
    if others:
        if recommended:
            print()
        print(_style('Other images:' if recommended else 'Images:', UNDERLINE))
        for entry, name, _ in others:
            print(name + ('' if entry.get('available', True) else ' [missing target]'))


def describe_stage(stage):
    """One-line estimated stage for text status output."""
    if stage['stage'] == 'unknown':
        return 'stage unknown: ' + (stage.get('error') or stage.get('reason') or 'no signal')
    text = 'stage: ' + stage['stage'] + (' finished' if stage.get('step_finished') else '')
    progress = stage.get('progress')
    if progress:
        text += (f", jobs {progress['completed']} done/{progress['running']} running/"
                 f"{progress['idle']} idle [{progress['time']}]")
    return text + ', estimated'

PROJECT_TEMPLATES = {
    'proc': 'Inline single process',
    # 'dir': 'Input directory with cards, process and run.mg5',
    # 'dirs': 'Multiple input directories',
    # 'files': 'Explicit list of files',
    # 'scan': 'Same process with different parameters defined from different param cards'
}

PROJECT_LEVELS = {
    'parton': 'Parton level (only Madgraph)',
    'particle': 'Particle level (Madgraph+Pythia)',
    'detector': 'Detector level (Madgraph+Pythia+Delphes)',
}

def _parser():
    parser = argparse.ArgumentParser(prog='mgpd', description='Create, prepare, execute and merge simulation projects')

    parser.add_argument('-v', '--version', action='version', version=f'%(prog)s {__version__}')
    commands = parser.add_subparsers(dest='command', required=True)

    completion = commands.add_parser('completion', help=argparse.SUPPRESS)
    completion.add_argument('shell', choices=('bash', 'zsh'))

    images = commands.add_parser('images', aliases=['img'], help='List installed images or published Docker Hub tags')
    images.add_argument('--backend', choices=('local-apptainer', 'local-docker'))
    images.add_argument('--directory', type=Path, default=Path('/opt/images'), help='SIF directory')
    images.add_argument('--repository', default='franaln/mg-pythia-delphes')
    images.add_argument('--remote', action='store_true', help='Query published Docker Hub tags instead of local images')
    images.add_argument('--json', action='store_true', dest='json_output')
    images.add_argument('--path', action='store_true', help='Show the full path of each SIF image instead of its name')


    # Create project
    create = commands.add_parser('create', help='Create project with editable YAML/cards from a template or another project')
    create.add_argument('directory', nargs='?', help='New project directory')
    create.add_argument('--template', choices=sorted(PROJECT_TEMPLATES))
    create.add_argument('--list-templates', action='store_true')
    create.add_argument('--name', help='Sample name; starter defaults to directory name, copy preserves source name')
    create.add_argument('--level', choices=PROJECT_LEVELS, help='Parton uses only Madgraph, Particle includes showering and hadronization by Pythia, and detector reconstruction with Delphes')
    create.add_argument('--mode', choices=RUN_MODES, help='Run mode')
    create.add_argument('--image', help='Docker/Apptainer image to use')
    create.add_argument('--process', help='Inline MadGraph command block; replaces the starter/copied process')
    create.add_argument('--nevents', type=int, help='Events per job')
    create.add_argument('--njobs', type=int, help='Number of jobs')
    create.add_argument('--seed', type=int, help='Fixed starting seed; starter defaults to RANDOM, copy preserves source seed')
    create.add_argument('--copy', help='Copy from another project directory with new parameters')

    # Prepare and execute production
    for name, help_text in [('prepare', 'Prepare a project for a production'),
                            ('run', 'Prepare a project and execute/submit its production')]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument('project', help='Project directory or YAML configuration file')
        command.add_argument('-o', '--output', help='Default: production/ beside the YAML')
        command.add_argument('--base-directory', help='Input path base; default: directory containing the YAML')
        command.add_argument('--mode', dest='run_mode', choices=RUN_MODES)
        command.add_argument('-f', '--force', action='store_true', help='Replace unexecuted preparation only; never reset attempts')

    execute = commands.add_parser('execute', help='Execute/submit an existing prepared production once')
    execute.add_argument('directory')

    # Check production status
    status = commands.add_parser('status', aliases=['st'], help='Read execution state from local records or Condor')
    status.add_argument('directory')
    status.add_argument('--json', action='store_true', dest='json_output')
    status.add_argument('--stages', action='store_true',
                        help='Estimate the stage of running Condor jobs from the end of their stdout (condor_tail)')

    # Validate project configuration
    config = commands.add_parser('validate-config', help='Check a project YAML and its input files without writing')
    config.add_argument('directory', help='Project directory or YAML file')
    config.add_argument('--mode', dest='run_mode', choices=RUN_MODES)
    config.add_argument('--base-directory', help='Input path base; default: directory containing the YAML')
    config.add_argument('--json', action='store_true', dest='json_output')

    # Validate production results
    results = commands.add_parser('validate-results', help='Check completed outputs and summarize samples')
    results.add_argument('directory')
    results.add_argument('--json', action='store_true', dest='json_output')

    # Prepare production recovery
    recover = commands.add_parser('recover', help='Plan recovery or prepare selected jobs in a new production; never execute')
    recover.add_argument('directory')
    recover.add_argument('--plan', action='store_true', help='Only report eligibility; never reserve or copy jobs')
    recover.add_argument('-o', '--output', help='New child directory; required unless --plan is used')
    recover.add_argument('--job-id', action='append', help='Select an eligible job; repeat as needed (default: all eligible jobs)')
    recover.add_argument('--json', action='store_true', dest='json_output')

    # Merge production outputs
    merge = commands.add_parser('merge', help='Merge validated outputs across original/recovery attempts')
    merge.add_argument('inputs', nargs='+', help='One production directory, or explicit job output archives (.tar.gz)')
    merge.add_argument('-o', '--output', help='New output; default for a production: DIRECTORY/merged')
    merge.add_argument('--sample', action='append', help='Select a production sample; repeat as needed')
    merge.add_argument('--formats', nargs='+', choices=['lhe', 'root', 'lhco'], help='Validate and merge only these production output formats')
    merge.add_argument('--allow-partial', action='store_true', help='Explicitly permit omitted invalid/missing jobs')
    merge.add_argument('--event-count', choices=['exact', 'nonempty', 'ignore'], default='exact')
    merge.add_argument('--allow-nonpositive-cross-section', action='store_true')
    merge.add_argument('--skip-seed-check', action='store_true')
    merge.add_argument('-e', '--extract-lhe', action='store_true')
    merge.add_argument('-k', '--keep-all', action='store_true', help='Retain extracted inputs under all/')
    merge.add_argument('--backend', choices=['local-docker', 'local-apptainer'], help='Default: Apptainer on jupiter, Docker elsewhere')
    merge.add_argument('--image', help='Override the container image/reference')

    # Analyze production
    create_analysis = commands.add_parser('create-analysis', help='Copy an editable starter analysis YAML')
    create_analysis.add_argument('file', nargs='?', default='analysis.yml', help='New YAML file (default: analysis.yml)')
    create_analysis.add_argument('--format', choices=('root', 'lhe', 'lhco'), default='root', help='Starter input format (default: root)')

    analyze = commands.add_parser('analyze', aliases=['ana', 'analyse'], help='Analyze LHE, Delphes ROOT or LHCO files/managed merges')
    analyze.add_argument('inputs', nargs='*', help='Explicit files or one managed merge/production directory')
    analyze.add_argument('-c', '--config', help='Analysis YAML (not generation YAML)')
    analyze.add_argument('--plots', action='store_true', help='Generate PNG/PDF plots alongside numerical results')
    analyze.add_argument('--export-root', action='store_true', help='Export weighted TH1D histograms with variances and flow bins')
    analyze.add_argument('--from-results', help='Regenerate CSV/plots from a saved analysis directory, without reading events')
    analyze.add_argument('--example', choices=('dileptons-lhe', 'dileptons-root', 'dileptons-lhco'), help='Print an editable packaged analysis YAML')
    analyze.add_argument('--format', choices=('lhe', 'root', 'lhco'))
    analyze.add_argument('--sample', help='Select a managed sample, or label explicit files')
    analyze.add_argument('-o', '--output', help='New output directory; required unless --validate-only')
    analyze.add_argument('--validate-only', action='store_true', help='Print the validated plan without processing events or writing files')
    analyze.add_argument('--max-events', type=int, help='Process at most this many events across all inputs')
    analyze.add_argument('--chunk-size', type=int)

    simple = analyze.add_argument_group('ATLAS SimpleAnalysis backend (Delphes ROOT; replaces --config)')
    simple.add_argument('--simple-analysis', metavar='NAMES', help='Comma-separated SimpleAnalysis analyses to run on converted Delphes ROOT')
    simple.add_argument('--to-slim', action='store_true', help='Only convert Delphes ROOT to a SimpleAnalysis slim ntuple')
    simple.add_argument('--slim', action='store_true', help='Inputs are existing slim ntuples; skip conversion')
    simple.add_argument('--sa-list', action='store_true', help='List the analyses available in --sa-image and exit')
    simple.add_argument('--sa-image', help='SimpleAnalysis image: SIF path (Apptainer) or Docker reference; required to run or list')
    simple.add_argument('--image', help='mg-pythia-delphes image used for conversion (default: as for merge)')
    simple.add_argument('--backend', choices=['local-apptainer', 'local-docker'], help='Container backend (default: Apptainer on jupiter, Docker elsewhere)')
    simple.add_argument('--met', choices=['muon-corrected', 'delphes'], help='MET convention for conversion: subtract muons (calorimeter-only MET, default for the packaged ATLAS card) or keep Delphes MissingET; required for other production cards')

    return parser


def parse_args(argv=None):

    parser = _parser()
    args = parser.parse_args(argv)
    if args.command in ('ana', 'analyse'):
        args.command = 'analyze'
    if args.command == 'img':
        args.command = 'images'
    if args.command == 'st':
        args.command = 'status'

    simple_mode = args.command == 'analyze' and (args.simple_analysis or args.to_slim or args.slim or args.sa_list)
    if args.command == 'analyze' and not simple_mode:
        if (args.sa_image or args.image or args.backend or args.met):
            parser.error('--sa-image/--image/--backend/--met need --simple-analysis, --to-slim, --slim or --sa-list')
    if simple_mode:
        if args.config or args.example or args.from_results or args.plots or args.export_root or args.chunk_size is not None:
            parser.error('SimpleAnalysis options cannot be combined with --config/--example/--from-results/--plots/--export-root/--chunk-size')
        if args.format not in (None, 'root'):
            parser.error('SimpleAnalysis works on ROOT inputs only')
        if args.sa_list:
            if args.inputs or args.simple_analysis or args.to_slim or args.slim or args.output or args.validate_only or args.sample or args.max_events is not None:
                parser.error('--sa-list only accepts --sa-image and --backend')
            if not args.sa_image:
                parser.error('--sa-list requires --sa-image')
        else:
            if args.to_slim and (args.simple_analysis or args.slim):
                parser.error('--to-slim converts only; it cannot be combined with --simple-analysis or --slim')
            if args.slim and not args.simple_analysis:
                parser.error('--slim requires --simple-analysis')
            if args.slim and (args.image or args.met):
                parser.error('--image/--met apply to conversion, not --slim inputs')
            if args.simple_analysis and not args.sa_image:
                parser.error('--simple-analysis requires --sa-image')
            if not args.inputs:
                parser.error('SimpleAnalysis requires input files or one managed merge/production directory')
            if not args.validate_only and not args.output:
                parser.error('analyze requires --output, or use --validate-only')
            if args.validate_only and args.output:
                parser.error('analyze --validate-only does not accept --output')
    elif args.command == 'analyze':
        if args.example or args.from_results:
            incompatible = (args.inputs or args.config or args.format or args.sample or args.validate_only
                            or args.max_events is not None or args.chunk_size is not None)
            if incompatible or args.example and (args.output or args.from_results or args.plots or args.export_root):
                parser.error('analyze --example/--from-results cannot be combined with event-analysis options')
            if args.from_results and not args.output:
                parser.error('analyze --from-results requires a new --output')
        else:
            if not args.inputs or not args.config:
                parser.error('analyze requires input files and --config')
            if not args.validate_only and not args.output:
                parser.error('analyze requires --output, or use --validate-only')
            if args.validate_only and (args.plots or args.export_root):
                parser.error('analyze --plots/--export-root require execution, not --validate-only')
            if args.validate_only and args.output:
                parser.error('analyze --validate-only does not accept --output')

    if args.command == 'create':
        if args.list_templates and args.copy:
            parser.error('--list-templates cannot be combined with --copy')
        if args.list_templates and args.directory:
            parser.error('--list-templates cannot be combined with a destination')
        if not args.list_templates and not args.directory:
            parser.error('create requires a new directory or --list-templates')
        if args.template is not None and args.copy is not None:
            parser.error('--copy cannot be combined with a template')

    if args.command == 'recover':
        if args.plan and (args.output or args.job_id):
            parser.error('recover --plan cannot reserve output or select jobs')
        if not args.plan and not args.output:
            parser.error('recover requires --output, or use --plan for read-only eligibility')

    return parser, args


def _print_results(report):

    print(f"Outputs: {report['state']} (recorded execution: {report['recorded_state']})")

    for job in report['jobs']:
        print(f"  {job['job_id']}: {job['state']} (execution: {job['execution_state']})")
        if job.get('error'):
            print(f"    {job['error']}")
        for kind, entry in job['outputs'].items():
            if entry.get('error'):
                print(f"    {kind}: {entry['error']}")

    for sample, summary in report['samples'].items():
        print(f"  {sample}: {summary['counts']}; validated LHE events={summary['validated_lhe_events']}, "
              f"Delphes events={summary['validated_delphes_events']}")

    for error in report['metadata_errors']:
        print(f'Metadata error: {error}', file=sys.stderr)


def main(argv=None):

    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        _parser().print_help()
        return 0

    parser, args = parse_args(arguments)
    try:

        if args.command == 'create-analysis':
            path = create_analysis_config(args.file, format=args.format)
            print(f'Created analysis configuration: {path}')
            print(f'Edit it, then run: mgpd analyse INPUT --config {shlex.quote(path)} -o analysis-results')
            return 0

        if args.command == 'analyze' and (args.simple_analysis or args.to_slim or args.slim or args.sa_list):
            from .analysis import simple_analysis as sa
            if args.sa_list:
                catalog = sa.list_simple_analyses(args.sa_image, backend=args.backend)
                print('\n'.join(catalog['analyses']))
                return 0
            plan = sa.plan_simple_analysis(args.inputs, args.simple_analysis, slim_input=args.slim, sample=args.sample,
                                           max_events=args.max_events, met=args.met,
                                           backend=args.backend, image=args.image, sa_image=args.sa_image)
            if args.validate_only:
                print(json.dumps(plan, indent=2, allow_nan=False))
                return 0
            report = sa.run_simple_analysis(plan, args.output)
            for warning in report['warnings']:
                print(f'Warning: {warning}', file=sys.stderr)
            if 'conversion' in report:
                summary = report['conversion']
                print(f"Converted {summary['entries']} events (sumw={summary['sumw']:.6g}) to {report['output']}/slim/ntuple.root")
            for name, value in report.get('results', {}).items():
                print(f"{name}: {value['all']['events']} events; {len(value['regions'])} regions")
            print(f"SimpleAnalysis output: {report['output']} (raw weights; see simple-analysis-report.json)")
            return 0

        if args.command == 'analyze':
            if args.example:
                print(analysis_example(args.example), end='')
                return 0
            if args.from_results:
                report = render_analysis(args.from_results, args.output,
                                         plots=args.plots or not args.export_root, export_root=args.export_root)
                print(f"Analysis artifacts regenerated: {report['output']} (no events reread)")
                return 0
            plan = plan_analysis(args.inputs, args.config, format=args.format, sample=args.sample,
                                 max_events=args.max_events, chunk_size=args.chunk_size if args.chunk_size is not None else DEFAULT_CHUNK_SIZE)
            if args.validate_only:
                print(json.dumps(plan, indent=2, allow_nan=False))
            else:
                report = run_analysis(plan, args.output, plots=args.plots, export_root=args.export_root)
                print(f"Analysis completed: {report['output']} ({report['events_processed']} events; {report['normalization']} normalization)")
            return 0

        if args.command == 'completion':
            from .completion import shell_completion
            print(shell_completion(parser, args.shell), end='')
            return 0

        if args.command == 'images':

            backend = args.backend or ('local-docker' if args.remote else resolve_run_mode('local'))
            if args.remote and backend != 'local-docker':
                raise ValueError('--remote requires the Docker backend')
            entries = (list_sif_images(args.directory) if backend == 'local-apptainer' else
                       list_docker_images(args.repository, remote=args.remote))
            if args.json_output:
                print(json.dumps({'backend': backend, 'remote': args.remote, 'images': entries}, indent=2))
            else:
                print_images(entries, show_path=args.path)
            return 0

        if args.command == 'create':
            if args.list_templates:
                for template_name, template_description in PROJECT_TEMPLATES.items():
                    print(f"{template_name}: {template_description}")
                return 0

            options = {key: getattr(args, key) for key in
                       ('name', 'level', 'mode', 'image', 'nevents', 'njobs', 'seed', 'process')
                       if getattr(args, key) is not None}
            if args.copy is not None:
                project = copy_project(args.copy, args.directory, **options)
            else:
                project = create_project(args.directory, template=args.template or 'proc', **options)

            print(f"Created {project['template']} project: {project['directory']}")
            for note in project.get('notes', []):
                print(f'Note: {note}')
            print(f"Edit {project['config_path']} and cards/ before running.")

            return 0

        if args.command == 'validate-config':
            config = load_project_config(args.directory, args.run_mode, args.base_directory)
            warnings = config_warnings(config)
            if args.json_output:
                print(json.dumps({'valid': True, 'errors': [], 'warnings': warnings,
                                  'config_path': str(project_config_path(args.directory)),
                                  'mode': config['run'].get('mode', 'local')}, indent=2))
            else:
                for warning in warnings:
                    print(f'Warning: {warning}', file=sys.stderr)
                print('Configuration is valid' + (f' ({len(warnings)} warning(s))' if warnings else ''))

            return 0

        if args.command in ('prepare', 'run'):
            for warning in config_warnings(load_project_config(args.project, args.run_mode, args.base_directory)):
                print(f'Warning: {warning}', file=sys.stderr)
            production = prepare_project(args.project, args.output, mode=args.run_mode, force=args.force,
                                         base_directory=args.base_directory)
            print(f'Production prepared: {production.output_dir}')
            if args.command == 'run':
                execute_production(production)

            return 0

        if args.command == 'execute':
            execute_production(load_prepared_production(args.directory))
            return 0

        if args.command == 'status':
            status = production_status(args.directory, stages=args.stages)
            if args.json_output:
                print(json.dumps(status, indent=2, sort_keys=True))
            else:
                print(f"Production: {status['state']} (recorded: {status['recorded_state']})")
                for job in status['jobs']:
                    print(f"  {job['job_id']} [{job['scheduler_id'] or '-'}]: {job['state']}"
                          + (f" — {job['HoldReason']}" if job.get('HoldReason') else '')
                          + (f" ({describe_stage(job['stage'])})" if 'stage' in job else ''))
                    for line in job.get('stage', {}).get('error_lines', []):
                        print(f'      error in log: {line}')
                if status.get('note'):
                    print(status['note'])
                if 'stages' in status:
                    print(f"Stages: {status['stages']['note']}")
                for error in status['query_errors']:
                    print(f"Query error ({error['command']}): {error['error']}", file=sys.stderr)
            return int(bool(status['query_errors']))

        if args.command == 'validate-results':
            report = validate_production(args.directory)
            if args.json_output:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                _print_results(report)
            return int(report['state'] != 'valid')

        if args.command == 'recover':
            if args.plan:
                plan = plan_recovery(args.directory)
                if args.json_output:
                    print(json.dumps(plan, indent=2, sort_keys=True))
                else:
                    for job in plan['jobs']:
                        print(f"{job['job_id']}: {job['state']} — {job['reason']}")
                return int(bool(plan['query_errors']))
            with redirect_stdout(sys.stderr) if args.json_output else nullcontext():
                child = prepare_recovery(args.directory, args.output, job_ids=args.job_id)
            if args.json_output:
                print(json.dumps({'directory': child.output_dir, 'production_id': child.manifest['production_id'],
                                  'state': child.manifest['state'], 'jobs': child.manifest['jobs']}, indent=2))
            else:
                print(f'Recovery prepared: {child.output_dir}; review and use mgpd execute to launch')
            return 0

        if args.command == 'merge':

            try:
                if len(args.inputs) == 1 and Path(args.inputs[0]).is_dir():
                    result = merge_production(args.inputs[0], args.output, samples=args.sample,
                                              allow_partial=args.allow_partial, formats=args.formats, backend=args.backend, image=args.image,
                                              extract_lhe=args.extract_lhe, keep_all=args.keep_all,
                                              event_count=args.event_count,
                                              require_positive_cross_section=not args.allow_nonpositive_cross_section,
                                              check_seed=not args.skip_seed_check)
                else:
                    if not args.output:
                        parser.error('Explicit archive merging requires --output')
                    if args.sample or args.allow_partial or args.formats or args.event_count != 'exact' or args.allow_nonpositive_cross_section or args.skip_seed_check:
                        parser.error('Sample selection, partial merging and validation policies require a production directory')

                    result = merge_outputs(args.inputs, args.output, backend=args.backend, image=args.image,
                                   extract_lhe=args.extract_lhe, keep_all=args.keep_all)
            except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
                print(f'Error: {exc}', file=sys.stderr)
                return 1

            print(f'Merged outputs: {result}')
            return 0


    except (OSError, ValueError, TypeError, yaml.YAMLError, subprocess.CalledProcessError) as exc:
        if args.command == 'validate-config' and args.json_output:
            print(json.dumps({'valid': False, 'config_path': args.directory, 'errors': [str(exc)], 'warnings': []}, indent=2))
        else:
            print(f'Error: {exc}', file=sys.stderr)
        return 1

    return 0
