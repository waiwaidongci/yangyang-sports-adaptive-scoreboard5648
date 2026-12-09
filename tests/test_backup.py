import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError

BOARDS = ['board-a', 'board-b', 'board-c']  # 甲 / 乙 / 丙


class BackupReviewTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'backup.db', workflow.configure,
                               workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def invoke(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def open(self, review='round-1', **overrides):
        data = {'review': review, 'scope': 'venue', 'opened_at': 0, 'cutoff': 100,
                'wait_budget': 30, 'probes_per_board': 100, 'boards': BOARDS}
        data.update(overrides)
        return self.invoke('open-backup-review', data)

    def answer(self, review, board, probes, received_at):
        self.invoke('record-backup-receipt',
                    {'review': review, 'receipts': [
                        {'board': board, 'probe': probe, 'received_at': received_at}
                        for probe in probes]})

    def canonical(self, review='round-1'):
        # 甲: 30 answered at 5s, 70 unanswered; 乙: 90 answered at 20s, 10 unanswered;
        # 丙: all 100 answered at 40s.
        self.open(review)
        self.answer(review, 'board-a', range(1, 31), 5)
        self.answer(review, 'board-b', range(1, 91), 20)
        self.answer(review, 'board-c', range(1, 101), 40)

    def card(self, result, board):
        cards = result['cards'] if 'cards' in result else result['boards']
        return next(card for card in cards if card['board'] == board)

    def test_canonical_three_board_adjudication(self):
        self.canonical()
        judgment = self.invoke('adjudicate-backup-review', {'review': 'round-1', 'at': 100})
        self.assertTrue(judgment['judged_now'])
        self.assertEqual(judgment['backup_board'], 'board-b')
        a, b, c = (self.card(judgment, name) for name in BOARDS)
        self.assertEqual((a['on_time'], a['late'], a['pending']), (30, 0, 70))
        self.assertFalse(a['eligible'])
        self.assertEqual(a['reason'], 'below_quorum')
        # 乙 still has ten unanswered probes but is not disqualified for them.
        self.assertEqual((b['on_time'], b['late'], b['pending']), (90, 0, 10))
        self.assertTrue(b['eligible'])
        self.assertEqual(b['max_on_time_latency'], 20)
        # 丙 answered every probe, yet loses on the wait budget alone.
        self.assertEqual((c['on_time'], c['late'], c['pending']), (100, 0, 0))
        self.assertFalse(c['eligible'])
        self.assertEqual(c['reason'], 'wait_exceeded')
        self.assertEqual({(r['board'], r['reason']) for r in judgment['rejections']},
                         {('board-a', 'below_quorum'), ('board-c', 'wait_exceeded')})
        self.assertEqual(judgment['wait_budget'], 30)
        self.assertEqual(judgment['quorum'], 51)

    def test_pending_receipts_are_never_completed_evidence(self):
        self.open('pending-round')
        self.answer('pending-round', 'board-a', range(1, 31), 5)
        state = self.invoke('read-backup-review', {'review': 'pending-round'})
        a = self.card(state, 'board-a')
        self.assertEqual(a['on_time'], 30)
        self.assertEqual(a['pending'], 70)
        self.assertEqual(a['probes'], 100)
        receipts = self.invoke('read-backup-receipts',
                               {'review': 'pending-round', 'board': 'board-a', 'limit': 100})
        states = {item['state'] for item in receipts['items']}
        self.assertEqual(states, {'pending', 'on_time'})

    def test_same_review_retry_returns_one_judgment(self):
        self.canonical()
        first = self.invoke('adjudicate-backup-review', {'review': 'round-1', 'at': 100})
        second = self.invoke('adjudicate-backup-review', {'review': 'round-1', 'at': 130})
        self.assertTrue(first['judged_now'])
        self.assertFalse(second['judged_now'])
        payload = lambda result: {key: value for key, value in result.items() if key != 'judged_now'}
        self.assertEqual(payload(second), payload(first))
        # A second stored judgment row must never appear.
        with self.app.storage.connection() as db:
            rows = db.execute('SELECT count(*) FROM backup_review WHERE review=?',
                              ('round-1',)).fetchone()[0]
            stored = db.execute('SELECT judgment, judged_at FROM backup_review WHERE review=?',
                                ('round-1',)).fetchone()
        self.assertEqual(rows, 1)
        self.assertEqual(stored['judged_at'], 100)

    def test_replacement_batch_requires_a_new_review(self):
        self.open()
        with self.assertRaises(ServiceError) as raised:
            self.open()
        self.assertEqual(raised.exception.code, 'review_exists')
        self.open('round-2', opened_at=200, cutoff=300)
        rounds = self.invoke('read-backup-review', {'review': 'round-2'})
        self.assertEqual(rounds['opened_at'], 200)

    def test_adjudication_is_blocked_before_cutoff(self):
        self.canonical()
        with self.assertRaises(ServiceError) as raised:
            self.invoke('adjudicate-backup-review', {'review': 'round-1', 'at': 99})
        self.assertEqual(raised.exception.code, 'review_still_open')

    def test_late_receipt_does_not_change_the_issued_judgment(self):
        self.canonical()
        first = self.invoke('adjudicate-backup-review', {'review': 'round-1', 'at': 100})
        # A previously unanswered probe of 甲 arrives after the cutoff.
        recorded = self.invoke('record-backup-receipt', {'review': 'round-1', 'receipts': [
            {'board': 'board-a', 'probe': 31, 'received_at': 140}]})
        self.assertEqual(recorded['late'], 1)
        self.assertEqual(recorded['on_time'], 220)
        again = self.invoke('adjudicate-backup-review', {'review': 'round-1', 'at': 160})
        self.assertFalse(again['judged_now'])
        # The frozen judgment is untouched: 甲's on-time count and the winner stay as decided.
        self.assertEqual(again['backup_board'], first['backup_board'])
        frozen_a = self.card(again, 'board-a')
        self.assertEqual(frozen_a['on_time'], 30)
        self.assertEqual(frozen_a['late'], 0)
        # The live board reflects the late arrival without turning it into completed evidence.
        live = self.invoke('read-backup-review', {'review': 'round-1'})
        live_a = self.card(live, 'board-a')
        self.assertEqual((live_a['on_time'], live_a['late'], live_a['pending']), (30, 1, 69))
        # The late entry is visible as such on the receipt ledger.
        ledger = self.invoke('read-backup-receipts',
                             {'review': 'round-1', 'board': 'board-a', 'probe': 31})
        self.assertEqual(ledger['items'][0]['state'], 'late')

    def test_late_feedback_is_carried_into_the_next_review_only(self):
        self.canonical()
        self.invoke('adjudicate-backup-review', {'review': 'round-1', 'at': 100})
        self.answer('round-1', 'board-b', range(91, 94), 140)  # three late arrivals
        self.open('round-2', opened_at=200, cutoff=300, prior_review='round-1')
        next_round = self.invoke('read-backup-review', {'review': 'round-2'})
        self.assertEqual(next_round['inherited_late_feedback'],
                         {'prior_review': 'round-1', 'late_receipts': {'board-b': 3}})
        # The new batch starts with its own pending probes.
        self.assertEqual({card['board']: card['pending'] for card in next_round['cards']},
                         {name: 100 for name in BOARDS})
        with self.assertRaises(ServiceError) as raised:
            self.open('round-3', scope='other-venue', opened_at=400, cutoff=500,
                      prior_review='round-1')
        self.assertEqual(raised.exception.code, 'prior_review_scope')

    def test_duplicate_receipt_is_idempotent_and_rewrite_rejected(self):
        self.open('dup-round')
        payload = {'review': 'dup-round', 'receipts': [
            {'board': 'board-b', 'probe': 1, 'received_at': 20}]}
        first = self.invoke('record-backup-receipt', payload)
        second = self.invoke('record-backup-receipt', payload)
        self.assertEqual((first['recorded'], first['reused']), (1, 0))
        self.assertEqual((second['recorded'], second['reused']), (0, 1))
        with self.assertRaises(ServiceError) as raised:
            self.invoke('record-backup-receipt', {'review': 'dup-round', 'receipts': [
                {'board': 'board-b', 'probe': 1, 'received_at': 25}]})
        self.assertEqual(raised.exception.code, 'receipt_clash')

    def test_transport_idempotency_key_replays_the_same_ingest(self):
        self.open('key-round')
        payload = {'review': 'key-round', 'receipts': [
            {'board': 'board-b', 'probe': 7, 'received_at': 20}]}
        first, replayed_one = self.app.dispatch('record-backup-receipt', payload, 'key-7')
        second, replayed_two = self.app.dispatch('record-backup-receipt', payload, 'key-7')
        self.assertFalse(replayed_one)
        self.assertTrue(replayed_two)
        self.assertEqual(second, first)

    def test_unknown_review_board_and_probe_are_rejected(self):
        self.open('unknown-round')
        with self.assertRaises(ServiceError) as raised:
            self.invoke('record-backup-receipt', {'review': 'missing', 'receipts': [
                {'board': 'board-a', 'probe': 1, 'received_at': 5}]})
        self.assertEqual(raised.exception.code, 'unknown_review')
        with self.assertRaises(ServiceError) as raised:
            self.invoke('record-backup-receipt', {'review': 'unknown-round', 'receipts': [
                {'board': 'board-x', 'probe': 1, 'received_at': 5}]})
        self.assertEqual(raised.exception.code, 'unknown_board')
        with self.assertRaises(ServiceError) as raised:
            self.invoke('record-backup-receipt', {'review': 'unknown-round', 'receipts': [
                {'board': 'board-a', 'probe': 101, 'received_at': 5}]})
        self.assertEqual(raised.exception.code, 'invalid_action_input')

    def test_default_and_custom_quorum_and_budget(self):
        opened = self.open('defaults')
        self.assertEqual((opened['quorum'], opened['wait_budget']), (51, 30))
        custom = self.open('strict', probes_per_board=10, quorum=9, wait_budget=10)
        self.assertEqual((custom['quorum'], custom['wait_budget']), (9, 10))
        with self.assertRaises(ServiceError) as raised:
            self.open('bad-cutoff', opened_at=100, cutoff=90)
        self.assertEqual(raised.exception.code, 'invalid_action_input')
        with self.assertRaises(ServiceError):
            self.open('bad-quorum', probes_per_board=10, quorum=11)

    def test_no_eligible_board_adjudicates_to_none_with_reasons(self):
        self.open('none-round')
        # Only a minority answers everywhere, and the few answers are already slow.
        self.answer('none-round', 'board-a', range(1, 11), 5)
        self.answer('none-round', 'board-b', range(1, 11), 35)
        judgment = self.invoke('adjudicate-backup-review', {'review': 'none-round', 'at': 100})
        self.assertIsNone(judgment['backup_board'])
        self.assertEqual(len(judgment['rejections']), 3)
        self.assertTrue(all(r['reason'] == 'below_quorum' for r in judgment['rejections']))

    def test_receipt_ledger_paginates_and_classifies(self):
        self.canonical()
        page = self.invoke('read-backup-receipts', {'review': 'round-1', 'limit': 150})
        self.assertEqual(len(page['items']), 150)
        self.assertEqual(page['next'], {'after_board': 'board-b', 'after_probe': 50})
        rest = self.invoke('read-backup-receipts', {'review': 'round-1', 'limit': 500,
                                                    **page['next']})
        self.assertEqual(len(rest['items']), 150)
        self.assertIsNone(rest['next'])

    def test_three_hundred_receipt_lookups_stay_under_two_seconds(self):
        self.canonical()
        # 300 individual keyed reads (three boards x one hundred probes) on the ledger.
        start = time.perf_counter()
        for board in BOARDS:
            for probe in range(1, 101):
                self.invoke('read-backup-receipts',
                            {'review': 'round-1', 'board': board, 'probe': probe})
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 2.0)
        with self.app.storage.connection() as db:
            indexes = {row[1] for row in db.execute('PRAGMA index_list(backup_receipt)')}
        self.assertIn('backup_receipt_review_board', indexes)

    def test_actions_are_registered_and_replayable(self):
        for name in ('open-backup-review', 'record-backup-receipt', 'adjudicate-backup-review',
                     'read-backup-review', 'read-backup-receipts'):
            self.assertIn(name, workflow.ACTIONS)
        self.assertIn('open-backup-review', workflow.REPLAY_ACTIONS)
        self.assertIn('record-backup-receipt', workflow.REPLAY_ACTIONS)
        self.assertNotIn('adjudicate-backup-review', workflow.REPLAY_ACTIONS)


if __name__ == '__main__':
    unittest.main()
