"""Regression checks that do not require physics software or a scheduler."""
import copy
import io
from contextlib import redirect_stdout
import shutil
import os
from pathlib import Path
import subprocess
import tempfile
import tarfile
import json
import unittest
import yaml as yaml_lib
from unittest.mock import patch

SCRIPT = 'mgpd'
from mgpd.cli import main
from mgpd.config import core_options, load_config, validate_config
from mgpd.execution import execute_production, load_prepared_production
from mgpd.models import MAX_SEED
from mgpd.preparation import allocate_seeds, prepare_production, render_seeded_run
from mgpd.storage import execution_lock, read_production_manifest, write_manifest
from mgpd.templates import load_template
from mgpd import preparation as preparation_module


from image_fixtures import installed_image

class RunnerTests(unittest.TestCase):
    def setUp(self):
        installed_image(self)

    def config(self, directory):
        card = directory / 'run card.dat'
        card.write_text('')
        return {'run': {'name': 'sample', 'outputs': ['lhe']},
                'process': 'generate p p > t t~', 'cards': {'run': str(card)}}

    def test_validation_rejects_missing_cards_and_bad_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self.config(Path(tmp))
            validate_config(config)
            config['run']['njobs'] = 0
            with self.assertRaises(ValueError):
                validate_config(config)
            config['run']['njobs'] = 1
            config['cards']['run'] = str(Path(tmp) / 'absent')
            with self.assertRaises(ValueError):
                validate_config(config)

    def test_validate_config_does_not_touch_existing_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self.config(root)
            output = root / 'existing'
            output.mkdir()
            marker = output / 'keep'
            marker.write_text('keep')
            yaml = root / 'config.yml'
            yaml.write_text(yaml_lib.safe_dump(config))
            with patch('sys.argv', [str(SCRIPT), 'validate-config', str(yaml)]):
                main()
            self.assertEqual(marker.read_text(), 'keep')

    def test_failed_madgraph_is_reported_by_both_wrappers(self):
        for template in (load_template('run_mgpd_local.sh'), load_template('run_mgpd_condor.sh')):
            with self.subTest(condor=template == load_template('run_mgpd_condor.sh')):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    executable = root / 'mg5_aMC'
                    executable.write_text('#!/bin/bash\nexit 42\n')
                    executable.chmod(0o755)
                    (root / 'run.mg5').write_text('set iseed = XXXX\ndone\n')
                    script = root / 'run.sh'
                    script.write_text(template)
                    subprocess.run(['bash', '-n', str(script)], check=True)
                    with tarfile.open(root / 'inputs.tar.gz', 'w:gz') as archive:
                        archive.add(root / 'run.mg5', arcname='run.mg5')
                    env = dict(os.environ, MG_DIR='/unused', PATH=str(root) + ':' + os.environ['PATH'])
                    result = subprocess.run(['bash', str(script), 'sample', 'inputs.tar.gz', 'lhe', 'output', '123'],
                                            cwd=root, env=env, capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('ERROR running MadGraph', result.stderr)

    def test_integer_core_count(self):
        self.assertEqual(core_options(2), ['set run_mode 2', 'set nb_core 2'])

    def test_seed_allocation_is_unique_reproducible_and_bounded(self):
        self.assertEqual(allocate_seeds(30080, 3), [30080, 1, 2])
        seeds = allocate_seeds('RANDOM', 100)
        self.assertEqual(len(set(seeds)), 100)
        self.assertTrue(all(1 <= value <= MAX_SEED for value in seeds))
        for seed in (-1, True, 30081, 'bad'):
            with self.assertRaises(ValueError):
                allocate_seeds(seed, 1)
        with self.assertRaises(ValueError):
            allocate_seeds(1, MAX_SEED + 1)

    def test_render_seed_replaces_existing_override(self):
        result = render_seeded_run('launch RUN\nset iseed = 0\nset iseed 23\ndone\n', 17)
        self.assertEqual(result.count('iseed'), 1)
        self.assertTrue(result.endswith('set iseed = 17\ndone\n'))

    def test_preparation_records_all_jobs_for_local_and_condor(self):
        for mode in ('local-docker', 'condor'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = self.config(root)
                config['run'].update(mode=mode, njobs=3, outputs=['lhe', 'hepmc0'])
                config['options'] = {'seed': 20}
                yaml = root / 'config.yml'
                yaml.write_text(yaml_lib.safe_dump(config))
                output = root / 'production'
                with patch('sys.argv', [str(SCRIPT), 'prepare', str(yaml), '-o', str(output)]):
                    main()
                manifest = json.loads((output / 'manifest.json').read_text())
                self.assertEqual(manifest['state'], 'prepared')
                self.assertEqual([job['seed'] for job in manifest['jobs']], [20, 21, 22])
                for job in manifest['jobs']:
                    if mode == 'condor':
                        self.assertNotIn('run_file', job)
                        continue
                    path = output / job['run_file']
                    self.assertIn(f"set iseed = {job['seed']}", path.read_text())
                    self.assertIn(job['run_file'], manifest['prepared_input_sha256'])
                self.assertIn('hepmc', manifest['jobs'][0]['outputs'])
                self.assertNotIn('hepmc', manifest['jobs'][1]['outputs'])
                if mode == 'condor':
                    submission = next(output.glob('*.sub')).read_text()
                    self.assertEqual(submission.count('\nqueue '), 1)
                    self.assertNotIn('queue 1', submission)
                    for job in manifest['jobs']:
                        self.assertIn(f"\n{job['job_id']} {job['sample']} {job['seed']} {','.join(job['outputs'])}\n",
                                      submission)
                    self.assertNotIn('seed_file', submission)
                    self.assertEqual(list(output.glob('*.mg5')), [])
                    with tarfile.open(next(output.glob('run_*.tar.gz'))) as archive:
                        text = archive.extractfile('./run.mg5').read().decode()
                    self.assertEqual(text.count('set iseed = XXXX'), 1)
                else:
                    self.assertEqual(len(list(output.glob('run_*/run_mgpd_local.sh'))), 3)

    def test_condor_worker_uses_prepared_seed_and_lhe_only_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'run.mg5').write_text('set iseed = XXXX\ndone\n')
            with tarfile.open(root / 'inputs.tar.gz', 'w:gz') as archive:
                archive.add(root / 'run.mg5', arcname='run.mg5')
            executable = root / 'mg5_aMC'
            executable.write_text('#!/bin/bash\ncat run.mg5 > actual.mg5\n'
                                  'mkdir -p RUN/Events/run_01\n'
                                  'touch RUN/Events/run_01/unweighted_events.lhe.gz\n')
            executable.chmod(0o755)
            script = root / 'run.sh'
            script.write_text(load_template('run_mgpd_condor.sh'))
            env = dict(os.environ, MG_DIR='/unused', PATH=str(root) + ':' + os.environ['PATH'])
            result = subprocess.run(['bash', str(script), 'sample', 'inputs.tar.gz',
                                     'lhe', 'output', '123'], cwd=root, env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / 'actual.mg5').read_text(), 'set iseed = 123\ndone\n')
            with tarfile.open(root / 'output.tar.gz') as archive:
                self.assertIn('output_unweighted_events.lhe.gz', archive.getnames())

    def run_publishing_worker(self, root, madgraph, destination, cpus='-'):
        (root / 'run.mg5').write_text('set iseed = XXXX\ndone\n')
        with tarfile.open(root / 'inputs.tar.gz', 'w:gz') as archive:
            archive.add(root / 'run.mg5', arcname='run.mg5')
        executable = root / 'mg5_aMC'
        executable.write_text('#!/bin/bash\ntouch launched\n' + madgraph)
        executable.chmod(0o755)
        (root / 'worker.sh').write_text(load_template('run_mgpd_condor.sh'))
        env = dict(os.environ, MG_DIR='/unused', PATH=str(root) + ':' + os.environ['PATH'])
        return subprocess.run(['bash', 'worker.sh', 'sample', 'inputs.tar.gz', 'lhe', 'output', '123',
                               cpus, str(destination)], cwd=root, env=env, capture_output=True, text=True)

    def test_condor_worker_copies_its_archive_to_the_output_directory(self):
        events = 'mkdir -p RUN/Events/run_01\ntouch RUN/Events/run_01/unweighted_events.lhe.gz\n'
        with tempfile.TemporaryDirectory() as tmp:
            root, destination = Path(tmp) / 'work', Path(tmp) / 'production'
            root.mkdir(), destination.mkdir()
            result = self.run_publishing_worker(root, events, destination)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(sorted(path.name for path in destination.iterdir()), ['output.tar.gz'])
            with tarfile.open(destination / 'output.tar.gz') as archive:
                self.assertIn('output_unweighted_events.lhe.gz', archive.getnames())
            self.assertFalse((root / 'output.tar.gz').exists())

    def test_condor_worker_fails_when_the_output_directory_is_unusable(self):
        events = 'mkdir -p RUN/Events/run_01\ntouch RUN/Events/run_01/unweighted_events.lhe.gz\n'
        with tempfile.TemporaryDirectory() as tmp:
            root, destination = Path(tmp) / 'work', Path(tmp) / 'production'
            root.mkdir(), destination.mkdir()
            (destination / 'output.tar.gz').write_text('earlier attempt')
            for target in (destination / 'missing', Path('relative'), destination):
                with self.subTest(target=target):
                    result = self.run_publishing_worker(root, events, target)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('ERROR:', result.stderr)
                    self.assertFalse((root / 'launched').exists())
            self.assertEqual((destination / 'output.tar.gz').read_text(), 'earlier attempt')

    def test_condor_worker_fails_when_the_copy_fails(self):
        # The destination becomes read-only while the job runs.
        with tempfile.TemporaryDirectory() as tmp:
            root, destination = Path(tmp) / 'work', Path(tmp) / 'production'
            root.mkdir(), destination.mkdir()
            events = (f'chmod a-w {destination}\nmkdir -p RUN/Events/run_01\n'
                      'touch RUN/Events/run_01/unweighted_events.lhe.gz\n')
            try:
                result = self.run_publishing_worker(root, events, destination)
            finally:
                destination.chmod(0o755)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('could not copy output.tar.gz', result.stderr)
            self.assertEqual(list(destination.iterdir()), [])
            self.assertTrue((root / 'output.tar.gz').exists())

    def test_condor_worker_copies_diagnostics_and_keeps_the_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, destination = Path(tmp) / 'work', Path(tmp) / 'production'
            root.mkdir(), destination.mkdir()
            result = self.run_publishing_worker(root, '', destination)  # MadGraph leaves no output
            self.assertEqual(result.returncode, 1)
            self.assertIn('MadGraph output directory is missing', result.stderr)
            with tarfile.open(destination / 'output.tar.gz') as archive:
                self.assertIn('run.mg5', archive.getnames())

    def test_condor_worker_rejects_invalid_seed_or_template_before_madgraph(self):
        cases = [(seed, 'set iseed = XXXX\ndone\n')
                 for seed in ('', '0', '-1', '30081', '01', '1; echo bad', 'seeded.mg5')]
        cases += [('17', text) for text in ('done\n', 'set iseed = 0\ndone\n',
                  'set iseed = XXXX\nset iseed = XXXX\ndone\n',
                  'set iseed = XXXX\nset iseed 42\ndone\n')]
        for seed, text in cases:
            with self.subTest(seed=seed, text=text), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'run.mg5').write_text(text)
                with tarfile.open(root / 'inputs.tar.gz', 'w:gz') as archive:
                    archive.add(root / 'run.mg5', arcname='run.mg5')
                (root / 'worker.sh').write_text(load_template('run_mgpd_condor.sh'))
                executable = root / 'mg5_aMC'
                executable.write_text('#!/bin/bash\ntouch launched\n')
                executable.chmod(0o755)
                env = dict(os.environ, MG_DIR='/unused', PATH=str(root) + ':' + os.environ['PATH'])
                result = subprocess.run(['bash', 'worker.sh', 'sample', 'inputs.tar.gz',
                                         'lhe', 'output', seed], cwd=root, env=env,
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('ERROR:', result.stderr)
                self.assertFalse((root / 'launched').exists())

    def test_local_execution_failure_updates_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            yaml = root / 'config.yml'
            yaml.write_text(yaml_lib.safe_dump(self.config(root)))
            output = root / 'production'
            with patch('sys.argv', [str(SCRIPT), 'run', str(yaml), '-o', str(output)]), \
                 patch.object(subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'docker')):
                self.assertEqual(main(), 1)
            manifest = json.loads((output / 'manifest.json').read_text())
            self.assertEqual(manifest['state'], 'failed')
            self.assertEqual(manifest['failed_job_id'], 'sample_00000')

    def test_programmatic_preparation_is_nonexecuting_and_does_not_mutate_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self.config(root)
            config['run']['njobs'] = 2
            config['options'] = {'seed': 101}
            config['run']['cores'] = 2
            original = copy.deepcopy(config)
            cwd = Path.cwd()
            with patch.object(subprocess, 'run') as launch:
                production = prepare_production(config, root / 'production')
                launch.assert_not_called()
            self.assertEqual(config, original)
            self.assertEqual(Path.cwd(), cwd)
            self.assertEqual([job['seed'] for job in production.manifest['jobs']], [101, 102])
            self.assertEqual(read_production_manifest(production.output_dir), production.manifest)
            self.assertEqual(production.manifest['state'], 'prepared')

    def test_programmatic_execution_uses_prepared_commands_and_seeds(self):
        for mode in ('local-docker', 'local-apptainer', 'condor', 'jupiter'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = self.config(root)
                config['run'].update(mode=mode, njobs=2, image='mg-pythia-delphes-latest')
                config['options'] = {'seed': 203}
                production = prepare_production(config, root / 'production')
                frozen = {job['run_file']: (Path(production.output_dir) / job['run_file']).read_bytes()
                          for job in production.manifest['jobs'] if 'run_file' in job}
                printed = io.StringIO()
                with patch.object(preparation_module, 'allocate_seeds', side_effect=AssertionError('must not reallocate')), \
                     patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='123.0 - 123.1\n', stderr='')) as launch, \
                     redirect_stdout(printed):
                    result = execute_production(production)
                if mode in ('condor', 'jupiter'):
                    self.assertIn('Jobs submitted with ids = 123.0 - 123.1\n', printed.getvalue())
                    self.assertEqual(result['submission']['stdout'], '123.0 - 123.1\n')
                    launch.assert_called_once_with(['condor_submit', '-terse', '-maxjobs', '2', production.submit_file],
                                                   cwd=production.output_dir, capture_output=True, text=True, check=True)
                    self.assertEqual(result['state'], 'submitted')
                    self.assertEqual([job['scheduler_id'] for job in result['submission']['jobs']],
                                     ['123.0', '123.1'])
                    self.assertEqual([job['job_id'] for job in result['submission']['jobs']],
                                     [job['job_id'] for job in result['jobs']])
                    self.assertTrue(result['submission']['identity_tagged'])
                else:
                    self.assertEqual(launch.call_count, 2)
                    for invocation in launch.call_args_list:
                        self.assertEqual(invocation.args[0][0], mode.removeprefix('local-'))
                    self.assertEqual(result['state'], 'execution_finished')
                    self.assertEqual(read_production_manifest(production.output_dir)['state'],
                                     'execution_finished')
                for path, contents in frozen.items():
                    self.assertEqual((Path(production.output_dir) / path).read_bytes(), contents)

    def test_library_errors_do_not_exit_or_replace_existing_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self.config(root)
            output = root / 'production'
            output.mkdir()
            marker = output / 'keep'
            marker.write_text('preserve')
            with self.assertRaises(FileExistsError):
                prepare_production(config, output)
            self.assertEqual(marker.read_text(), 'preserve')
            config['run'].update(mode='condor', image='unsupported')
            with self.assertRaises(ValueError):
                prepare_production(config, root / 'invalid')
            self.assertFalse((root / 'invalid').exists())

    def test_load_config_applies_mode_override_without_rewriting_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self.config(root)
            source = root / 'config.yml'
            text = yaml_lib.safe_dump(config)
            source.write_text(text)
            loaded = load_config(source, run_mode='condor')
            self.assertEqual(loaded['run']['mode'], 'condor')
            self.assertEqual(source.read_text(), text)


    def prepared(self, root, mode='condor'):
        config = self.config(root)
        config['run'].update(mode=mode, image='mg-pythia-delphes-latest')
        config['options'] = {'seed': 101}
        return prepare_production(config, root / 'production')

    def test_saved_production_survives_move_and_missing_original_inputs(self):
        for mode in ('condor', 'local-docker'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                production = self.prepared(root, mode)
                moved = root / 'moved'
                shutil.move(production.output_dir, moved)
                (root / 'run card.dat').unlink()
                with patch.object(preparation_module, 'allocate_seeds', side_effect=AssertionError('must not rebuild')), \
                     patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='123.0\n', stderr='')) as launch:
                    loaded = load_prepared_production(moved)
                    launch.assert_not_called()
                    result = execute_production(loaded)
                self.assertEqual(result['jobs'][0]['seed'], 101)
                if mode == 'condor':
                    self.assertEqual(launch.call_args.kwargs['cwd'], str(moved.resolve()))
                else:
                    self.assertIn(str(moved.resolve()), str(launch.call_args.args))

    def test_changed_execution_inputs_are_rejected_before_launch(self):
        cases = [('condor', 'run_sample.tar.gz'),
                 ('condor', 'job_sample.sub'), ('condor', 'run_mgpd_condor.sh'),
                 ('local-docker', 'run_sample/cards/run_card.dat'),
                 ('local-docker', 'run_sample/run_mgpd_local.sh')]
        for mode, relative in cases:
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                production = self.prepared(root, mode)
                path = Path(production.output_dir) / relative
                path.write_bytes(path.read_bytes() + b'changed')
                with patch.object(subprocess, 'run') as launch:
                    with self.assertRaisesRegex(ValueError, 'missing or changed'):
                        execute_production(production)
                    launch.assert_not_called()
                self.assertNotIn('execution_attempt', read_production_manifest(production.output_dir))

    def test_changed_plan_metadata_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            production = self.prepared(Path(tmp))
            changed = read_production_manifest(production.output_dir)
            changed['jobs'][0]['seed'] = 456
            write_manifest(production.output_dir, changed)
            with self.assertRaisesRegex(ValueError, 'metadata changed'):
                load_prepared_production(production.output_dir)

    def test_stale_objects_cannot_submit_twice_and_force_cannot_reset_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            production = self.prepared(root)
            stale = load_prepared_production(production.output_dir)
            with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='123.0\n', stderr='')) as launch:
                execute_production(production)
                with self.assertRaisesRegex(ValueError, 'already been attempted'):
                    execute_production(stale)
                self.assertEqual(launch.call_count, 1)
            with self.assertRaisesRegex(ValueError, 'Cannot overwrite an attempted'):
                prepare_production(self.config(root), production.output_dir, force=True)
            self.assertEqual(read_production_manifest(production.output_dir)['state'], 'submitted')

    def test_ambiguous_submission_is_recorded_and_cannot_be_retried(self):
        for error in (subprocess.CalledProcessError(1, 'condor_submit', output='partial submission', stderr='failed'), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as tmp:
                production = self.prepared(Path(tmp))
                with patch.object(subprocess, 'run', side_effect=error):
                    with self.assertRaises(type(error)):
                        execute_production(production)
                manifest = read_production_manifest(production.output_dir)
                self.assertEqual(manifest['state'], 'submission_unknown')
                self.assertIn('execution_attempt', manifest)
                with self.assertRaisesRegex(ValueError, 'already been attempted'):
                    execute_production(production)

    def test_lock_prevents_overlapping_launches(self):
        with tempfile.TemporaryDirectory() as tmp:
            production = self.prepared(Path(tmp))
            with execution_lock(production.output_dir), patch.object(subprocess, 'run') as launch:
                with self.assertRaisesRegex(ValueError, 'Another process'):
                    execute_production(production)
                launch.assert_not_called()
            self.assertEqual(read_production_manifest(production.output_dir)['state'], 'prepared')

    def test_legacy_manifest_requires_new_preparation(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'manifest.json').write_text('{"schema_version": 1}')
            with self.assertRaisesRegex(ValueError, 'prepare a new production'):
                load_prepared_production(tmp)


    def test_repreparing_unexecuted_output_invalidates_old_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = self.prepared(root)
            replacement = prepare_production(self.config(root), old.output_dir, force=True)
            self.assertNotEqual(old.manifest['production_id'], replacement.manifest['production_id'])
            load_prepared_production(replacement.output_dir)
            with patch.object(subprocess, 'run') as launch:
                with self.assertRaisesRegex(ValueError, 'replaced after it was loaded'):
                    execute_production(old)
                launch.assert_not_called()

    def test_saved_execution_rejects_preparation_flags(self):
        for extra in (['-c', 'config.yml'], ['--force'], ['--dry-run'],
                      ['--validate-only'], ['--mode', 'condor'], ['-o', 'other']):
            with self.subTest(extra=extra), patch.object(subprocess, 'run') as launch:
                with self.assertRaises(SystemExit) as error:
                    main(['execute', 'production', *extra])
                self.assertEqual(error.exception.code, 2)
                launch.assert_not_called()


    def test_unparseable_or_wrong_count_submission_keeps_raw_output_and_blocks_retry(self):
        for output in ('warning text', '123.0 - 123.1', ''):
            with self.subTest(output=output), tempfile.TemporaryDirectory() as tmp:
                production = self.prepared(Path(tmp))
                response = subprocess.CompletedProcess([], 0, stdout=output, stderr='')
                with patch.object(subprocess, 'run', return_value=response) as launch:
                    with self.assertRaises(ValueError):
                        execute_production(production)
                    self.assertEqual(launch.call_count, 1)
                saved = read_production_manifest(production.output_dir)
                self.assertEqual(saved['state'], 'submission_unknown')
                self.assertEqual(saved['submission']['stdout'], output)
                with self.assertRaisesRegex(ValueError, 'already been attempted'):
                    execute_production(production)



if __name__ == '__main__':
    unittest.main()
