"""Stage estimates from job stdout, using abridged real worker output.

The excerpts below keep, in order, real lines from mgpd worker stdout on
Jupiter (2026-11/12): a Condor ttbar job (image 3.5.6), a local MadSpin run
(3.3.2), a gridpack event job on 4 cores (3.5.6) and condor_tail of a running
loop-induced job (3.5.6). Scheduler queries and condor_tail are faked here.
"""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from mgpd.cli import main
from mgpd.condor import production_status
from mgpd.stages import detect_stage
from mgpd.storage import write_manifest

TTBAR_CONDOR = '''>>> Running run_mgpd_condor.sh with the following configuration:
> Preparing input files
> Runnning MG+Pythia+Delphes
output RUN
launch RUN
generate_events run_01
| 1. Choose the shower/hadronization program     shower = OFF               |
| 4. Decay onshell particles                    madspin = OFF               |
Set any switch explicitly (e.g. type 'shower=Pythia8' at the prompt)
|  3. pythia8 : pythia8_card.dat                             |
|  4. delphes : delphes_card.dat                             |
INFO: copy cards/pythia8_card.dat as pythia8_card.dat
survey  run_01
INFO: Running Survey
INFO: End survey
refine 1000
INFO: Refine results to 1000
INFO: Generating 1000.0 unweighted events.
refine 1000 --treshold=0.9
INFO: End Parton
decay_events -from_cards
INFO: Running Pythia8 [arXiv:1410.3012]
tail -f /var/lib/condor/execute/dir_285293/scratch/RUN/Events/run_01/ttbar_dimuon_pythia8.log
INFO: Pythia8 shower finished after 24 seconds.
INFO: Running Delphes
INFO: delphes done
Finished running MG+Pythia+Delphes, Wed Nov 25 09:32:40 -03 2026
> Preparing outputs
> Creating lhco output
Finished OK, Wed Nov 25 09:32:43 -03 2026
'''

MADSPIN_LOCAL = '''>>> Running run_mgpd_local.sh with the following configuration:
> Runnning MG+Pythia+Delphes
generate_events run_01
INFO: copy cards/madspin_card.dat as madspin_card.dat
survey  run_01
INFO: Running Survey
INFO: End survey
refine 100
INFO: Refine results to 100
INFO: End Parton
decay_events -from_cards
\x1b[1;34mINFO: Running MadSpin \x1b[0m
INFO: MadSpin Done
INFO: Running Pythia8 [arXiv:1410.3012]
'''

GRIDPACK_EVENTS = '''>>> Running run_mgpd_condor.sh with the following configuration:
> Preparing input files
> Runnning MG+Pythia+Delphes
generate 2000 events
INFO: Generating 2000.0 unweighted events.
decay_events -from_cards
INFO: Running Pythia8 [arXiv:1410.3012]
Splitting .lhe event file for PY8 parallelization...
Pythia8 shower jobs: 1 Idle, 3 Running, 0 Done [0 second]
Pythia8 shower jobs: 0 Idle, 2 Running, 2 Done [9 seconds]
'''

# condor_tail -maxbytes 16384 of a running job: the first line is cut.
REFINE_TAIL = '''ng 100000.0 unweighted events.
INFO: End survey
refine 100000
INFO: Refine results to 100000
INFO: Generating 100000.0 unweighted events.
INFO: need to improve 4 channels
- Current estimate of cross-section: 0.06323783 +- 0.0003748613416812142
INFO:  Idle: 3,  Running: 4,  Completed: 0 [ current time: 02h54 ]
INFO:  Idle: 3,  Running: 4,  Completed: 1 [  20m 30s  ]
INFO: P0_gg_hh/G1 is at 3174/59690 (5.3%) event. Resubmit 3 job at iteration 1.
INFO:  Idle: 4,  Running: 4,  Completed: 15 [  26h 16m  ]
'''


def prefix(text, last_line):
    lines = text.splitlines()
    return '\n'.join(lines[:lines.index(last_line) + 1])


