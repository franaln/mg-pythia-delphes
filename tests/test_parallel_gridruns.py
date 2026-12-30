"""Parallel gridruns per gridpack event job (run.gridruns), without physics software.

The fake gridrun writes LHE files in the layout of real MadGraph 3.5.6 gridpack
output (run card with iseed/event_norm, MGGenerationInfo, init block, one
weight-sigma event record per event). Each real gridrun reports its own
cross-section estimate (e.g. 42134 and 42089 pb for two 1000-event runs of one
gridpack), and MadGraph's merge.pl combines them. The host has no perl
Compress::Zlib, so a fake ``perl`` on PATH emulates merge.pl's arithmetic
(event-weighted cross section, unit weight rewritten on every event); the real
merge.pl is exercised only by live runs.
"""
import gzip
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout

from mgpd.config import validate_config
from mgpd.preparation import prepare_production
from mgpd.results import check_lhe
from mgpd.stages import detect_stage
from mgpd.templates import _resource, load_template

from image_fixtures import installed_image

# Writes an LHE file: argv = path nevents seed [event_norm] [cross_section] [tag]
FAKE_LHE = r'''
import gzip, sys
path, n, seed = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
norm = sys.argv[4] if len(sys.argv) > 4 else 'average'
xsec = sys.argv[5] if len(sys.argv) > 5 else '4.211300e+04'
tag = sys.argv[6] if len(sys.argv) > 6 else 'parton'
lines = ['<LesHouchesEvents version="3.0">', '<header>', '<MGRunCard>',
         '  100\t= nevents ! Number of unweighted events requested',
         ' %d = iseed ! rnd seed (0=assigned automatically=default))' % seed,
         '  %s\t= event_norm ! average/sum. Normalization of the weight in the LHEF' % norm,
         '</MGRunCard>', '<MGGenerationInfo>',
         '#  Number of Events        :       %d' % n,
         '#  Integrated weight (pb)  :       %s' % float(xsec), '</MGGenerationInfo>', '</header>', '<init>',
         '2212 2212 6.500000e+03 6.500000e+03 0 0 247000 247000 -4 1',
         '%s 8.000000e+00 %s 1' % (xsec, xsec),
         "<generator name='MadGraph5_aMC@NLO' version='3.5.6'>please cite 1405.0301 </generator>", '</init>']
for index in range(n):
    lines += ['<event>', ' 3      1 +%s 9.11880000e+01 7.54677100e-03 1.30000000e-01' % xsec,
              '#%s seed=%d index=%d' % (tag, seed, index), '</event>']
lines.append('</LesHouchesEvents>')
with gzip.open(path, 'wt') as target:
    target.write('\n'.join(lines) + '\n')
'''

# Fake 'perl merge.pl IN... OUT BANNER' with merge.pl's arithmetic. FAKE_MERGE=fail
# or truncate simulates a failing merge.pl or an incomplete output.
FAKE_PERL = r'''#!PYTHON
import gzip, os, re, sys
inputs, output, banner = sys.argv[2:-2], sys.argv[-2], sys.argv[-1]
with open(os.environ['FAKE_MERGE_LOG'], 'a') as log:
    log.write(' '.join(sys.argv[1:]) + '\n')
if os.environ.get('FAKE_MERGE') == 'fail':
    sys.exit('fake merge.pl failure')
files = []
for path in inputs:
    with gzip.open(path, 'rt') as source:
        lines = source.read().splitlines()
    end = lines.index('</init>')
    n = int(re.search(r'Number of Events\s*:\s*(\d+)', '\n'.join(lines)).group(1))
    files.append((n, float(lines[end - 2].split()[0]), lines, end))
total = sum(n for n, _, _, _ in files)
xsec = sum(n * x for n, x, _, _ in files) / total
uwgt = '%0.5E' % xsec
out = []
for k, (n, x, lines, end) in enumerate(files):
    if k == 0:
        for line in lines[:end - 2]:
            line = re.sub(r'(#  Number of Events\s*:).*', r'\g<1>  %d' % total, line)
            out.append(re.sub(r'(#  Integrated weight \(pb\)\s*:).*', r'\g<1>  %s' % uwgt, line))
        out += ['  %s 1.0E+00 %s 1 ' % (uwgt, uwgt), lines[end - 1], '</init>']
    body = lines[end + 1:lines.index('</LesHouchesEvents>')]
    for i, line in enumerate(body):
        if i > 0 and body[i - 1] == '<event>':
            fields = line.split()
            fields[2] = uwgt
            line = ' ' + ' '.join(fields)
        out.append(line)
if os.environ.get('FAKE_MERGE') == 'truncate':
    out = out[:-2]
else:
    out.append('</LesHouchesEvents>')
with gzip.open(output, 'wt') as target:
    target.write('\n'.join(out) + '\n')
open(banner, 'w').close()
print('Wrote %d events' % total)
'''


