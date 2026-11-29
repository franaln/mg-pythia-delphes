"""output/launch commands supplied by users must not duplicate the generated ones."""
import io
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout

from mgpd.config import validate_config
from mgpd.preparation import prepare_production

from image_fixtures import installed_image


class MadGraphCommandTests(unittest.TestCase):
    def setUp(self):
        installed_image(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'run_card.dat').write_text('')

    def config(self, process='import model sm\ngenerate p p > e+ e-\n'):
        return {'run': {'name': 'sample', 'mode': 'condor', 'image': 'mg-pythia-delphes-latest',
                        'njobs': 1, 'outputs': ['lhe']},
                'process': process, 'cards': {'run': str(self.root / 'run_card.dat')}}

    def test_process_block_rejects_output_and_launch(self):
        for line in ('output my_process', 'output RUN -nojpeg', '  OUTPUT RUN', 'launch', 'launch my_process -f'):
            with self.subTest(line=line):
                config = self.config(f'import model sm\ngenerate p p > e+ e-\n{line}\n')
                with self.assertRaisesRegex(ValueError, 'line 3: ' + line.strip()) as raised:
                    validate_config(config)
                self.assertIn('Remove those lines', str(raised.exception))
                with self.assertRaises(ValueError), redirect_stdout(io.StringIO()):
                    prepare_production(config, self.root / 'production')
                self.assertFalse((self.root / 'production').exists())

    def test_similar_words_and_comments_are_allowed(self):
        validate_config(self.config('import model sm\n# output old_dir\ngenerate p p > e+ e- # launch later\n'
                                    'define outputs = e+ e-\n'))

    def test_process_card_from_madgraph_is_reported_by_name(self):
        card = self.root / 'proc_card_mg5.dat'
        card.write_text('import model sm\ngenerate p p > e+ e-\noutput PROC_sm_0 -nojpeg\n')
        config = self.config()
        del config['process']
        config['cards']['proc'] = str(card)
        with self.assertRaisesRegex(ValueError, r'proc_card_mg5\.dat.*line 3: output PROC_sm_0 -nojpeg'):
            validate_config(config)
        card.write_text('import model sm\ngenerate p p > e+ e-\n')
        validate_config(config)

    def test_complete_run_files_need_exactly_one_output_run(self):
        source = self.root / 'input'
        source.mkdir()
        config = self.config()
        del config['process'], config['cards']
        config['input_dir'] = 'input'
        for text, valid in [('output RUN\nlaunch RUN\ndone\n', True),
                            ('output RUN -nojpeg\nlaunch RUN\ndone\n', True),
                            ('output proc\noutput RUN\nlaunch RUN\ndone\n', False),
                            ('output OTHER\nlaunch OTHER\ndone\n', False),
                            ('launch RUN\ndone\n', False)]:
            with self.subTest(text=text):
                (source / 'run.mg5').write_text(text)
                if valid:
                    validate_config(config, base_directory=self.root)
                else:
                    with self.assertRaisesRegex(ValueError, 'exactly one "output RUN"'):
                        validate_config(config, base_directory=self.root)


if __name__ == '__main__':
    unittest.main()
