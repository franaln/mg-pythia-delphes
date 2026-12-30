"""Multicore jobs and two-stage gridpack productions, without physics software."""
import gzip
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from mgpd.config import core_options, resolve_cores, resolve_disk, resolve_memory, validate_config
from mgpd.preparation import FIX_SPLIT_TCHANNEL, is_loop_induced, prepare_condor_submission, prepare_production
from mgpd.recovery import prepare_recovery
from mgpd.results import inspect_outputs
from mgpd.storage import plan_sha256, write_manifest
from mgpd.templates import load_template
from mgpd import preparation as preparation_module
from mgpd import recovery as recovery_module

from image_fixtures import installed_image


def archive_members(path):
    with tarfile.open(path) as archive:
        return {Path(name).as_posix().lstrip('./'): archive for name in archive.getnames()}


def read_member(path, name):
    with tarfile.open(path) as archive:
        return archive.extractfile('./' + name).read().decode()


def fake_gridpack(path, members=('run.sh', 'madevent/bin/gridrun')):
    with tarfile.open(path, 'w:gz') as archive:
        for name in members:
            data = b'#!/bin/bash\n'
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))


class Fixture(unittest.TestCase):
    def setUp(self):
        installed_image(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'run_card.dat').write_text('')

    def config(self, **run):
        config = {'run': {'name': 'sample', 'mode': 'condor', 'image': 'mg-pythia-delphes-latest',
                          'njobs': 2, 'nevents': 10, 'outputs': ['lhe'], **run},
                  'process': 'generate p p > e+ e-', 'cards': {'run': str(self.root / 'run_card.dat')},
                  'options': {'seed': 101}}
        return config

    def prepare(self, config, name='production'):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        with redirect_stdout(io.StringIO()):
            return prepare_production(config, self.root / name)

    def shared(self, *names):
        """Treat these directories under the test root as mounted on every worker."""
        roots = tuple(str(self.root / name) for name in names)
        return patch.object(preparation_module, 'SHARED_OUTPUT_ROOTS', roots)