def lhe_text(path):
    with gzip.open(path, 'rt') as source:
        return source.read()


def event_tags(text):
    return [line for line in text.splitlines() if line.startswith('#parton') or line.startswith('#decayed')]


def event_weights(text):
    lines = text.splitlines()
    return {lines[i + 1].split()[2] for i, line in enumerate(lines) if line == '<event>'}


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fake = self.root / 'fake_lhe.py'
        self.fake.write_text(FAKE_LHE)
        self.merge_script = self.root / 'merge_lhe.py'
        self.merge_script.write_bytes(_resource('templates/merge_lhe.py').read_bytes())
        tools = self.root / 'tools'
        tools.mkdir()
        (tools / 'perl').write_text(FAKE_PERL.replace('PYTHON', sys.executable))
        (tools / 'perl').chmod(0o755)
        self.merge_log = self.root / 'merge.log'
        self.env = dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", FAKE_MERGE_LOG=str(self.merge_log))

    def make(self, name, n, seed, *extra):
        path = self.root / name
        subprocess.run([sys.executable, str(self.fake), str(path), str(n), str(seed), *map(str, extra)], check=True)
        return path

    def merge(self, output, nevents, *inputs, mode=''):
        return subprocess.run([sys.executable, str(self.merge_script), str(output), str(nevents),
                               'gridpack/madevent/bin/internal/merge.pl', *map(str, inputs)],
                              capture_output=True, text=True, env=dict(self.env, FAKE_MERGE=mode))


