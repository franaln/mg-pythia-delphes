"""Execute generated local Bash with fake physics tools, checking LHCO behavior."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from mgpd.preparation import prepare_wrappers


class LocalLhcoTests(unittest.TestCase):
    def run_wrapper(self, outputs, converter, decayed=False, run_mg5=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        job = root / 'job with spaces'
        job.mkdir()
        tools = root / 'tools'
        tools.mkdir()
        run = 'run_01_decayed_1' if decayed else 'run_01'
        mg = tools / 'mg5_aMC'
        mg.write_text(f'#!/bin/bash\nmkdir -p RUN/Events/{run}\nprintf root > RUN/Events/{run}/sample_delphes_events.root\nprintf banner > RUN/Events/{run}/{run}_sample_banner.txt\n')
        mg.chmod(0o755)
        if converter is not None:
            tool = tools / 'root2lhco'
            tool.write_text('#!/bin/bash\n' + converter)
            tool.chmod(0o755)
        if run_mg5 is not None:
            (job / 'run.mg5').write_text(run_mg5)
        prepare_wrappers(root, {'job': ('sample', str(job))}, 'local-apptainer', outputs)
        env = dict(os.environ, MG_DIR='/unused', PATH=str(tools) + ':/usr/bin:/bin')
        result = subprocess.run(['bash', str(job / 'run_mgpd_local.sh'), 'sample', 'unused'],
                                cwd=job, env=env, capture_output=True, text=True)
        return result, job / 'RUN/Events' / run

    def test_requested_lhco_is_created_for_normal_and_madspin_runs(self):
        for decayed in (False, True):
            with self.subTest(decayed=decayed):
                result, events = self.run_wrapper(['root', 'lhco'], 'printf "0 1 0\\n" > "$2"\n', decayed)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((events / 'sample_delphes_events.lhco').read_text(), '# banner\n0 1 0\n')
                self.assertEqual((events / 'sample_delphes_events.root').read_text(), 'root')

    def test_failed_madspin_is_an_error(self):
        # MadGraph leaves an empty decayed directory, showers run_01 and exits 0.
        for switch in ('madspin=ON', ' MadSpin = onshell '):
            with self.subTest(switch=switch):
                result, events = self.run_wrapper(['root', 'lhco'], 'printf "0 1 0\\n" > "$2"\n',
                                                  run_mg5=f'launch RUN\n{switch}\ndone\n')
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn('ERROR: MadSpin was requested but produced no decayed events', result.stderr)
                self.assertNotIn('Finished running', result.stdout)
                self.assertTrue((events / 'sample_delphes_events.root').exists())
                self.assertFalse(list(events.glob('*.lhco')))

    def test_no_converter_needed_when_lhco_not_requested(self):
        result, events = self.run_wrapper(['root', 'lhe'], None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(list(events.glob('*.lhco')))

    def test_failed_converter_warns_and_preserves_root(self):
        for converter, message in ((None, 'unavailable'), ('exit 42\n', 'root2lhco failed'),
                                   ('exit 0\n', 'no LHCO output'), (': > "$2"\n', 'no LHCO output')):
            with self.subTest(converter=converter):
                result, events = self.run_wrapper(['lhco'], converter)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertIn('WARNING:', result.stderr)
                self.assertFalse(list(events.glob('*.lhco')))
                self.assertTrue((events / 'sample_delphes_events.root').exists())
