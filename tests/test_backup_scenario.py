import unittest

from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY
from tests.test_operator import OperatorSetup


class BackupScenarioTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def test_backup_review_fixture_replays_through_real_actions(self):
        steps = load_steps(FIXTURE_DIRECTORY / 'backup-review.json')
        result = play(self.app, steps)
        self.assertEqual(result['passed'], len(steps))
        verdict = result['steps'][2]['result']
        self.assertIsNone(verdict['backup_board'])
        self.assertEqual({r['reason'] for r in verdict['rejections']}, {'below_quorum'})
        # The retry step must report the cached verdict rather than a new judgment.
        self.assertFalse(result['steps'][3]['result']['judged_now'])
        readback = result['steps'][4]['result']
        self.assertTrue(readback['closed'])
        self.assertEqual(len(readback['cards']), 3)
        self.assertTrue(all(card['pending'] == 99 for card in readback['cards']))