class MergeTests(Fixture):
    def test_merge_pl_combines_cross_sections_and_keeps_the_first_header(self):
        inputs = [self.make('a.lhe.gz', 9, 321, 'average', '4.2134e+04'),
                  self.make('b.lhe.gz', 8, 322, 'average', '4.2089e+04'),
                  self.make('c.lhe.gz', 8, 323, 'average', '4.2113e+04')]
        output = self.root / 'merged.lhe.gz'
        result = self.merge(output, 25, *inputs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Wrote 25 events', result.stdout)  # merge.pl's output is shown
        self.assertIn('Merged 25 events from 3 gridruns', result.stdout)
        self.assertEqual(self.merge_log.read_text().split(),
                         ['gridpack/madevent/bin/internal/merge.pl', *map(str, inputs),
                          f'{output}.pending.lhe.gz', f'{output}.banner.txt'])
        text = lhe_text(output)
        self.assertEqual(event_tags(text), [f'#parton seed={seed} index={index}'
                                            for seed, n in ((321, 9), (322, 8), (323, 8)) for index in range(n)])
        expected = (9 * 42134 + 8 * 42089 + 8 * 42113) / 25
        self.assertEqual(event_weights(text), {'%0.5E' % expected})
        # The mgpd validator independently accepts the result for the job seed.
        with output.open('rb') as stream:
            summary = check_lhe(stream, {'nevents': 25, 'seed': 321})
        self.assertEqual(summary['lhe_events'], 25)
        self.assertEqual(summary['seed'], 321)
        self.assertAlmostEqual(summary['cross_section_pb'], expected, delta=0.5)
        self.assertEqual(sorted(path.name for path in self.root.iterdir() if 'merged' in path.name),
                         ['merged.lhe.gz'])

    def test_rejected_or_failed_merges_leave_no_output(self):
        cases = [("event_norm must be 'average'", [('a', 2, 1, 'sum'), ('b', 2, 2, 'sum')], 4, ''),
                 ("event_norm must be 'average'", [('a', 2, 1, 'unity'), ('b', 2, 2, 'unity')], 4, ''),
                 ("found sum", [('a', 2, 1, 'average'), ('b', 2, 2, 'sum')], 4, ''),
                 ('merged 4 events, expected 5', [('a', 2, 1), ('b', 2, 2)], 5, ''),
                 ('merge.pl failed with exit status 1', [('a', 2, 1), ('b', 2, 2)], 4, 'fail'),
                 ('incomplete LHE file', [('a', 2, 1), ('b', 2, 2)], 4, 'truncate')]
        for message, specs, nevents, mode in cases:
            with self.subTest(message=message, mode=mode):
                inputs = [self.make(f'{name}.lhe.gz', *values) for name, *values in specs]
                output = self.root / 'out.lhe.gz'
                result = self.merge(output, nevents, *inputs, mode=mode)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn('ERROR: could not merge gridrun LHE files', result.stderr)
                self.assertIn(message, result.stderr)
                self.assertEqual([path.name for path in self.root.iterdir() if path.name.startswith('out.')], [])

    def test_inputs_without_init_or_valid_gzip_fail_before_merging(self):
        good = self.make('good.lhe.gz', 2, 1)
        text = lhe_text(good)
        no_init = self.root / 'no_init.lhe.gz'
        no_init.write_bytes(gzip.compress(text.replace('<init>', '').replace('<event>', '<evt>').encode()))
        not_gzip = self.root / 'plain.lhe.gz'
        not_gzip.write_text(text)
        for path, message in ((no_init, 'no <init> block'), (not_gzip, '')):
            with self.subTest(path=path.name):
                result = self.merge(self.root / 'out.lhe.gz', 4, good, path)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.merge_log.exists())

    def test_usage_errors(self):
        for arguments in ([], ['out.lhe.gz', '0', 'merge.pl', 'a.lhe.gz'], ['out.lhe.gz', '3', 'merge.pl']):
            with self.subTest(arguments=arguments):
                result = subprocess.run([sys.executable, str(self.merge_script), *arguments],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
        result = self.merge(self.root / 'out.lhe.gz', 2, self.make('a.lhe.gz', 2, 1))
        self.assertEqual(result.returncode, 1)
        self.assertIn('at least two input files', result.stderr)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        installed_image(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        with tarfile.open(self.root / 'gridpack.tar.gz', 'w:gz') as archive:
            data = b'#!/bin/bash\n'
            info = tarfile.TarInfo('madevent/bin/gridrun')
            info.size, info.mode = len(data), 0o755
            archive.addfile(info, io.BytesIO(data))
        (self.root / 'pythia.dat').write_text('pythia\n')

    def config(self, **run):
        return {'run': {'name': 'events', 'mode': 'condor', 'image': 'mg-pythia-delphes-latest', 'njobs': 3,
                        'nevents': 25, 'gridpack': str(self.root / 'gridpack.tar.gz'), 'outputs': ['lhe', 'log'],
                        'cores': 4, 'gridruns': 2, **run},
                'cards': {'pythia': str(self.root / 'pythia.dat')}, 'options': {'seed': 30079}}

    def prepare(self, config, name):
        with redirect_stdout(io.StringIO()):
            return prepare_production(config, self.root / name)

    def test_invalid_settings_are_rejected(self):
        cases = {
            'integer from 1': self.config(gridruns=0),
            'an integer from': self.config(gridruns='4'),
            'integer run.cores of at least 2': self.config(cores='slot'),
            'integer run.cores of at least 3': self.config(gridruns=3, cores=2),
            'cannot exceed run.nevents': self.config(gridruns=4, nevents=3),
            'one seed per gridrun': self.config(njobs=15041, gridruns=2),
        }
        no_cores = self.config()
        del no_cores['run']['cores']
        cases['integer run.cores of at least 2 '] = no_cores
        standard = self.config()
        del standard['run']['gridpack']
        standard['process'] = 'generate p p > z'
        cases['requires run.gridpack set to a gridpack file'] = standard
        creation = self.config(gridpack='create', njobs=1, outputs=['gridpack'])
        creation['process'] = 'generate p p > z'
        del creation['cards']
        cases['requires run.gridpack set to a gridpack file '] = creation
        for message, config in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message.strip()):
                validate_config(config)
        validate_config(self.config(gridruns=1, cores='slot'))  # One gridrun keeps today's behavior.

    def test_preparation_freezes_count_merge_script_and_seed_blocks(self):
        production = self.prepare(self.config(), 'two')
        archive = Path(production.output_dir) / 'run_events.tar.gz'
        with tarfile.open(archive) as source:
            self.assertEqual(source.extractfile('./gridpack_run.cfg').read().decode(),
                             'nevents=25\nnb_core=4\ngridruns=2\n')
            self.assertEqual(source.extractfile('./merge_lhe.py').read(),
                             _resource('templates/merge_lhe.py').read_bytes())
        jobs = production.manifest['jobs']
        # Consecutive blocks, wrapping at the MadGraph seed limit 30080.
        self.assertEqual([job['seed'] for job in jobs], [30079, 1, 3])
        self.assertEqual([job['gridrun_seeds'] for job in jobs], [[30079, 30080], [1, 2], [3, 4]])
        self.assertIn('request_cpus = 4', (Path(production.output_dir) / production.submit_file).read_text())

        single = self.prepare(self.config(gridruns=1), 'one')
        with tarfile.open(Path(single.output_dir) / 'run_events.tar.gz') as source:
            self.assertNotIn('./merge_lhe.py', source.getnames())
            self.assertEqual(source.extractfile('./gridpack_run.cfg').read().decode(), 'nevents=25\nnb_core=4\n')
        self.assertEqual([job['seed'] for job in single.manifest['jobs']], [30079, 30080, 1])
        self.assertNotIn('gridrun_seeds', single.manifest['jobs'][0])


class WorkerTests(Fixture):
    """The real Condor wrapper with fake gridrun/madevent executables."""

    def worker(self, gridruns=3, nevents=25, madspin=False, fail_seed=None, cfg=None):
        gridpack = self.root / 'gp'
        bin_dir = gridpack / 'madevent' / 'bin'
        (gridpack / 'madevent' / 'Cards').mkdir(parents=True)
        bin_dir.mkdir(parents=True)
        (gridpack / 'madevent' / 'Cards' / 'me5_configuration.txt').write_text('run_mode = 0\n')
        (bin_dir / 'internal').mkdir()
        (bin_dir / 'internal' / 'merge.pl').write_text('# replaced by the fake perl\n')
        # Like MadGraph 3.5.6, MadSpin leaves the undecayed gridrun events uncompressed.
        decay = ('mkdir -p "$d"_decayed_1\n'
                 'python3 "$FAKE_LHE" "$d"_decayed_1/unweighted_events.lhe.gz "$1" "$2" average 4.0e+03 decayed\n'
                 'gunzip "$d"/unweighted_events.lhe.gz\n'
                 if madspin else '')
        fail = f'[ "$2" = {fail_seed} ] && {{ echo "gridrun broke" >&2; exit 3; }}\n' if fail_seed else ''
        (bin_dir / 'gridrun').write_text(
            '#!/bin/bash\n[ $# = 5 ] || exit 9  # as MadGraph 3.8.1\n' + fail + 'echo "$@" > gridrun.args\n'
            'env | grep VISIBLE_DEVICES > gpu.seen\n'
            'd=madevent/Events/GridRun_$2\nmkdir -p "$d"\necho "generate $1 events"\n'
            'python3 "$FAKE_LHE" "$d"/unweighted_events.lhe.gz "$1" "$2" average $((42000 + $2 % 100))\n' + decay)
        (bin_dir / 'madevent').write_text(
            '#!/bin/bash\ncp "$1" ../../shower.seen\nrun=$(awk \'{print $3}\' "$1")\n'
            'cp Events/$run/unweighted_events.lhe.gz ../../showered.lhe.gz\n'
            'echo root > Events/$run/tag_1_delphes_events.root\n'
            'echo banner > Events/$run/${run}_tag_1_banner.txt\n')
        for path in bin_dir.iterdir():
            path.chmod(0o755)
        inputs = self.root / 'inputs'
        (inputs / 'cards').mkdir(parents=True)
        with tarfile.open(inputs / 'gridpack.tar.gz', 'w:gz') as archive:
            archive.add(gridpack, arcname='.')
        (inputs / 'cards' / 'pythia8_card.dat').write_text('pythia\n')
        if madspin:
            (inputs / 'cards' / 'madspin_card.dat').write_text('madspin\n')
        (inputs / 'mgpd_mode').write_text('gridpack-run\n')
        (inputs / 'gridpack_run.cfg').write_text(cfg or f'nevents={nevents}\nnb_core=4\ngridruns={gridruns}\n')
        (inputs / 'merge_lhe.py').write_bytes(self.merge_script.read_bytes())
        work = self.root / 'work'
        work.mkdir()
        with tarfile.open(work / 'run_events.tar.gz', 'w:gz') as archive:
            archive.add(inputs, arcname='.')
        (work / 'worker.sh').write_text(load_template('run_mgpd_condor.sh'))
        env = dict(self.env, MG_DIR='/unused', FAKE_LHE=str(self.fake), NVIDIA_VISIBLE_DEVICES='none')
        result = subprocess.run(['bash', 'worker.sh', 'events', 'run_events.tar.gz', 'lhe,root,log',
                                 'output_events_5_0', '30079', '4'], cwd=work, env=env,
                                capture_output=True, text=True)
        return result, work

    def test_gridruns_split_events_and_seeds_and_merge_before_the_shower(self):
        result, work = self.worker()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('INFO: Running 3 parallel gridruns of 25 events in total', result.stdout)
        # While the gridruns run, only the wrapper's own lines are in the job stdout.
        running = detect_stage(result.stdout.split('----- gridrun 0 -----')[0])
        self.assertEqual(running['stage'], 'event_generation')
        self.assertEqual(running['signal'], 'INFO: Running 3 parallel gridruns of 25 events in total')
        # Events split 9/8/8; seeds continue from the job seed and wrap at 30080.
        self.assertEqual((work / 'gridpack/gridrun.args').read_text(), '9 30079 1 1 2500\n')
        self.assertEqual((work / 'gridpack/gpu.seen').read_text(), '')  # MadGraph 3.8 fails if it sees a GPU
        self.assertEqual((work / 'gridpack_1/gridrun.args').read_text(), '8 30080 1 1 2500\n')
        self.assertEqual((work / 'gridpack_2/gridrun.args').read_text(), '8 1 1 1 2500\n')
        self.assertEqual((work / 'shower.seen').read_text(), 'pythia8 --no_default GridRun_30079\n')
        expected = [f'#parton seed={seed} index={index}' for seed, n in ((30079, 9), (30080, 8), (1, 8))
                    for index in range(n)]
        self.assertEqual(event_tags(lhe_text(work / 'showered.lhe.gz')), expected)
        self.assertFalse(list(work.glob('gridpack_*/madevent/Events/GridRun_*')))
        with tarfile.open(work / 'output_events_5_0.tar.gz') as archive:
            self.assertEqual(set(archive.getnames()), {'output_events_5_0_unweighted_events.lhe.gz',
                                                       'output_events_5_0_delphes_events.root',
                                                       'output_events_5_0_logs.tar'})
            lhe = archive.extractfile('output_events_5_0_unweighted_events.lhe.gz').read()
            logs = tarfile.open(fileobj=archive.extractfile('output_events_5_0_logs.tar'))
            log_names = {Path(name).name for name in logs.getnames()}
        self.assertEqual(event_tags(gzip.decompress(lhe).decode()), expected)
        # Each gridrun has its own estimate; the merged weight is their event-weighted mean.
        sigma = (9 * 42079 + 8 * 42080 + 8 * 42001) / 25
        self.assertEqual(event_weights(gzip.decompress(lhe).decode()), {'%0.5E' % sigma})
        self.assertEqual(check_lhe(io.BytesIO(lhe), {'nevents': 25, 'seed': 30079})['lhe_events'], 25)
        self.assertIn('Merged 25 events from 3 gridruns', result.stdout)
        self.assertTrue({'gridrun_0.log', 'gridrun_1.log', 'gridrun_2.log'} <= log_names)

    def test_madspin_outputs_of_every_gridrun_are_merged(self):
        result, work = self.worker(gridruns=2, nevents=5, madspin=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((work / 'shower.seen').read_text(), 'pythia8 --no_default GridRun_30079_decayed_1\n')
        with tarfile.open(work / 'output_events_5_0.tar.gz') as archive:
            decayed = gzip.decompress(archive.extractfile('output_events_5_0_unweighted_events.lhe.gz').read())
            before = gzip.decompress(archive.extractfile(
                'output_events_5_0_unweighted_events_before_decay.lhe.gz').read())
        self.assertEqual(event_tags(decayed.decode()), [f'#decayed seed={seed} index={index}'
                                                        for seed, n in ((30079, 3), (30080, 2)) for index in range(n)])
        self.assertEqual(len(event_tags(before.decode())), 5)

    def test_a_failed_gridrun_fails_the_job_before_the_shower(self):
        result, work = self.worker(fail_seed=30080)
        self.assertEqual(result.returncode, 1)
        self.assertIn('ERROR: gridrun 1 failed (see gridrun_1.log)', result.stderr)
        self.assertIn('gridrun broke', result.stdout)  # The gridrun logs are copied to the job output.
        self.assertIn('ERROR: running the gridpack failed; preserving the gridrun logs', result.stderr)
        self.assertFalse((work / 'shower.seen').exists())
        # A diagnostic archive is returned, so Condor does not hold the job for a missing output.
        with tarfile.open(work / 'output_events_5_0.tar.gz') as archive:
            names = set(archive.getnames())
        self.assertTrue({'gridrun_0.log', 'gridrun_1.log', 'gridrun_2.log', 'gridpack_run.cfg'} <= names)

    def test_a_failed_merge_fails_the_job_with_diagnostics(self):
        self.env['FAKE_MERGE'] = 'fail'
        result, work = self.worker(gridruns=2, nevents=4)
        self.assertEqual(result.returncode, 1)
        self.assertIn('ERROR: could not merge gridrun LHE files: merge.pl failed', result.stderr)
        self.assertIn('ERROR: merging the gridrun events failed', result.stderr)
        self.assertFalse((work / 'shower.seen').exists())
        with tarfile.open(work / 'output_events_5_0.tar.gz') as archive:
            names = set(archive.getnames())
        self.assertIn('gridpack_1/madevent/Events/GridRun_30080/unweighted_events.lhe.gz', names)

    def test_malformed_gridruns_fail_before_generation(self):
        for cfg in ('nevents=25\nnb_core=4\ngridruns=0\n', 'nevents=25\nnb_core=4\ngridruns=x\n',
                    'nevents=2\nnb_core=4\ngridruns=3\n', 'nevents=25\nnb_core=4\ngridruns=2\ngridruns=2\n'):
            with self.subTest(cfg=cfg):
                for path in ('work', 'inputs', 'gp'):
                    subprocess.run(['rm', '-rf', str(self.root / path)], check=True)
                result, work = self.worker(cfg=cfg)
                self.assertEqual(result.returncode, 1)
                self.assertIn('ERROR: malformed gridpack_run.cfg (gridruns)', result.stderr)
                self.assertFalse((work / 'gridpack').exists())


if __name__ == '__main__':
    unittest.main()