class DetectStageTests(unittest.TestCase):
    def test_standard_condor_job_passes_through_every_stage_in_order(self):
        cases = [('> Preparing input files', 'preparation', False),
                 ("Set any switch explicitly (e.g. type 'shower=Pythia8' at the prompt)", 'madgraph_setup', False),
                 ('|  3. pythia8 : pythia8_card.dat                             |', 'madgraph_setup', False),
                 ('INFO: Running Survey', 'survey', False), ('INFO: End survey', 'survey', True),
                 ('INFO: Generating 1000.0 unweighted events.', 'event_generation', False),
                 ('INFO: End Parton', 'event_generation', True),
                 ('decay_events -from_cards', 'event_generation', True),
                 ('INFO: Running Pythia8 [arXiv:1410.3012]', 'pythia8', False),
                 ('INFO: Pythia8 shower finished after 24 seconds.', 'pythia8', True),
                 ('INFO: Running Delphes', 'delphes', False),
                 ('> Creating lhco output', 'outputs', False),
                 ('Finished OK, Wed Nov 25 09:32:43 -03 2026', 'finished', False)]
        for line, stage, finished in cases:
            with self.subTest(line=line):
                result = detect_stage(prefix(TTBAR_CONDOR, line))
                self.assertEqual((result['stage'], result['step_finished']), (stage, finished))
                self.assertTrue(result['estimated'])

    def test_madspin_with_terminal_colours_and_gridpack_shower_progress(self):
        result = detect_stage(prefix(MADSPIN_LOCAL, '\x1b[1;34mINFO: Running MadSpin \x1b[0m'))
        self.assertEqual(result['stage'], 'madspin')
        self.assertEqual(result['signal'], 'INFO: Running MadSpin')
        self.assertEqual(detect_stage(MADSPIN_LOCAL)['stage'], 'pythia8')

        self.assertEqual(detect_stage(prefix(GRIDPACK_EVENTS, 'generate 2000 events'))['stage'], 'event_generation')
        result = detect_stage(GRIDPACK_EVENTS)
        self.assertEqual(result['stage'], 'pythia8')
        self.assertEqual(result['progress'], {'idle': 0, 'running': 2, 'completed': 2, 'time': '9 seconds',
                                              'line': 'Pythia8 shower jobs: 0 Idle, 2 Running, 2 Done [9 seconds]'})

    def test_refine_progress_from_a_truncated_tail(self):
        result = detect_stage(REFINE_TAIL, truncated=True)
        self.assertEqual(result['stage'], 'event_generation')
        self.assertEqual(result['signal'], 'INFO: Generating 100000.0 unweighted events.')
        self.assertEqual(result['progress']['completed'], 15)
        self.assertEqual(result['progress']['time'], '26h 16m')
        # The cut first line is not used as evidence.
        self.assertEqual(result['lines_scanned'], len(REFINE_TAIL.splitlines()) - 1)

    def test_progress_attaches_only_to_its_stage_and_never_identifies_one(self):
        only_progress = '\n'.join(REFINE_TAIL.splitlines()[-4:])
        result = detect_stage(only_progress)
        self.assertEqual((result['stage'], result['progress']), ('unknown', None))
        self.assertEqual(result['reason'], 'No stage signal in the inspected output')
        mixed = 'INFO: Running Pythia8 [arXiv:1410.3012]\nINFO:  Idle: 3,  Running: 4,  Completed: 1 [  20m 30s  ]\n'
        self.assertIsNone(detect_stage(mixed)['progress'])
        # A new stage resets the progress of the previous one.
        self.assertIsNone(detect_stage(GRIDPACK_EVENTS + 'INFO: Running Delphes\n')['progress'])

    def test_error_lines_are_reported_and_unknown_without_output(self):
        text = (TTBAR_CONDOR.split('INFO: Running Survey')[0]
                + 'Command "generate_events run_01" interrupted with error:\n'
                + 'ERROR: MadSpin was requested but produced no decayed events\n')
        result = detect_stage(text)
        self.assertEqual(result['stage'], 'survey')
        self.assertEqual(result['error_lines'], ['Command "generate_events run_01" interrupted with error:',
                                                 'ERROR: MadSpin was requested but produced no decayed events'])
        self.assertEqual(detect_stage('')['reason'], 'No output available')
        self.assertEqual(detect_stage('x' * 5000)['signal'], None)


class StatusStagesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def manifest(self, count=3, tagged=True, mode='condor'):
        write_manifest(self.root, {
            'schema_version': 2, 'production_id': 'a' * 32, 'mode': mode, 'state': 'submitted',
            'jobs': [{'job_id': f'sample_{i}', 'sample': 'sample'} for i in range(count)],
            'submission': {'identity_tagged': tagged, 'jobs': [
                {'job_id': f'sample_{i}', 'sample': 'sample', 'scheduler_id': f'123.{i}'} for i in range(count)]}})

    def fake(self, queue, tails):
        calls = []

        def run(argv, **options):
            calls.append(argv)
            if argv[0] == 'condor_q':
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(queue), stderr='')
            if argv[0] == 'condor_history':
                return subprocess.CompletedProcess(argv, 0, stdout='[]', stderr='')
            if argv[0] == 'condor_tail':
                outcome = tails[argv[-1]]
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
            raise AssertionError(argv)
        return run, calls

    def ad(self, index, status, **extra):
        return dict(ClusterId=123, ProcId=index, JobStatus=status, MGProductionId='a' * 32,
                    MGJobId=f'sample_{index}', **extra)

    def tail(self, text, code=0, stderr=''):
        return subprocess.CompletedProcess([], code, stdout=text, stderr=stderr)

    def test_only_running_queued_jobs_are_tailed_and_failures_stay_estimates(self):
        self.manifest()
        queue = [self.ad(0, 2), self.ad(1, 2), self.ad(2, 5, HoldReason='disk')]
        run, calls = self.fake(queue, {'123.0': self.tail(REFINE_TAIL),
                                       '123.1': self.tail('', 1, 'No such job: 123.1')})
        with patch.object(subprocess, 'run', side_effect=run):
            status = production_status(self.root, stages=True)
        tails = [argv for argv in calls if argv[0] == 'condor_tail']
        self.assertEqual(tails, [['condor_tail', '-maxbytes', '16384', '123.0'],
                                 ['condor_tail', '-maxbytes', '16384', '123.1']])
        jobs = status['jobs']
        self.assertEqual([job['state'] for job in jobs], ['running', 'running', 'held'])
        self.assertEqual(jobs[0]['stage']['stage'], 'event_generation')
        self.assertEqual(jobs[1]['stage']['stage'], 'unknown')
        self.assertIn('No such job: 123.1', jobs[1]['stage']['error'])
        self.assertNotIn('stage', jobs[2])
        self.assertEqual(status['query_errors'], [])
        self.assertEqual(status['state'], 'held')
        self.assertEqual((status['stages']['checked'], status['stages']['skipped']), (2, 0))

    def test_without_stages_no_tail_is_run_and_output_is_unchanged(self):
        self.manifest()
        run, calls = self.fake([self.ad(i, 2) for i in range(3)], {})
        with patch.object(subprocess, 'run', side_effect=run):
            status = production_status(self.root)
        self.assertFalse([argv for argv in calls if argv[0] == 'condor_tail'])
        self.assertNotIn('stages', status)
        self.assertFalse(any('stage' in job for job in status['jobs']))

    def test_job_limit_legacy_submissions_and_local_productions(self):
        from mgpd.condor import add_job_stages
        self.manifest()
        run, calls = self.fake([self.ad(i, 2) for i in range(3)], {f'123.{i}': self.tail(TTBAR_CONDOR) for i in range(3)})
        with patch.object(subprocess, 'run', side_effect=run):
            status = production_status(self.root)
            add_job_stages(status, limit=2)
        self.assertEqual([job['stage']['stage'] for job in status['jobs']], ['finished', 'finished', 'unknown'])
        self.assertIn('limit reached', status['jobs'][2]['stage']['reason'])

        self.manifest(tagged=False)
        run, calls = self.fake([dict(self.ad(i, 2), MGProductionId=None) for i in range(3)], {})
        with patch.object(subprocess, 'run', side_effect=run):
            status = production_status(self.root, stages=True)
        self.assertFalse([argv for argv in calls if argv[0] == 'condor_tail'])
        self.assertTrue(all('Legacy submission' in job['stage']['reason'] for job in status['jobs']))

        self.manifest(mode='local-apptainer')
        with patch.object(subprocess, 'run') as query:
            status = production_status(self.root, stages=True)
        query.assert_not_called()
        self.assertIn('only estimated for running Condor jobs', status['stages']['note'])

    def test_cli_text_and_json_report_the_same_estimate(self):
        self.manifest(count=1)
        run, _ = self.fake([self.ad(0, 2)], {'123.0': self.tail(REFINE_TAIL)})
        outputs = []
        for extra in ([], ['--json']):
            output = io.StringIO()
            with patch.object(subprocess, 'run', side_effect=run), redirect_stdout(output):
                self.assertEqual(main(['status', str(self.root), '--stages', *extra]), 0)
            outputs.append(output.getvalue())
        self.assertIn('running (stage: event_generation, jobs 15 done/4 running/4 idle [26h 16m], estimated)', outputs[0])
        self.assertIn('scheduler state is authoritative', outputs[0])
        report = json.loads(outputs[1])
        self.assertEqual(report['jobs'][0]['stage']['progress']['completed'], 15)

        run, _ = self.fake([self.ad(0, 2)], {'123.0': subprocess.TimeoutExpired('condor_tail', 10)})
        output = io.StringIO()
        with patch.object(subprocess, 'run', side_effect=run), redirect_stdout(output):
            self.assertEqual(main(['status', str(self.root), '--stages']), 0)
        self.assertIn('running (stage unknown: condor_tail failed:', output.getvalue())


if __name__ == '__main__':
    unittest.main()
