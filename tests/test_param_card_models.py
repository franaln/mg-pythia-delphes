"""The bundled sm param card is used only with model sm; other models are flagged.

Behaviour of real MadGraph 3.5.6 with the bundled card (2026-12-01, local
Apptainer): sm-full is rejected (missing block wolfenstein); SM_LQs fills the
missing parameters with model defaults and then fails; without a param card
SM_LQs runs on the model's default card. These tests check mgpd's contract only.
"""
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

import yaml

from mgpd import config_warnings, copy_project, create_project, inspect_config, load_project_config, prepare_project
from mgpd.cli import main
from mgpd.config import imported_model
from mgpd.templates import _resource

from image_fixtures import installed_image

LQ = 'import model SM_LQs\ngenerate p p > Xu1 Xu1~\n'


class ImportedModelTests(unittest.TestCase):
    def test_last_uncommented_import_and_madgraph_default(self):
        cases = [('generate p p > z', 'sm'), ('import model sm\ngenerate p p > z', 'sm'),
                 ('  IMPORT MODEL sm-full # comment\n', 'sm-full'),
                 ('import model sm\nimport model heft --modelname\n#import model sm\n', 'heft'),
                 ('# import model foo\nimport model ./models/X-restricted\n', './models/X-restricted')]
        for text, model in cases:
            with self.subTest(text=text):
                self.assertEqual(imported_model(text), model)


