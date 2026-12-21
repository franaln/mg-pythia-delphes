"""HepMC events that no job returns are deleted by MadGraph, not compressed."""
from pathlib import Path
import io
import tempfile
import unittest
from contextlib import redirect_stdout

from mgpd.preparation import drop_unrequested_hepmc
from mgpd.templates import _resource

import test_cores_gridpack as cores


def hepmc_settings(text):
    return [line.split('=', 1)[1].strip() for line in text.splitlines()
            if line.strip().lower().startswith('hepmcoutput:file')]


class DropUnrequestedHepmcTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.card = Path(self.tmp.name) / 'pythia8_card.dat'
        self.packaged = _resource('cards/pythia8_card.dat').read_text()

    def drop(self, text, outputs):
        self.card.write_text(text)
        with redirect_stdout(io.StringIO()):
            changed = drop_unrequested_hepmc(self.card, outputs)
        return changed, self.card.read_text()

    def test_packaged_card_switches_to_autoremove_when_hepmc_is_not_requested(self):
        self.assertEqual(hepmc_settings(self.packaged), ['auto'])
        changed, text = self.drop(self.packaged, ['lhe', 'root', 'lhco', 'log'])
        self.assertTrue(changed)
        self.assertEqual(hepmc_settings(text), ['autoremove'])
        # Every other line of the card is unchanged.
        others = [line for line in text.splitlines()
                  if not line.lower().startswith('hepmcoutput:file') and not line.startswith('! mgpd:')]
        self.assertEqual(others, [line for line in self.packaged.splitlines()
                                  if not line.lower().startswith('hepmcoutput:file')])

    def test_requested_hepmc_keeps_the_card(self):
        for outputs in (['lhe', 'hepmc'], ['root', 'hepmc0'], ['all']):
            with self.subTest(outputs=outputs):
                changed, text = self.drop(self.packaged, outputs)
                self.assertFalse(changed)
                self.assertEqual(text, self.packaged)

    def test_explicit_user_setting_is_kept(self):
        for value in ('hepmc', 'fifo', 'autoremove', '/dev/null'):
            with self.subTest(value=value):
                card = f'Main:numberOfEvents = -1\nHEPMCoutput:file = {value}\n'
                changed, text = self.drop(card, ['root'])
                self.assertFalse(changed)
                self.assertEqual(text, card)

    def test_absent_setting_means_auto(self):
        changed, text = self.drop('Main:numberOfEvents = -1\n', ['root'])
        self.assertTrue(changed)
        self.assertEqual(hepmc_settings(text), ['autoremove'])
        self.assertTrue(text.startswith('Main:numberOfEvents = -1\n'))

    def test_trailing_comment_is_kept(self):
        changed, text = self.drop('HEPMCoutput:file = auto ! keep me\n', ['root'])
        self.assertTrue(changed)
        self.assertIn('HEPMCoutput:file = autoremove ! keep me\n', text)


class PreparedPythiaCardTests(cores.Fixture):
    def pythia_config(self, outputs):
        config = self.config(outputs=outputs)
        (self.root / 'pythia8_card.dat').write_text(_resource('cards/pythia8_card.dat').read_text())
        config['cards']['pythia'] = str(self.root / 'pythia8_card.dat')
        (self.root / 'delphes_card.dat').write_text('delphes card\n')
        config['cards']['delphes'] = str(self.root / 'delphes_card.dat')
        return config

    def frozen_card(self, production):
        return cores.read_member(Path(production.output_dir) / 'run_sample.tar.gz', 'cards/pythia8_card.dat')

    def test_frozen_card_deletes_unrequested_hepmc(self):
        production = self.prepare(self.pythia_config(['lhe', 'root', 'lhco']))
        self.assertEqual(hepmc_settings(self.frozen_card(production)), ['autoremove'])
        # The source card is not modified.
        self.assertEqual(hepmc_settings((self.root / 'pythia8_card.dat').read_text()), ['auto'])

    def test_frozen_card_keeps_hepmc_when_any_job_returns_it(self):
        for name, outputs in (('hepmc', ['root', 'hepmc']), ('hepmc0', ['root', 'hepmc0'])):
            with self.subTest(outputs=outputs):
                production = self.prepare(self.pythia_config(outputs), name)
                self.assertEqual(hepmc_settings(self.frozen_card(production)), ['auto'])


class GridpackPythiaCardTests(cores.Fixture):
    def test_gridpack_event_production_card_deletes_unrequested_hepmc(self):
        production = self.prepare(cores.GridpackTests.gridpack_config(self))
        card = cores.read_member(Path(production.output_dir) / 'run_events.tar.gz', 'cards/pythia8_card.dat')
        self.assertTrue(card.startswith('pythia card\n'))
        self.assertEqual(hepmc_settings(card), ['autoremove'])


if __name__ == '__main__':
    unittest.main()