class CoresTests(Fixture):
    def test_condor_default_uses_every_cpu_of_the_matched_slot(self):
        with self.shared('production'):
            production = self.prepare(self.config())
        directory = Path(production.output_dir)
        submit = (directory / production.submit_file).read_text()
        self.assertIn('$(seed) $$(Cpus) $$([Iwd])\n', submit)
        self.assertNotIn('request_cpus', submit)
        run_mg5 = read_member(directory / 'run_sample.tar.gz', 'run.mg5')
        # Interface options must precede the process and launch.
        self.assertLess(run_mg5.index('set run_mode 2\nset nb_core MGPD_NB_CORE\n'), run_mg5.index('output RUN'))
        # The values only reach madevent's job pool through the process configuration.
        self.assertIn('output RUN\nsave options RUN/Cards/me5_configuration.txt run_mode nb_core\n' + FIX_SPLIT_TCHANNEL + '\nlaunch RUN', run_mg5)
        self.assertEqual(production.manifest['execution']['resources'], {'cores': 'slot', 'memory': 2048, 'disk': 2049})

    def test_integer_cores_request_and_use_that_many_cpus(self):
        production = self.prepare(self.config(cores=3))
        directory = Path(production.output_dir)
        submit = (directory / production.submit_file).read_text()
        self.assertIn('\nrequest_cpus = 3\n', submit)
        self.assertNotIn('$$(Cpus)', submit)
        self.assertIn('set nb_core 3\n', read_member(directory / 'run_sample.tar.gz', 'run.mg5'))

    def test_condor_jobs_request_memory(self):
        default = self.prepare(self.config())
        submit = Path(default.output_dir, default.submit_file).read_text()
        self.assertIn('\nrequest_memory = 2048\n', submit)
        custom = self.prepare(self.config(cores=3, memory=6000, disk=30000), 'custom')
        self.assertEqual(custom.manifest['execution']['resources'],
                         {'cores': 3, 'memory': 6000, 'disk': 30000})
        submit = Path(custom.output_dir, custom.submit_file).read_text()
        self.assertIn('\nrequest_cpus = 3\nrequest_memory = 6000\nrequest_disk = 30000 MB\n', submit)
        for value in (0, -1, 2 ** 20 + 1, '4GB', 2048.0, True, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'run.memory'):
                validate_config(self.config(memory=value))
        for mode in ('local-apptainer', 'local-docker'):
            with self.subTest(mode=mode):
                self.assertIsNone(resolve_memory(self.config(mode=mode), mode))
                with self.assertRaisesRegex(ValueError, 'Condor'):
                    validate_config(self.config(mode=mode, memory=4096))

    def test_condor_disk_request_scales_with_events_and_level(self):
        parton = self.config(nevents=20000)
        self.assertEqual(resolve_disk(parton, 'condor'), 2048 + 1250)
        shower = self.config(nevents=20000)
        shower['cards'].update(pythia='pythia8_card.dat', delphes='delphes_card.dat')
        self.assertEqual(resolve_disk(shower, 'condor'), 2048 + 10000)
        user_run = self.config(nevents=20000)
        del user_run['process'], user_run['cards']
        user_run['input_dir'] = 'run-dir'
        self.assertEqual(resolve_disk(user_run, 'condor'), 2048 + 10000)
        self.assertEqual(resolve_disk(self.config(nevents=20000, disk=500), 'condor'), 500)
        self.assertEqual(resolve_disk(self.config(nevents=1), 'condor'), 2049)
        default = self.prepare(self.config())
        submit = Path(default.output_dir, default.submit_file).read_text()
        self.assertIn('\nrequest_disk = 2049 MB\n', submit)
        for value in (0, -1, 2 ** 30 + 1, '10GB', 100.0, True, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'run.disk'):
                validate_config(self.config(disk=value))
        for mode in ('local-apptainer', 'local-docker'):
            with self.subTest(mode=mode):
                self.assertIsNone(resolve_disk(self.config(mode=mode), mode))
                with self.assertRaisesRegex(ValueError, 'Condor'):
                    validate_config(self.config(mode=mode, disk=4096))

    def test_submission_without_saved_memory_requests_none(self):
        jobs = [{'job_id': 'sample_00000', 'sample': 'sample', 'seed': 7, 'outputs': ['lhe']}]
        with redirect_stdout(io.StringIO()):
            name = prepare_condor_submission(self.config(), self.root, 'image.sif', jobs, 'id',
                                             resources={'cores': 2})
        submit = (self.root / name).read_text()
        self.assertIn('\nrequest_cpus = 2\n', submit)
        self.assertNotIn('request_memory', submit)
        self.assertNotIn('request_disk', submit)

    def test_removed_expert_block_fails_with_its_replacement(self):
        cases = [({'mode': 'single', 'ncores': 1}, 'run.cores: 1'),
                 ({'mode': 'multi', 'ncores': 4}, 'run.cores: 4'),
                 ({'mode': 'multi'}, 'run.cores: slot'),
                 ({'ncores': 'all'}, 'run.cores: slot'),
                 ({}, 'no longer supported')]
        for expert, hint in cases:
            with self.subTest(expert=expert):
                config = self.config()
                config['expert'] = expert
                with self.assertRaisesRegex(ValueError, "'expert' block") as raised:
                    self.prepare(config, 'rejected')
                self.assertIn(hint, str(raised.exception))
                self.assertFalse((self.root / 'rejected').exists())

    def test_local_modes_keep_image_default_and_reject_slot(self):
        for mode in ('local-apptainer', 'local-docker'):
            with self.subTest(mode=mode):
                self.assertIsNone(resolve_cores(self.config(mode=mode), mode))
                self.assertEqual(resolve_cores(self.config(mode=mode, cores=4), mode), 4)
                with self.assertRaisesRegex(ValueError, 'Condor'):
                    validate_config(self.config(mode=mode, cores='slot'))
        for value in (0, -1, 257, '4', 2.0, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_config(self.config(cores=value))
        self.assertEqual(core_options(None), [])

    def test_local_integer_cores_reach_the_rendered_run(self):
        production = self.prepare(self.config(mode='local-apptainer', cores=2, njobs=1))
        job = production.manifest['jobs'][0]
        self.assertIn('set nb_core 2\n', (Path(production.output_dir) / job['run_file']).read_text())

    def test_input_directory_options_are_inserted_before_launch(self):
        source = self.root / 'input'
        source.mkdir()
        (source / 'run.mg5').write_text('import model sm\ngenerate p p > e+ e-\noutput RUN\nlaunch RUN\n'
                                        'shower=Pythia8\nrun_card.dat\ndone\n')
        config = self.config()
        del config['process'], config['cards']
        config['input_dir'] = str(source)
        production = self.prepare(config)
        run_mg5 = read_member(Path(production.output_dir) / 'run_sample.tar.gz', 'run.mg5')
        self.assertIn('output RUN\nset run_mode 2\nset nb_core MGPD_NB_CORE\nsave options RUN/Cards/me5_configuration.txt run_mode nb_core\n' + FIX_SPLIT_TCHANNEL + '\nlaunch RUN\nshower=Pythia8\n', run_mg5)
        (source / 'run.mg5').write_text('generate p p > e+ e-\noutput RUN\ndone\n')
        with self.assertRaisesRegex(ValueError, 'launch'):
            self.prepare(config, 'without-launch')

    def test_submission_without_saved_resources_matches_previous_layout(self):
        jobs = [{'job_id': 'sample_00000', 'sample': 'sample', 'seed': 7, 'outputs': ['lhe']}]
        with redirect_stdout(io.StringIO()):
            name = prepare_condor_submission(self.config(), self.root, 'image.sif', jobs, 'id')
        submit = (self.root / name).read_text()
        self.assertIn('arguments  = $(run_name) $(input_file) $(outputs) $(output_name) $(seed)\n', submit)
        self.assertNotIn('request_cpus', submit)
        self.assertNotIn('Cpus', submit)

    def test_new_condor_plans_use_worker_images_and_copy_outputs_themselves(self):
        for cores, cpus in (('slot', '$$(Cpus)'), (2, '-')):
            with self.subTest(cores=cores), self.shared('shared'):
                production = self.prepare(self.config(cores=cores), f'shared/production-{cores}')
                self.assertIs(production.manifest['execution']['shared_filesystem'], True)
                self.assertIs(production.manifest['execution']['worker_image'], True)
                submit = Path(production.output_dir, production.submit_file).read_text()
                self.assertIn('\ntransfer_container = false\n', submit)
                self.assertIn('\ntransfer_output_files = ""\n', submit)
                self.assertIn('should_transfer_files = YES\n', submit)
                self.assertIn(f'$(output_name) $(seed) {cpus} $$([Iwd])\n', submit)

    def test_condor_plans_outside_shared_roots_return_outputs_through_condor(self):
        # A link into the shared root counts by its target; a directory whose
        # name only starts like the root does not.
        (self.root / 'shared').mkdir()
        (self.root / 'link').symlink_to(self.root / 'shared')
        cases = (('home/production', False), ('shared-not/production', False), ('link/production', True))
        for name, shared in cases:
            with self.subTest(name=name), self.shared('shared'):
                Path(self.root, name).parent.mkdir(exist_ok=True)
                production = self.prepare(self.config(), name)
                execution = production.manifest['execution']
                self.assertIs(execution['shared_filesystem'], shared)
                self.assertIs(execution['worker_image'], True)
                submit = Path(production.output_dir, production.submit_file).read_text()
                # Workers still start their local copy of the image in both cases.
                self.assertIn('\ntransfer_container = false\n', submit)
                if shared:
                    self.assertIn('$(seed) $$(Cpus) $$([Iwd])\n', submit)
                else:
                    self.assertIn('\ntransfer_output_files = $(output_name).tar.gz\n', submit)
                    self.assertIn('$(seed) $$(Cpus)\n', submit)
                    self.assertNotIn('Iwd', submit)

    def test_submission_without_saved_shared_filesystem_returns_outputs_through_condor(self):
        jobs = [{'job_id': 'sample_00000', 'sample': 'sample', 'seed': 7, 'outputs': ['lhe']}]
        with redirect_stdout(io.StringIO()):
            name = prepare_condor_submission(self.config(), self.root, 'image.sif', jobs, 'id',
                                             resources={'cores': 'slot'})
        submit = (self.root / name).read_text()
        self.assertIn('\ntransfer_output_files = $(output_name).tar.gz\n', submit)
        self.assertIn('$(seed) $$(Cpus)\n', submit)
        self.assertNotIn('transfer_container', submit)
        self.assertNotIn('Iwd', submit)

    def submitted(self, production, cluster):
        manifest = production.manifest
        manifest.update(execution_attempt={'started_at': 'test'}, state='submitted',
                        submission={'jobs': [{'job_id': job['job_id'], 'scheduler_id': f'{cluster}.{index}'}
                                             for index, job in enumerate(manifest['jobs'])]})
        manifest['plan_sha256'] = plan_sha256(manifest)
        write_manifest(production.output_dir, manifest)

    def recover(self, production, name, job_id):
        status = {'jobs': [{'job_id': job['job_id'], 'state': 'failed', 'source': 'history'}
                           for job in production.manifest['jobs']],
                  'query_errors': [], 'identity_checks_enabled': True}
        with patch.object(recovery_module, 'production_status', return_value=status), \
             redirect_stdout(io.StringIO()):
            return prepare_recovery(production.output_dir, self.root / name, job_ids=[job_id])

    def test_recovery_keeps_the_parent_output_delivery(self):
        production = self.prepare(self.config())
        # A plan prepared before shared_filesystem has a wrapper that cannot copy its output.
        del production.manifest['execution']['shared_filesystem']
        del production.manifest['execution']['worker_image']
        self.submitted(production, 9)
        with self.shared(''):
            old = self.recover(production, 'retry-old', 'sample_00000')
        self.assertNotIn('shared_filesystem', old.manifest['execution'])
        self.assertNotIn('worker_image', old.manifest['execution'])
        submit = Path(old.output_dir, old.submit_file).read_text()
        self.assertIn('transfer_output_files = $(output_name).tar.gz', submit)
        self.assertNotIn('transfer_container', submit)
        self.assertNotIn('Iwd', submit)

    def test_recovery_decides_output_delivery_from_its_own_directory(self):
        # (parent under the shared root, recovery under it): the recovery copies
        # its outputs itself only when its own directory is shared.
        for parent_shared, child_shared in ((True, False), (False, True), (True, True), (False, False)):
            with self.subTest(parent=parent_shared, child=child_shared), self.shared('shared'):
                tag = f'{parent_shared:d}{child_shared:d}'
                parent_name = ('shared/' if parent_shared else 'home/') + f'production-{tag}'
                child_name = ('shared/' if child_shared else 'home/') + f'retry-{tag}'
                for directory in ('shared', 'home'):
                    (self.root / directory).mkdir(exist_ok=True)
                parent = self.prepare(self.config(), parent_name)
                self.assertIs(parent.manifest['execution']['shared_filesystem'], parent_shared)
                self.submitted(parent, 8)
                child = self.recover(parent, child_name, 'sample_00001')
                execution = child.manifest['execution']
                self.assertIs(execution['shared_filesystem'], child_shared)
                self.assertIs(execution['worker_image'], True)
                submit = Path(child.output_dir, child.submit_file).read_text()
                self.assertIn('\ntransfer_container = false\n', submit)
                if child_shared:
                    self.assertIn('$$(Cpus) $$([Iwd])\n', submit)
                    self.assertIn('transfer_output_files = ""', submit)
                else:
                    self.assertIn('transfer_output_files = $(output_name).tar.gz', submit)
                    self.assertNotIn('Iwd', submit)

    def test_recovery_of_plans_without_worker_image_keeps_worker_images(self):
        # Plans of mgpd 0.7.2 and 0.7.3 record only shared_filesystem: true.
        with self.shared('shared'):
            (self.root / 'shared').mkdir()
            parent = self.prepare(self.config(), 'shared/production')
        del parent.manifest['execution']['worker_image']
        self.submitted(parent, 7)
        with self.shared('shared'):
            child = self.recover(parent, 'home-retry', 'sample_00000')
        self.assertEqual((child.manifest['execution']['shared_filesystem'],
                          child.manifest['execution']['worker_image']), (False, True))
        submit = Path(child.output_dir, child.submit_file).read_text()
        self.assertIn('\ntransfer_container = false\n', submit)
        self.assertIn('transfer_output_files = $(output_name).tar.gz', submit)

    def test_recovery_keeps_the_parent_resources(self):
        production = self.prepare(self.config(cores=2))
        manifest = production.manifest
        manifest.update(execution_attempt={'started_at': 'test'}, state='submitted',
                        submission={'jobs': [{'job_id': job['job_id'], 'scheduler_id': f'9.{index}'}
                                             for index, job in enumerate(manifest['jobs'])]})
        # A plan prepared before 'expert' was removed keeps it in its saved
        # configuration; execution and recovery never revalidate that YAML.
        manifest['config']['expert'] = {'mode': 'single', 'ncores': 1}
        manifest['plan_sha256'] = plan_sha256(manifest)
        write_manifest(production.output_dir, manifest)
        for index in range(2):
            Path(production.output_dir, f'job_sample_9_{index}.log').write_text('Normal termination (return value 1)\n')
        status = {'jobs': [{'job_id': job['job_id'], 'state': 'failed', 'source': 'history'}
                           for job in manifest['jobs']],
                  'query_errors': [], 'identity_checks_enabled': True}
        with patch.object(recovery_module, 'production_status', return_value=status), \
             redirect_stdout(io.StringIO()):
            child = prepare_recovery(production.output_dir, self.root / 'retry', job_ids=['sample_00001'])
        self.assertEqual(child.manifest['execution']['resources'], {'cores': 2, 'memory': 2048, 'disk': 2049})
        self.assertIn('request_cpus = 2', Path(child.output_dir, child.submit_file).read_text())
        self.assertEqual(child.manifest['config']['expert'], {'mode': 'single', 'ncores': 1})


class WorkerCoresTests(unittest.TestCase):
    def run_worker(self, root, text, cpus):
        (root / 'run.mg5').write_text(text)
        with tarfile.open(root / 'inputs.tar.gz', 'w:gz') as archive:
            archive.add(root / 'run.mg5', arcname='run.mg5')
        executable = root / 'mg5_aMC'
        executable.write_text('#!/bin/bash\ncat run.mg5 > actual.mg5\n'
                              'mkdir -p RUN/Events/run_01\ntouch RUN/Events/run_01/unweighted_events.lhe.gz\n')
        executable.chmod(0o755)
        (root / 'worker.sh').write_text(load_template('run_mgpd_condor.sh'))
        env = dict(os.environ, MG_DIR='/unused', PATH=str(root) + ':' + os.environ['PATH'])
        arguments = ['bash', 'worker.sh', 'sample', 'inputs.tar.gz', 'lhe', 'output', '17']
        return subprocess.run(arguments + ([cpus] if cpus is not None else []), cwd=root, env=env,
                              capture_output=True, text=True)

    def test_slot_cpus_replace_the_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_worker(root, 'set run_mode 2\nset nb_core MGPD_NB_CORE\nset iseed = XXXX\ndone\n', '4')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / 'actual.mg5').read_text(),
                             'set run_mode 2\nset nb_core 4\nset iseed = 17\ndone\n')

    def test_inputs_without_marker_ignore_the_extra_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_worker(root, 'set iseed = XXXX\ndone\n', '4')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / 'actual.mg5').read_text(), 'set iseed = 17\ndone\n')

    def test_invalid_cpus_or_marker_fail_before_madgraph(self):
        marker = 'set nb_core MGPD_NB_CORE\nset iseed = XXXX\ndone\n'
        cases = [(marker, cpus) for cpus in (None, '', '0', '257', '2x', '$(Cpus)')]
        cases.append(('set nb_core MGPD_NB_CORE\nset nb_core MGPD_NB_CORE\nset iseed = XXXX\ndone\n', '2'))
        for text, cpus in cases:
            with self.subTest(text=text, cpus=cpus), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result = self.run_worker(root, text, cpus)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ERROR:', result.stderr)
                self.assertFalse((root / 'actual.mg5').exists())

    def test_slot_cpus_also_set_the_survey_splitting(self):
        text = 'set nb_core MGPD_NB_CORE\nset survey_splitting MGPD_NB_CORE\nset iseed = XXXX\ndone\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = self.run_worker(root, text, '4')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / 'actual.mg5').read_text(),
                             'set nb_core 4\nset survey_splitting 4\nset iseed = 17\ndone\n')
        bad = ['set survey_splitting MGPD_NB_CORE\nset iseed = XXXX\ndone\n',            # no nb_core
               text.replace('done', 'set survey_splitting MGPD_NB_CORE\ndone'),         # twice
               text.replace('done', 'set foo MGPD_NB_CORE\ndone')]                      # other use
        for case in bad:
            with self.subTest(text=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result = self.run_worker(root, case, '4')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ERROR:', result.stderr)
                self.assertFalse((root / 'actual.mg5').exists())


LOOP_PROCESS = 'import model loop_sm\ngenerate g g > h h [noborn=QCD]\nadd process g g > h h j [noborn=QCD]'


class SurveySplittingTests(Fixture):
    def run_mg5(self, run_card='', extra=None, process=LOOP_PROCESS, **run):
        (self.root / 'run_card.dat').write_text(run_card)
        config = self.config(**run)
        config['process'] = process
        if extra:
            config['options']['extra'] = extra
        name = f'production{len(list(self.root.glob("production*")))}'
        directory = Path(self.prepare(config, name).output_dir)
        if (directory / 'run_sample.tar.gz').exists():  # Condor inputs are archived
            return read_member(directory / 'run_sample.tar.gz', 'run.mg5')
        run_files = sorted(directory.rglob('run.mg5'))  # local runs keep a directory
        self.assertTrue(run_files)
        return run_files[0].read_text()

    def test_survey_is_split_into_as_many_jobs_as_cores(self):
        slot = self.run_mg5()
        self.assertIn('\nset survey_splitting MGPD_NB_CORE\n', slot)
        # A launch option: after launch, not with the interface core options.
        self.assertGreater(slot.index('set survey_splitting'), slot.index('launch RUN'))
        self.assertIn('\nset survey_splitting 3\n', self.run_mg5(cores=3))
        created = self.run_mg5(cores=4, njobs=1, gridpack='create', outputs=['gridpack'])
        self.assertIn('\nset survey_splitting 4\n', created)

    def test_processes_without_loops_are_not_split(self):
        # MadGraph applies survey_splitting to every process when it is set.
        for process in ('generate p p > e+ e-',
                        'generate p p > go go\nadd process p p > go go j  # [noborn=QCD] in a comment',
                        'generate p p > t t~ [QCD]'):
            with self.subTest(process=process):
                self.assertNotIn('survey_splitting', self.run_mg5(process=process))
                self.assertNotIn('survey_splitting', self.run_mg5(process=process, cores=4, njobs=1,
                                                                  gridpack='create', outputs=['gridpack']))
        self.assertIn('set survey_splitting 4', self.run_mg5(process='generate p p > e+ e-\n'
                                                             'add process g g > h [noborn=QCD]', cores=4))
        # An explicit user choice is still passed on unchanged.
        self.assertIn('set survey_splitting 2', self.run_mg5(process='generate p p > e+ e-',
                                                             extra='set survey_splitting 2', cores=8))

    def test_is_loop_induced(self):
        self.assertTrue(is_loop_induced(['generate g g > h h [noborn=QCD]']))
        self.assertTrue(is_loop_induced(['  add process g g > z z [ noborn = QCD ] @2']))
        self.assertFalse(is_loop_induced(['generate p p > t t~ [QCD]', '# generate g g > h [noborn=QCD]',
                                          'generate p p > e+ e- # [noborn=QCD]']))

    def test_one_core_or_image_default_keeps_madgraph_splitting(self):
        self.assertNotIn('survey_splitting', self.run_mg5(cores=1))
        self.assertNotIn('survey_splitting', self.run_mg5(mode='local-apptainer'))

    def test_user_choice_is_respected(self):
        self.assertIn('set survey_splitting MGPD_NB_CORE', self.run_mg5('# 2 = survey_splitting\n'))
        for card in ('  2 = survey_splitting ! hidden parameter\n', '6=survey_splitting\n'):
            with self.subTest(card=card):
                self.assertNotIn('survey_splitting', self.run_mg5(card))
        run_mg5 = self.run_mg5(extra='set survey_splitting 2', cores=8)
        self.assertIn('set survey_splitting 2', run_mg5)
        self.assertNotIn('set survey_splitting 8', run_mg5)

    def test_input_directory_runs_respect_their_run_card(self):
        loop, plain = 'generate g g > h h [noborn=QCD]', 'generate p p > e+ e-'
        for n, (process, card, expected) in enumerate(((loop, '', True), (loop, '  2 = survey_splitting\n', False),
                                                       (plain, '', False))):
            with self.subTest(process=process, card=card):
                source = self.root / f'input{n}'
                (source / 'Cards').mkdir(parents=True)
                (source / 'Cards' / 'run_card.dat').write_text(card)
                (source / 'run.mg5').write_text(f'{process}\noutput RUN\nlaunch RUN\n'
                                                'Cards/run_card.dat\ndone\n')
                config = self.config(cores=4)
                del config['process'], config['cards']
                config['input_dir'] = str(source)
                run_mg5 = read_member(Path(self.prepare(config, f'production_input{n}').output_dir)
                                      / 'run_sample.tar.gz', 'run.mg5')
                self.assertEqual('set survey_splitting 4' in run_mg5, expected)

    def test_gridpack_event_production_does_not_split(self):
        fake_gridpack(self.root / 'gridpack.tar.gz')
        config = self.config(gridpack=str(self.root / 'gridpack.tar.gz'), cores=4)
        del config['process'], config['cards']
        directory = Path(self.prepare(config).output_dir)
        texts = [read_member(path, name) for path in directory.glob('*.tar.gz')
                 for name in archive_members(path) if name.endswith(('.mg5', '.cfg'))]
        self.assertTrue(texts)
        self.assertFalse(any('survey_splitting' in text for text in texts))


class SplitTchannelFixTests(Fixture):
    DRIVER = """      double precision t_before
      logical fopened
      integer nb_tchannel
c      ncall =  ncall * max(1., min(3., (nb_tchannel+1.)/2.))
      if (nb_tchannel.gt.1) then
         itmax = itmax + 2
      endif
"""
    FIXED = """      double precision t_before
      logical fopened
      integer nb_tchannel
      integer use_cut
      common /to_weight/use_cut
c      ncall =  ncall * max(1., min(3., (nb_tchannel+1.)/2.))
      if (nb_tchannel.gt.1.and.use_cut.ne.-2) then
         itmax = itmax + 2
      endif
"""

    def apply(self, drivers):
        """Run the command as MadGraph's 'shell' does and return the driver files."""
        root = Path(tempfile.mkdtemp(dir=self.root))
        for name, text in drivers.items():
            (root / 'RUN/SubProcesses' / name).mkdir(parents=True)
            (root / 'RUN/SubProcesses' / name / 'driver.f').write_text(text)
        self.assertTrue(FIX_SPLIT_TCHANNEL.startswith('shell '))
        # MadGraph splits commands at ';' and drops what follows '#'.
        self.assertNotRegex(FIX_SPLIT_TCHANNEL, '[;#\\n]')
        result = subprocess.run(FIX_SPLIT_TCHANNEL[len('shell '):], shell=True, cwd=root,
                                capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        return {path.parent.name: path.read_text() for path in root.rglob('driver.f')}

    def test_every_affected_driver_is_changed_once(self):
        upstream = self.FIXED.replace('integer use_cut', 'integer           use_cut')
        drivers = {'P1_gg_hgg': self.DRIVER, 'P2_qq_hqq': self.DRIVER, 'P3_fixed': upstream}
        expected = {'P1_gg_hgg': self.FIXED, 'P2_qq_hqq': self.FIXED, 'P3_fixed': upstream}
        self.assertEqual(self.apply(drivers), expected)
        self.assertEqual(self.apply(expected), expected)

    def test_output_without_driver_is_left_alone(self):
        self.assertEqual(self.apply({}), {})

    def test_every_generation_applies_it_between_output_and_launch(self):
        # Refine of loop-induced processes is split with one core too.
        for run in ({'cores': 1}, {'cores': 4}, {'mode': 'local-apptainer'},
                    {'cores': 4, 'njobs': 1, 'gridpack': 'create', 'outputs': ['gridpack']}):
            for process in (LOOP_PROCESS, 'generate p p > e+ e-'):
                with self.subTest(run=run, process=process):
                    text = SurveySplittingTests.run_mg5(self, process=process, **run)
                    self.assertEqual(text.count(FIX_SPLIT_TCHANNEL + '\nlaunch RUN\n'), 1)
                    self.assertLess(text.index('output RUN'), text.index(FIX_SPLIT_TCHANNEL))


class GridpackTests(Fixture):
    def gridpack_config(self, **run):
        fake_gridpack(self.root / 'gridpack.tar.gz')
        for card in ('madspin', 'pythia', 'delphes'):
            (self.root / f'{card}.dat').write_text(f'{card} card\n')
        return {'run': {'name': 'events', 'mode': 'condor', 'image': 'mg-pythia-delphes-latest', 'njobs': 3,
                        'nevents': 25, 'gridpack': str(self.root / 'gridpack.tar.gz'),
                        'outputs': ['lhe', 'root', 'log'], **run},
                'cards': {card: str(self.root / f'{card}.dat') for card in ('madspin', 'pythia', 'delphes')},
                'options': {'seed': 30079}}

    def test_creation_is_one_parton_level_job_with_gridpack_output(self):
        config = self.config(njobs=1, gridpack='create', outputs=['gridpack', 'log'])
        production = self.prepare(config)
        directory = Path(production.output_dir)
        run_mg5 = read_member(directory / 'run_sample.tar.gz', 'run.mg5')
        self.assertIn('set gridpack True\n', run_mg5)
        self.assertIn('shower=OFF', run_mg5)
        self.assertNotIn('madspin', run_mg5)
        self.assertEqual(read_member(directory / 'run_sample.tar.gz', 'mgpd_mode'), 'gridpack-create\n')
        self.assertEqual(production.manifest['execution']['gridpack'], {'stage': 'create'})
        self.assertEqual(production.manifest['jobs'][0]['outputs'], ['gridpack', 'log'])

    def test_creation_from_input_directory_drops_decay_shower_and_detector(self):
        source = self.root / 'input'
        source.mkdir()
        (source / 'run.mg5').write_text('import model loop_sm\ngenerate g g > h h [noborn=QCD]\noutput RUN\n'
                                        'launch RUN\nmadspin=ON\nshower=Pythia8\ndetector=Delphes\n'
                                        'run_card.dat\nmadspin_card.dat\npythia8_card.dat\n'
                                        'delphes_card_ATLAS.dat\ndone\n')
        config = self.config(njobs=1, gridpack='create', outputs=['gridpack'])
        del config['process'], config['cards']
        config['input_dir'] = str(source)
        run_mg5 = read_member(Path(self.prepare(config).output_dir) / 'run_sample.tar.gz', 'run.mg5')
        self.assertIn('set run_mode 2\nset nb_core MGPD_NB_CORE\nsave options RUN/Cards/me5_configuration.txt run_mode nb_core\n' + FIX_SPLIT_TCHANNEL + '\nlaunch RUN\nshower=OFF\nrun_card.dat\n', run_mg5)
        for text in ('madspin', 'Pythia8', 'pythia8_card', 'Delphes', 'delphes_card'):
            self.assertNotIn(text, run_mg5)
        self.assertIn('set gridpack True', run_mg5)

    def test_creation_drops_survey_logs_unless_keep_log_is_chosen(self):
        def created(run_card='', extra=None):
            (self.root / 'run_card.dat').write_text(run_card)
            config = self.config(njobs=1, gridpack='create', outputs=['gridpack', 'log'])
            if extra:
                config['options']['extra'] = extra
            name = f'production{len(list(self.root.glob("production*")))}'
            return read_member(Path(self.prepare(config, name).output_dir) / 'run_sample.tar.gz', 'run.mg5')

        self.assertIn('set gridpack True\nset keep_log none\n', created())
        self.assertIn('set keep_log none\n', created('#  normal = keep_log ! commented out\n'))
        for card in ('  normal = keep_log ! keep the survey logs\n', 'debug=keep_log\n'):
            with self.subTest(card=card):
                self.assertNotIn('keep_log', created(card))
        run_mg5 = created(extra='set keep_log minimal')
        self.assertIn('set keep_log minimal', run_mg5)
        self.assertNotIn('set keep_log none', run_mg5)

    def test_input_directory_creation_respects_its_keep_log(self):
        for card, expected in (('', True), ('  debug = keep_log\n', False)):
            with self.subTest(card=card):
                source = self.root / f'input{int(expected)}'
                (source / 'Cards').mkdir(parents=True)
                (source / 'Cards' / 'run_card.dat').write_text(card)
                (source / 'run.mg5').write_text('generate p p > e+ e-\noutput RUN\nlaunch RUN\n'
                                                'Cards/run_card.dat\ndone\n')
                config = self.config(njobs=1, gridpack='create', outputs=['gridpack'])
                del config['process'], config['cards']
                config['input_dir'] = str(source)
                run_mg5 = read_member(Path(self.prepare(config, f'production_input{int(expected)}').output_dir)
                                      / 'run_sample.tar.gz', 'run.mg5')
                self.assertEqual('set keep_log none' in run_mg5, expected)

    def test_event_production_does_not_set_keep_log(self):
        production = self.prepare(self.gridpack_config())
        run_dir = Path(production.output_dir)
        texts = [read_member(path, name) for path in run_dir.glob('*.tar.gz')
                 for name in archive_members(path) if name.endswith(('.mg5', '.cfg'))]
        self.assertTrue(texts)
        self.assertFalse(any('keep_log' in text for text in texts))
        plain = self.prepare(self.config(), 'plain')
        self.assertNotIn('keep_log', read_member(Path(plain.output_dir) / 'run_sample.tar.gz', 'run.mg5'))

    def test_invalid_creation_settings_are_rejected(self):
        (self.root / 'card.dat').write_text('')
        cases = [self.config(gridpack='create', outputs=['gridpack']),               # several jobs
                 self.config(njobs=1, gridpack='create', outputs=['lhe']),
                 self.config(njobs=1, gridpack='create', outputs=['gridpack', 'root']),
                 self.config(gridpack='create', outputs=['gridpack'], mode='local-apptainer'),  # several jobs
                 self.config(njobs=1, outputs=['gridpack'])]
        madspin = self.config(njobs=1, gridpack='create', outputs=['gridpack'])
        madspin['cards']['madspin'] = str(self.root / 'card.dat')
        cases.append(madspin)
        for config in cases:
            with self.subTest(run=config['run'], cards=config['cards']), self.assertRaises(ValueError):
                validate_config(config)

    def test_event_production_freezes_gridpack_cards_and_seeds(self):
        config = self.gridpack_config()
        production = self.prepare(config)
        directory = Path(production.output_dir)
        archive = directory / 'run_events.tar.gz'
        with tarfile.open(archive) as source:
            names = {name.lstrip('./') for name in source.getnames()} - {''}
        self.assertEqual(names, {'gridpack.tar.gz', 'mgpd_mode', 'gridpack_run.cfg', 'cards',
                                 'cards/madspin_card.dat', 'cards/pythia8_card.dat', 'cards/delphes_card.dat'})
        self.assertEqual(read_member(archive, 'gridpack_run.cfg'), 'nevents=25\nnb_core=MGPD_NB_CORE\n')
        self.assertEqual([job['seed'] for job in production.manifest['jobs']], [30079, 30080, 1])
        frozen = production.manifest['execution']['gridpack']
        self.assertEqual(frozen['stage'], 'run')
        self.assertEqual(len(frozen['sha256']), 64)
        self.assertIn('$(seed) $$(Cpus)', (directory / production.submit_file).read_text())
        config['run']['cores'] = 1
        production = self.prepare(config, 'one-core')
        self.assertEqual(read_member(Path(production.output_dir) / 'run_events.tar.gz', 'gridpack_run.cfg'),
                         'nevents=25\nnb_core=1\n')

    def test_project_gridpack_path_is_relative_to_the_configuration(self):
        import yaml
        from mgpd.projects import load_project_config
        config = self.gridpack_config()
        config['run']['gridpack'] = 'gridpack.tar.gz'
        config['cards'] = {key: Path(value).name for key, value in config['cards'].items()}
        (self.root / 'events.yml').write_text(yaml.safe_dump(config))
        cwd = Path.cwd()
        try:
            os.chdir('/')
            loaded = load_project_config(self.root / 'events.yml')
        finally:
            os.chdir(cwd)
        self.assertEqual(loaded['run']['gridpack'], str((self.root / 'gridpack.tar.gz').resolve()))

    def test_event_production_rejects_settings_fixed_by_the_gridpack(self):
        changes = [('process', 'generate p p > e+ e-'), ('input_dir', 'x'),
                   ('cards.run', 'run_card.dat'), ('cards.param', 'param_card.dat'),
                   ('options.ecm', 13000), ('run.outputs', ['gridpack']), ('run.mode', 'local-apptainer'),
                   ('run.gridpack', 'gridpack.lhe')]
        for key, value in changes:
            with self.subTest(key=key):
                config = self.gridpack_config()
                section, _, name = key.rpartition('.')
                (config[section] if section else config)[name or key] = value
                with self.assertRaises(ValueError):
                    validate_config(config)
        config = self.gridpack_config(outputs=['root'])
        del config['cards']['delphes']
        with self.assertRaisesRegex(ValueError, 'Delphes'):
            validate_config(config)

    def test_gridpack_output_validation(self):
        good = self.root / 'good.tar.gz'
        bad = self.root / 'bad.tar.gz'
        fake_gridpack(good)
        fake_gridpack(bad, ('run.sh',))
        job = {'outputs': ['gridpack'], 'nevents': 1, 'seed': 1}
        files = {'output_gridpack.tar.gz': lambda: good.open('rb')}
        self.assertEqual(inspect_outputs(files, job), {'gridpack_members': 2})
        with self.assertRaisesRegex(ValueError, 'gridrun'):
            inspect_outputs({'output_gridpack.tar.gz': lambda: bad.open('rb')}, job)


class LocalGridpackCreationTests(Fixture):
    """Stage 1 also runs locally; stage 2 stays on Condor."""

    def setUp(self):
        super().setUp()
        # Outside JUPITER unless a test says otherwise (see the core cap below).
        patcher = patch('mgpd.config.on_jupiter', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_jupiter_caps_local_runs_at_six_cores(self):
        def creation(**run):
            return self.config(njobs=1, gridpack='create', outputs=['gridpack'], **run)

        with patch('mgpd.config.on_jupiter', return_value=True):
            for mode in ('local-apptainer', 'local-docker', 'local'):
                with self.subTest(mode=mode):
                    with self.assertRaisesRegex(ValueError, 'at most 6 cores'):
                        validate_config(creation(mode=mode, cores=7))
                    with self.assertRaisesRegex(ValueError, 'at most 6 cores'):
                        validate_config(self.config(mode=mode, cores=7, njobs=1))
            validate_config(creation(mode='local-apptainer', cores=6))
            validate_config(self.config(mode='local-apptainer', cores=6, njobs=1))
            # Condor jobs run on the worker nodes, not on the login node.
            validate_config(creation(mode='condor', cores=8))
            validate_config(self.config(mode='condor', cores=8, njobs=1))
            with self.assertRaisesRegex(ValueError, 'at most 6 cores'):
                self.prepare(creation(mode='local-apptainer', cores=12))
        validate_config(creation(mode='local-apptainer', cores=8))  # other machines
        validate_config(self.config(mode='local-apptainer', cores=8, njobs=1))

    def local_creation(self, gridpack=True):
        config = self.config(njobs=1, gridpack='create', outputs=['gridpack', 'log'], mode='local-apptainer', cores=8)
        production = self.prepare(config)
        job = production.manifest['jobs'][0]
        job_dir = Path(production.output_dir) / Path(job['run_file']).parent
        tools = self.root / 'tools'
        tools.mkdir(exist_ok=True)
        fake_gridpack(self.root / 'made.tar.gz')
        (tools / 'mg5_aMC').write_text(
            '#!/bin/bash\ncp run.mg5 ../run.mg5.seen\nmkdir -p RUN/Events/run_01 RUN/SubProcesses\n'
            'echo log > RUN/SubProcesses/survey.log\n'
            'echo banner > RUN/Events/run_01/run_01_sample_banner.txt\n'
            + (f'cp {self.root / "made.tar.gz"} RUN/run_01_gridpack.tar.gz\n' if gridpack else ''))
        (tools / 'mg5_aMC').chmod(0o755)
        env = dict(os.environ, MG_DIR='/unused', PATH=f"{tools}:{os.environ['PATH']}")
        result = subprocess.run(['bash', 'run_mgpd_local.sh', 'sample', 'unused'], cwd=job_dir, env=env,
                                capture_output=True, text=True)
        return production, job, job_dir, result

    def test_local_creation_is_a_multicore_parton_level_run(self):
        production, job, job_dir, result = self.local_creation()
        self.assertEqual(production.manifest['execution']['gridpack'], {'stage': 'create'})
        self.assertEqual(job['outputs'], ['gridpack', 'log'])
        run_mg5 = (job_dir / 'run.mg5').read_text()
        for line in ('set gridpack True', 'shower=OFF', 'set run_mode 2', 'set nb_core 8', 'set iseed = 101'):
            self.assertIn(line + '\n', run_mg5)
        self.assertEqual(result.returncode, 0, result.stderr)
        events = job_dir / 'RUN/Events/run_01'
        self.assertTrue((events / 'sample_gridpack.tar.gz').is_file())
        self.assertFalse((job_dir / 'RUN/run_01_gridpack.tar.gz').exists())
        # Result validation finds and checks the gridpack like a Condor output.
        from mgpd.results import result_files
        with result_files(production.output_dir, production.manifest, job) as (files, location, logs):
            self.assertEqual(location, str(events))
            self.assertEqual(logs, 1)
            # Local logs are counted from the run directory (validate_production), not files.
            self.assertEqual(inspect_outputs(files, dict(job, outputs=['gridpack'])), {'gridpack_members': 2})

    def test_missing_gridpack_warns_and_fails_validation(self):
        production, job, job_dir, result = self.local_creation(gridpack=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('WARNING: missing gridpack RUN/run_01_gridpack.tar.gz', result.stderr)
        from mgpd.results import result_files
        with result_files(production.output_dir, production.manifest, job) as (files, location, logs):
            with self.assertRaisesRegex(ValueError, 'Expected one gridpack output'):
                inspect_outputs(files, dict(job, outputs=['gridpack']))

    def test_local_event_production_is_rejected(self):
        fake_gridpack(self.root / 'gridpack.tar.gz')
        config = {'run': {'name': 'events', 'mode': 'local-apptainer', 'image': 'mg-pythia-delphes-latest',
                          'nevents': 10, 'gridpack': str(self.root / 'gridpack.tar.gz'), 'outputs': ['lhe']},
                  'options': {'seed': 1}}
        with self.assertRaisesRegex(ValueError, 'Gridpack event production .* only supported in Condor mode'):
            validate_config(config)


class GridpackWorkerTests(unittest.TestCase):
    """The real wrapper with fake gridrun/madevent executables."""

    def worker(self, root, decayed, cfg='nevents=25\nnb_core=MGPD_NB_CORE\n', cpus='3', madspin=None,
               no_events=False):
        # madspin: whether the frozen stage-2 inputs carry a MadSpin card (default: decayed).
        # 'empty' requests MadSpin and leaves an empty decayed directory, as MadGraph does on failure.
        madspin = decayed if madspin is None else madspin
        gridpack = root / 'gp'
        bin_dir = gridpack / 'madevent' / 'bin'
        (gridpack / 'madevent' / 'Cards').mkdir(parents=True)
        bin_dir.mkdir(parents=True)
        (gridpack / 'madevent' / 'Cards' / 'me5_configuration.txt').write_text('run_mode = 0\n')
        (gridpack / 'madevent' / 'Cards' / 'delphes_card.dat').write_text('stale card from stage 1\n')
        # Like MadGraph 3.5.6, MadSpin leaves the undecayed gridrun events uncompressed.
        decay = ('mkdir -p "$d"_decayed_1\n'
                 'echo decayed | gzip > "$d"_decayed_1/unweighted_events.lhe.gz\n'
                 'gunzip "$d"/unweighted_events.lhe.gz\n') if decayed else ''
        if madspin == 'empty':
            decay = 'mkdir -p "$d"_decayed_1\n'
        (bin_dir / 'gridrun').write_text(
            '#!/bin/bash\n[ $# = 5 ] || exit 9  # as MadGraph 3.8.1\necho "$@" > ../gridrun.args\n'
            'd=madevent/Events/GridRun_$2\nmkdir -p "$d"\n'
            + ('' if no_events else 'echo parton | gzip > "$d"/unweighted_events.lhe.gz\n') + decay)
        (bin_dir / 'madevent').write_text(
            '#!/bin/bash\ncp "$1" ../../shower.seen\nrun=$(awk \'{print $3}\' "$1")\n'
            'cp Cards/me5_configuration.txt ../../me5.seen\nls Cards > ../../cards.seen\n'
            'echo root > Events/$run/tag_1_delphes_events.root\n'
            'echo hepmc | gzip > Events/$run/tag_1_pythia8_events.hepmc.gz\n'
            'echo banner > Events/$run/${run}_tag_1_banner.txt\n')
        for path in bin_dir.iterdir():
            path.chmod(0o755)
        inputs = root / 'inputs'
        (inputs / 'cards').mkdir(parents=True)
        with tarfile.open(inputs / 'gridpack.tar.gz', 'w:gz') as archive:
            archive.add(gridpack, arcname='.')
        (inputs / 'cards' / 'pythia8_card.dat').write_text('pythia\n')
        if madspin:
            (inputs / 'cards' / 'madspin_card.dat').write_text('madspin\n')
        (inputs / 'mgpd_mode').write_text('gridpack-run\n')
        (inputs / 'gridpack_run.cfg').write_text(cfg)
        work = root / 'work'
        work.mkdir()
        with tarfile.open(work / 'run_events.tar.gz', 'w:gz') as archive:
            archive.add(inputs, arcname='.')
        (work / 'worker.sh').write_text(load_template('run_mgpd_condor.sh'))
        tools = root / 'tools'
        tools.mkdir()
        (tools / 'root2lhco').write_text('#!/bin/bash\necho lhco > "$2"\n')
        (tools / 'root2lhco').chmod(0o755)
        env = dict(os.environ, MG_DIR='/unused', PATH=str(tools) + ':' + os.environ['PATH'])
        result = subprocess.run(['bash', 'worker.sh', 'events', 'run_events.tar.gz', 'lhe,root,lhco,hepmc,log',
                                 'output_events_5_0', '321', cpus], cwd=work, env=env,
                                capture_output=True, text=True)
        return result, work

    def test_generates_showers_and_returns_sample_named_outputs(self):
        for decayed in (False, True):
            with self.subTest(decayed=decayed), tempfile.TemporaryDirectory() as tmp:
                result, work = self.worker(Path(tmp), decayed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((work / 'gridrun.args').read_text(), '25 321 1 1 2500\n')
                run = 'GridRun_321' + ('_decayed_1' if decayed else '')
                self.assertEqual((work / 'shower.seen').read_text(), f'pythia8 --no_default {run}\n')
                self.assertTrue((work / 'me5.seen').read_text().endswith('\nrun_mode = 2\nnb_core = 3\n'))
                # Stage-2 cards replace the gridpack's; an absent Delphes card is removed.
                self.assertEqual((work / 'cards.seen').read_text().split(),
                                 (['madspin_card.dat'] if decayed else []) +
                                 ['me5_configuration.txt', 'pythia8_card.dat'])
                with tarfile.open(work / 'output_events_5_0.tar.gz') as archive:
                    names = set(archive.getnames())
                    expected = {'output_events_5_0_unweighted_events.lhe.gz', 'output_events_5_0_delphes_events.root',
                                'output_events_5_0_delphes_events.lhco', 'output_events_5_0_pythia8_events.hepmc.gz',
                                'output_events_5_0_logs.tar'}
                    if decayed:
                        expected.add('output_events_5_0_unweighted_events_before_decay.lhe.gz')
                    self.assertEqual(names, expected)
                    lhe = archive.extractfile('output_events_5_0_unweighted_events.lhe.gz').read()
                    self.assertEqual(gzip.decompress(lhe), b'decayed\n' if decayed else b'parton\n')
                    if decayed:
                        before = archive.extractfile('output_events_5_0_unweighted_events_before_decay.lhe.gz')
                        self.assertEqual(gzip.decompress(before.read()), b'parton\n')

    def test_failed_madspin_fails_before_the_shower(self):
        for madspin in ('empty', True):  # empty or missing decayed directory
            with self.subTest(madspin=madspin), tempfile.TemporaryDirectory() as tmp:
                result, work = self.worker(Path(tmp), False, madspin=madspin)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('ERROR: MadSpin was requested but produced no decayed events', result.stderr)
                self.assertFalse((work / 'shower.seen').exists())
                with tarfile.open(work / 'output_events_5_0.tar.gz') as archive:
                    names = archive.getnames()
                self.assertIn('cards/madspin_card.dat', names)
                self.assertIn('gridpack/madevent/Events/GridRun_321/unweighted_events.lhe.gz', names)

    def test_missing_gridrun_events_return_diagnostics(self):
        # Without an output archive Condor would hold the job for a missing transfer file.
        with tempfile.TemporaryDirectory() as tmp:
            result, work = self.worker(Path(tmp), False, no_events=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('ERROR: gridpack produced no events in Events/GridRun_321', result.stderr)
            self.assertFalse((work / 'shower.seen').exists())
            with tarfile.open(work / 'output_events_5_0.tar.gz') as archive:
                names = set(archive.getnames())
            self.assertTrue({'gridpack_run.cfg', 'gridpack/madevent/Cards/me5_configuration.txt'} <= names)

    def test_malformed_run_configuration_fails_before_generation(self):
        cases = [('nevents=0\nnb_core=\n', '2'), ('nevents=25\n', '2'), ('nevents=25\nnb_core=x\n', '2'),
                 ('nevents=25\nnb_core=MGPD_NB_CORE\n', '0')]
        for cfg, cpus in cases:
            with self.subTest(cfg=cfg, cpus=cpus), tempfile.TemporaryDirectory() as tmp:
                result, work = self.worker(Path(tmp), False, cfg, cpus)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ERROR:', result.stderr)
                self.assertFalse((work / 'gridpack').exists())


if __name__ == '__main__':
    unittest.main()