class ParamCardModelTests(unittest.TestCase):
    def setUp(self):
        installed_image(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def config(self, project):
        return yaml.safe_load((project / 'config.yml').read_text())

    def test_sm_starters_keep_the_bundled_card(self):
        for process in (None, 'import model sm\ngenerate p p > mu+ mu-\n', 'generate p p > z\n'):
            with self.subTest(process=process):
                project = self.root / f'sm{len(list(self.root.iterdir()))}'
                result = create_project(project, template='proc', process=process)
                self.assertEqual(result['notes'], [])
                self.assertEqual(self.config(project)['cards']['param'], 'cards/param_card.dat')
                self.assertEqual(config_warnings(load_project_config(project)), [])

    def test_other_models_and_sm_restrictions_omit_the_param_card(self):
        for model in ('SM_LQs', 'sm-full', 'sm-no_b_mass', 'heft'):
            with self.subTest(model=model):
                project = self.root / model
                result = create_project(project, template='proc', level='detector',
                                        process=f'import model {model}\ngenerate p p > t t~\n')
                cards = self.config(project)['cards']
                self.assertNotIn('param', cards)
                self.assertEqual(set(cards), {'run', 'pythia', 'delphes'})
                self.assertFalse((project / 'cards/param_card.dat').exists())
                self.assertEqual(len(result['notes']), 1)
                self.assertIn(f'imports model {model}', result['notes'][0])
                self.assertIn(f'process imports model {model}', (project / 'config.yml').read_text())
                self.assertEqual(config_warnings(load_project_config(project)), [])

    def test_prepared_run_has_no_param_card_for_other_models(self):
        project = self.root / 'lq'
        create_project(project, template='proc', process=LQ, mode='condor')
        with redirect_stdout(io.StringIO()):
            prepared = prepare_project(project)
        sample = prepared.manifest['jobs'][0]['sample']
        with tarfile.open(Path(prepared.output_dir) / f'run_{sample}.tar.gz') as archive:
            names = archive.getnames()
            text = archive.extractfile('./run.mg5').read().decode()
        self.assertIn('import model SM_LQs', text)
        self.assertNotIn('param_card', text)
        self.assertFalse(any(name.endswith('param_card.dat') for name in names))

    def test_copy_drops_only_the_unmodified_bundled_card(self):
        source = self.root / 'source'
        create_project(source, template='proc')
        result = copy_project(source, self.root / 'lq', process=LQ)
        self.assertNotIn('param', self.config(self.root / 'lq')['cards'])
        self.assertIn('kept but no longer used', result['notes'][0])
        self.assertTrue((self.root / 'lq/cards/param_card.dat').exists())
        self.assertIn('param', self.config(source)['cards'])  # The source is untouched.

        custom = self.root / 'custom'
        create_project(custom, template='proc')
        (custom / 'cards/param_card.dat').write_text('# a card the user wrote for SM_LQs\n')
        result = copy_project(custom, self.root / 'custom-lq', process=LQ)
        self.assertEqual(result['notes'], [])
        self.assertEqual(self.config(self.root / 'custom-lq')['cards']['param'], 'cards/param_card.dat')
        self.assertEqual(config_warnings(load_project_config(self.root / 'custom-lq')), [])

    def test_copy_without_process_override_keeps_card_and_warns(self):
        source = self.root / 'source'
        create_project(source, template='proc')
        config = self.config(source)
        config['process'] = 'import model sm-full\ngenerate p p > mu+ mu-\n'
        (source / 'config.yml').write_text(yaml.safe_dump(config))
        result = copy_project(source, self.root / 'copy')
        self.assertEqual(result['notes'], [])
        warnings = config_warnings(load_project_config(self.root / 'copy'))
        self.assertEqual(len(warnings), 1)
        self.assertIn('imports model sm-full', warnings[0])
        self.assertIn('Remove cards.param', warnings[0])

    def test_warnings_cover_proc_cards_and_each_param_card_of_a_scan(self):
        project = self.root / 'scan'
        create_project(project, template='proc')
        (project / 'cards/proc_card.dat').write_text(LQ)
        (project / 'cards/lq_card.dat').write_text('# a card the user wrote for SM_LQs\n')
        config = self.config(project)
        del config['process']
        config['cards']['proc'] = 'cards/proc_card.dat'
        config['cards']['param'] = {'nominal': 'cards/lq_card.dat', 'copied': 'cards/param_card.dat'}
        (project / 'config.yml').write_text(yaml.safe_dump(config))
        warnings = config_warnings(config, base_directory=project)
        self.assertEqual(len(warnings), 1)
        self.assertIn('cards.param.copied', warnings[0])
        # load_project_config resolves card paths, so the warning names the absolute path.
        self.assertEqual(config_warnings(load_project_config(project)),
                         [warnings[0].replace('(cards/param_card.dat)', f'({project}/cards/param_card.dat)')])

    def test_complete_input_directories_are_not_inspected(self):
        inputs = self.root / 'inputs'
        inputs.mkdir()
        (inputs / 'run.mg5').write_text(LQ + 'output RUN\nlaunch RUN\ncards/param_card.dat\ndone\n')
        (inputs / 'param_card.dat').write_bytes(_resource('cards/param_card.dat').read_bytes())
        config = {'run': {'name': 'x'}, 'input_dir': str(inputs)}
        self.assertEqual(config_warnings(config), [])

    def lq_with_bundled_card(self):
        source = self.root / 'source'
        create_project(source, template='proc')
        config = self.config(source)
        config['process'] = LQ
        (source / 'config.yml').write_text(yaml.safe_dump(config))
        return source

    @unittest.skipUnless(find_spec('ruamel'), 'Install the configuration extra')
    def test_inspect_config_reports_warnings(self):
        source = self.lq_with_bundled_card()
        validation = inspect_config(source / 'config.yml')['validation']
        self.assertTrue(validation['valid'])
        self.assertEqual(len(validation['warnings']), 1)
        self.assertIn('(cards/param_card.dat)', validation['warnings'][0])
        create_project(self.root / 'lq', template='proc', process=LQ)
        self.assertEqual(inspect_config(self.root / 'lq/config.yml')['validation'],
                         {'valid': True, 'errors': [], 'warnings': []})

    def test_cli_reports_notes_and_warnings(self):
        source = self.lq_with_bundled_card()
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(main(['validate-config', str(source), '--json']), 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report['valid'])
        self.assertEqual(len(report['warnings']), 1)

        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(main(['validate-config', str(source)]), 0)
        self.assertIn('Configuration is valid (1 warning(s))', output.getvalue())
        self.assertIn('Warning: The process imports model SM_LQs', errors.getvalue())

        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(main(['prepare', str(source), '-o', str(self.root / 'production')]), 0)
        self.assertIn('Warning: The process imports model SM_LQs', errors.getvalue())

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(['create', str(self.root / 'cli-lq'), '--process', LQ]), 0)
        self.assertIn('Note: The process imports model SM_LQs', output.getvalue())


if __name__ == '__main__':
    unittest.main()
