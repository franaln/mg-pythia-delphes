"""'add model' in read-only images: write to the job directory, keep the restriction."""
import contextlib
import io
import tempfile
import unittest
from importlib import resources
from pathlib import Path

from mgpd.config import config_warnings, imported_model, write_added_models_locally
from mgpd.preparation import prepare_production


def rewrite(*lines):
    return write_added_models_locally('\n'.join(lines) + '\n')[0].splitlines()


class RewriteTests(unittest.TestCase):
    def test_writes_locally_and_imports_with_the_restriction(self):
        cases = [
            ('import model sm-lepton_masses', './sm__X', './sm__X-lepton_masses'),
            ('import sm-lepton_masses', './sm__X', './sm__X-lepton_masses'),
            ('import model sm', './sm__X', './sm__X'),
            ('import model ./models/my-full', './my__X', './my__X-full'),
            ('import model ./my-models/sm', './sm__X', './sm__X'),
            ('define p = p b', './sm__X', './sm__X'),  # MadGraph starts with sm
        ]
        for first, output, model in cases:
            for added in ('X', './other/X', 'X/'):
                with self.subTest(first=first, added=added):
                    self.assertEqual(rewrite(first, f'add model {added}', 'generate p p > z'),
                                     [first, f'add model {added} --output={output}',
                                      f'import model {model}', 'generate p p > z'])

    def test_keeps_options_and_ignores_comments(self):
        self.assertEqual(rewrite('import model sm-full --modelname', '  add model X --keep_decay # why'),
                         ['import model sm-full --modelname', '  add model X --keep_decay --output=./sm__X',
                          '  import model ./sm__X-full --modelname'])

    def test_several_models_accumulate(self):
        self.assertEqual(rewrite('import model sm-no_b_mass', 'add model A', 'add model B')[1:],
                         ['add model A --output=./sm__A', 'import model ./sm__A-no_b_mass',
                          'add model B --output=./sm__A__B', 'import model ./sm__A__B-no_b_mass'])

    def test_leaves_everything_else_unchanged(self):
        for text in ('import model sm-full\nadd process p p > z\n# add model X\ngenerate p p > w+',
                     'import model sm-full\nadd model X --output=./tmp\nimport ./tmp-full\n',
                     'import model --last\nadd model X\n', 'add model X --fock_states_only\n',
                     'import command file\ngenerate p p > z\n'):
            with self.subTest(text=text):
                self.assertEqual(write_added_models_locally(text), (text, []))

    def test_import_without_format_is_a_model(self):
        self.assertEqual(imported_model('import ./tmp-full\n'), './tmp-full')
        self.assertEqual(imported_model('import command file\nimport model_v4 mssm\n'), 'sm')

    def test_an_added_model_is_not_plain_sm(self):
        self.assertEqual(imported_model('import model sm\nadd model X\ngenerate p p > z\n'), './sm__X')
        self.assertEqual(imported_model('import model sm\nadd model X --output=./tmp\n'), './tmp')


class WarningTests(unittest.TestCase):
    def test_bundled_param_card_does_not_match_an_added_model(self):
        config = {'process': 'import model sm\nadd model X\ngenerate p p > z\n',
                  'cards': {'run': 'run_card.dat', 'param': str(resources.files('mgpd') / 'data/cards/param_card.dat')}}
        warnings = config_warnings(config)
        self.assertEqual(len(warnings), 1)
        self.assertIn('imports model ./sm__X, but cards.param', warnings[0])

    def test_warns_only_when_output_drops_a_restriction(self):
        add = 'add model X --output=./tmp\n'
        for text, expected in (
                (f'import model sm-lepton_masses\n{add}generate p p > z\n', 1),
                (f'import model sm-lepton_masses\n{add}import ./tmp-lepton_masses\ngenerate p p > z\n', 0),
                (f'import model sm\n{add}generate p p > z\n', 0),
                ('import model sm-lepton_masses\nadd model X\ngenerate p p > z\n', 0)):
            with self.subTest(text=text):
                warnings = config_warnings({'process': text, 'cards': {'run': 'run_card.dat'}})
                self.assertEqual(len(warnings), expected)
                if expected:
                    self.assertIn('import model ./tmp-lepton_masses', warnings[0])


class PreparationTests(unittest.TestCase):
    def test_prepared_run_uses_the_local_model_for_process_and_proc_card(self):
        process = 'import model sm-lepton_masses\nadd model X\ngenerate p p > ta+ ta-\n'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'run_card.dat').write_text('100 = nevents\n')
            (root / 'proc.dat').write_text(process)
            (root / 'image.sif').write_text('image')
            for name, extra in (('inline', {'process': process}), ('card', {})):
                cards = {'run': str(root / 'run_card.dat')}
                if name == 'card':
                    cards['proc'] = str(root / 'proc.dat')
                config = {'run': {'name': name, 'mode': 'local-apptainer', 'image': str(root / 'image.sif'),
                                  'nevents': 10, 'njobs': 1, 'outputs': ['lhe']},
                          'cards': cards, 'options': {'seed': 5}, **extra}
                output = io.StringIO()
                with self.subTest(name=name), contextlib.redirect_stdout(output):
                    prepare_production(config, root / name)
                run = next((root / name).glob('run_*/run.mg5')).read_text()
                self.assertIn('add model X --output=./sm__X\nimport model ./sm__X-lepton_masses\n'
                              'generate p p > ta+ ta-\n', run)
                self.assertIn('replacing "add model X"', output.getvalue())
                self.assertEqual((root / 'proc.dat').read_text(), process)


if __name__ == '__main__':
    unittest.main()
