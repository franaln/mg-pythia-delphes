"""Estimate the current stage of a running Condor job from the tail of its stdout.

The scheduler state stays authoritative: a stage is an estimate from the last
bytes of the job's standard output (``condor_tail``), reported separately. The
markers below were taken from real job stdout of the mgpd worker with the
mg-pythia-delphes 3.3.2 and 3.5.6 images (standard, MadSpin, multicore and
gridpack runs). They are anchored to whole lines, so the MadGraph switch menu
("type 'shower=Pythia8' at the prompt") or echoed cards do not match.
"""
import re
import subprocess

STAGES = ('preparation', 'madgraph_setup', 'survey', 'event_generation', 'gridpack_creation',
          'madspin', 'pythia8', 'delphes', 'outputs', 'finished')

# (stage, kind, pattern). Kind 'start' enters a stage, 'done' ends it.
SIGNALS = [
    ('preparation', 'start', r'>>> Running run_mgpd_(condor|local)\.sh.*'),
    ('preparation', 'start', r'> Preparing input files'),
    ('madgraph_setup', 'start', r'> Runn+ing MG\+Pythia\+Delphes'),
    ('madgraph_setup', 'start', r'output RUN'),
    ('madgraph_setup', 'start', r'launch RUN'),
    ('madgraph_setup', 'start', r'generate_events \S+'),
    ('survey', 'start', r'survey\s+\S+.*'),
    ('survey', 'start', r'INFO: Running Survey'),
    ('survey', 'done', r'INFO: End survey'),
    ('event_generation', 'start', r'refine \d+.*'),
    ('event_generation', 'start', r'INFO: Refine results to .*'),
    ('event_generation', 'start', r'INFO: Generating [\d.]+ unweighted events\.'),
    ('event_generation', 'start', r'generate \d+ events'),  # gridrun
    ('event_generation', 'start', r'INFO: Running \d+ parallel gridruns of \d+ events in total'),
    ('event_generation', 'done', r'INFO: End Parton'),
    ('gridpack_creation', 'start', r'create_gridpack'),
    ('gridpack_creation', 'start', r'INFO: Creating gridpack'),
    ('gridpack_creation', 'done', r'INFO: gridpack created'),
    ('madspin', 'start', r'INFO: Running MadSpin'),
    ('madspin', 'done', r'INFO: MadSpin Done'),
    ('pythia8', 'start', r'INFO: Running Pythia8\b.*'),
    ('pythia8', 'start', r'Splitting \.lhe event file for PY8 parallelization.*'),
    ('pythia8', 'done', r'INFO: Pythia8 shower finished.*'),
    ('delphes', 'start', r'INFO: Running Delphes'),
    ('delphes', 'done', r'INFO: delphes done'),
    ('outputs', 'start', r'Finished running MG\+Pythia\+Delphes.*'),
    ('outputs', 'start', r'> Preparing outputs'),
    ('outputs', 'start', r'> Creating lhco output'),
    ('finished', 'start', r'Finished OK.*'),
]
SIGNALS = [(stage, kind, re.compile(pattern + r'\s*$')) for stage, kind, pattern in SIGNALS]

# Progress lines refine an estimate but do not identify a stage by themselves.
MADGRAPH_JOBS = re.compile(r'INFO:\s+Idle:\s*(\d+),\s*Running:\s*(\d+),\s*Completed:\s*(\d+)\s*\[\s*(.*?)\s*\]\s*$')
PYTHIA8_JOBS = re.compile(r'Pythia8 shower jobs:\s*(\d+) Idle,\s*(\d+) Running,\s*(\d+) Done\s*\[\s*(.*?)\s*\]\s*$')
PROGRESS = {'survey': MADGRAPH_JOBS, 'event_generation': MADGRAPH_JOBS,
            'gridpack_creation': MADGRAPH_JOBS, 'pythia8': PYTHIA8_JOBS}
ERROR = re.compile(r'(ERROR\b|Error detected in|Command ".*" interrupted with error)')
ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')

MAX_LINE = 300
MAX_ERRORS = 3


def detect_stage(text, truncated=False):
    """Latest unambiguous stage signal in log order; 'unknown' without one.

    ``truncated`` drops the first line, which may start mid-line when the text
    is the tail of a longer output.
    """
    lines = [ANSI.sub('', line).strip() for line in str(text).splitlines()]
    if truncated and lines:
        lines = lines[1:]
    stage = signal = kind = progress = None
    errors = []
    for line in lines:
        for name, signal_kind, pattern in SIGNALS:
            if pattern.match(line):
                stage, signal, kind, progress = name, line, signal_kind, None
                break
        else:
            for matcher in (MADGRAPH_JOBS, PYTHIA8_JOBS):
                match = matcher.match(line)
                if match:
                    if stage is not None and PROGRESS.get(stage) is matcher:
                        progress = {'idle': int(match[1]), 'running': int(match[2]),
                                    'completed': int(match[3]), 'time': match[4][:40], 'line': line[:MAX_LINE]}
                    break
            else:
                if ERROR.match(line):
                    errors = (errors + [line[:MAX_LINE]])[-MAX_ERRORS:]
    result = {'stage': stage or 'unknown', 'estimated': True,
              'signal': signal[:MAX_LINE] if signal else None,
              'step_finished': kind == 'done' if stage else None,
              'progress': progress, 'error_lines': errors, 'lines_scanned': len(lines)}
    if stage is None:
        result['reason'] = 'No stage signal in the inspected output' if lines else 'No output available'
    return result


def tail_job_output(scheduler_id, maxbytes=16384, timeout=10):
    """Last bytes of a running job's stdout; raises ValueError when unavailable."""
    if not re.fullmatch(r'\d+\.\d+', str(scheduler_id)):
        raise ValueError(f'Invalid scheduler ID: {scheduler_id}')
    try:
        response = subprocess.run(['condor_tail', '-maxbytes', str(int(maxbytes)), scheduler_id],
                                  capture_output=True, text=True, errors='replace', timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f'condor_tail failed: {exc}') from None
    if response.returncode != 0:
        detail = (response.stderr or response.stdout).strip()[:MAX_LINE] or f'exit status {response.returncode}'
        raise ValueError(f'condor_tail failed: {detail}')
    return response.stdout


def job_stage(scheduler_id, maxbytes=16384, timeout=10):
    """Stage estimate for one running job; tail failures yield 'unknown' with the error."""
    try:
        text = tail_job_output(scheduler_id, maxbytes, timeout)
    except ValueError as exc:
        return {'stage': 'unknown', 'estimated': True, 'signal': None, 'step_finished': None,
                'progress': None, 'error_lines': [], 'lines_scanned': 0, 'error': str(exc)}
    size = len(text.encode(errors='replace'))
    result = detect_stage(text, truncated=size >= maxbytes)
    result['bytes'] = size
    return result
