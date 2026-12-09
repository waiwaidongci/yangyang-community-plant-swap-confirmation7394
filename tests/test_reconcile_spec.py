"""Regression coverage for the shift reconciliation brief.

The story in the task statement maps to these contracts:

* a cumulative ``confirmed`` total of five followed by a report of three must
  make the handover diagnosis report a violation instead of staying normal;
* two transcribed ledgers with at least one correct copy per cell are adjudicated
  against the immutable original tickets into one unique whole-shift account;
* the verification plan switches order (换单) when one plan dominates on
  ticket flips and retained staff (93/100 one-ticket shifts; 4 vs 3 tickets);
* two concurrent workers reconciling eight cells keep p95 replies under 80ms;
* late original-ticket credits carry saved hours to the next shift, and
  recovery from the original order never duplicates a refund.
"""
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from service.application import Application
from service.domain import reconcile, strategy, workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from tests import FIXTURE_DIRECTORY
from tests.test_operator import OperatorSetup


class CumulativeHandoverDiagnosisTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()

    def test_five_then_three_cumulative_swap_report_is_flagged(self):
        # The fixture's glasshouse-desk original ticket confirms five swaps.
        original = self.frames[0]
        self.assertEqual(original['payload']['confirmed'], 5)
        dropped = {**original, 'sequence': 2, 'at': 105,
                   'payload': {**original['payload'], 'confirmed': 3}}
        recorded = self.invoke('observe', dropped)
        self.assertEqual(recorded['recorded'], 'usable')

        result = self.invoke('diagnose-current-inputs', {**self.request, 'at': 106})
        self.assertEqual(result['violations'], 1)
        finding, = result['findings']
        self.assertEqual(finding['key'], self.base)
        self.assertEqual(finding['causes'], ['funnel_order'])
        self.assertEqual((finding['state'], finding['generation'],
                          finding['sequence'], finding['observed_at']),
                         ('fresh', 1, 2, 105))
        regression, = result['conservation']['regressions']
        self.assertEqual((regression['key'], regression['field'],
                          regression['current'], regression['previous_max']),
                         (self.base, 'confirmed', 3, 5))

    def test_corrected_later_ticket_clears_handover_diagnosis(self):
        original = self.frames[0]
        self.invoke('observe', {**original, 'sequence': 2, 'at': 105,
                                'payload': {**original['payload'], 'confirmed': 3}})
        self.assertEqual(
            self.invoke('diagnose-current-inputs', {**self.request, 'at': 106})['violations'], 1)
        self.invoke('observe', {**original, 'sequence': 3, 'at': 108})
        restored = self.invoke('diagnose-current-inputs', {**self.request, 'at': 109})
        self.assertEqual(restored['violations'], 0)
        self.assertEqual(restored['findings'], [])
        self.assertIn(self.base, restored['clear'])

    def test_pure_regression_helper_covers_all_cumulative_fields(self):
        regs = strategy.cumulative_regressions(
            {'sent': 20, 'opened': 10, 'confirmed': 2},
            {'sent': 22, 'opened': 15, 'confirmed': 5})
        self.assertEqual({row['field'] for row in regs}, {'sent', 'opened', 'confirmed'})
        self.assertEqual(strategy.cumulative_regressions(
            {'sent': 22, 'opened': 15, 'confirmed': 5},
            {'sent': 22, 'opened': 15, 'confirmed': 5}), [])


class TwoLedgerAdjudicationTests(unittest.TestCase):
    def setUp(self):
        self.authority = {
            'glasshouse-desk:sent': 22, 'glasshouse-desk:opened': 15,
            'glasshouse-desk:confirmed': 5, 'glasshouse-desk:remaining': 7,
            'north-booth:sent': 22, 'north-booth:opened': 19,
            'north-booth:confirmed': 13, 'north-booth:remaining': 10,
        }
        self.book_a = dict(self.authority)
        self.book_b = dict(self.authority)
        # Each book corrupts disjoint cells; every cell stays correct in >= 1 book.
        self.book_a['glasshouse-desk:confirmed'] = 4
        self.book_a['north-booth:remaining'] = 9
        self.book_b['glasshouse-desk:sent'] = 21
        self.book_b['north-booth:opened'] = 18

    def test_eight_cells_resolve_to_the_unique_original_account(self):
        result = reconcile.reconcile_ledgers(None, [self.book_a, self.book_b], self.authority)
        self.assertEqual(result['total_cells'], 8)
        self.assertEqual(result['reconciled_cells'], 8)
        self.assertTrue(result['unique'])
        self.assertEqual(result['conflicts'], [])
        self.assertEqual(result['copy_gaps'], [])
        self.assertEqual(result['account'], self.authority)
        by_cell = {row['cell']: row for row in result['cell_results']}
        self.assertEqual(by_cell['glasshouse-desk:confirmed']['value'], 5)
        self.assertEqual(by_cell['glasshouse-desk:confirmed']['correct_books'], [1])
        self.assertEqual(by_cell['north-booth:remaining']['correct_books'], [1])
        self.assertEqual(by_cell['glasshouse-desk:sent']['correct_books'], [0])
        self.assertEqual(by_cell['north-booth:opened']['correct_books'], [0])
        # Deterministic fingerprint for the unique account.
        again = reconcile.reconcile_ledgers(None, [self.book_b, self.book_a], self.authority)
        self.assertEqual(again['fingerprint'], result['fingerprint'])

    def test_original_ticket_wins_even_if_both_copies_wrong(self):
        books = [dict(self.authority), dict(self.authority)]
        books[0]['north-booth:confirmed'] = 1
        books[1]['north-booth:confirmed'] = 2
        result = reconcile.reconcile_ledgers(
            ['north-booth:confirmed'], books, self.authority)
        cell, = result['cell_results']
        self.assertEqual(cell['status'], 'authority_only')
        self.assertEqual(cell['value'], 13)
        self.assertEqual(result['copy_gaps'], ['north-booth:confirmed'])
        self.assertEqual(result['account']['north-booth:confirmed'], 13)

    def test_disagreeing_copies_without_original_are_conflicts(self):
        books = [{'c1': 1}, {'c1': 2}]
        result = reconcile.reconcile_ledgers(['c1'], books, {})
        self.assertFalse(result['unique'])
        self.assertEqual(result['conflicts'], [{'cell': 'c1', 'first': 1, 'second': 2}])
        self.assertNotIn('c1', result['account'])


class ShiftReconcileActionTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()
        self.scope = self.request['scope']
        with self.app.storage.connection() as db:
            active = workflow.editions.active(db)
            self.authority, _, self.conservation = reconcile.authority_for_shift(
                db, self.scope, active['entries'], 110, active['ttl'])
        self.book_a = dict(self.authority)
        self.book_b = dict(self.authority)
        self.book_a['glasshouse-desk:confirmed'] = 4
        self.book_a['north-booth:remaining'] = 9
        self.book_b['glasshouse-desk:sent'] = 21
        self.book_b['north-booth:opened'] = 18
        self.ledgers = [{'name': 'ledger-a', 'cells': self.book_a},
                        {'name': 'ledger-b', 'cells': self.book_b}]

    def test_action_reconciles_persists_and_replays_unique_account(self):
        result = self.invoke('reconcile-shift-ledger',
                             {'scope': self.scope, 'shift': 'night-11', 'at': 110,
                              'ledgers': self.ledgers})
        self.assertEqual(result['total_cells'], 8)
        self.assertTrue(result['unique'])
        self.assertEqual(result['account'], self.authority)
        self.assertTrue(result['persisted'])
        self.assertFalse(result['reused'])
        self.assertEqual(result['carried_hours'], 0)
        replay = self.invoke('reconcile-shift-account',
                             {'scope': self.scope, 'shift': 'night-11', 'at': 110,
                              'books': [self.book_a, self.book_b]})
        self.assertTrue(replay['reused'])
        self.assertEqual(replay['fingerprint'], result['fingerprint'])
        stored = self.invoke('read-shift-account',
                             {'scope': self.scope, 'shift': 'night-11'})
        self.assertEqual(stored['fingerprint'], result['fingerprint'])
        self.assertEqual(stored['account'], self.authority)

    def test_book_transcription_noise_never_moves_the_account(self):
        noisy = [dict(self.book_a), {**self.book_b, 'north-booth:sent': 99}]
        result = self.invoke('reconcile-shift-ledger',
                             {'scope': self.scope, 'shift': 'night-12', 'at': 110,
                              'ledgers': noisy})
        self.assertEqual(result['account'], self.authority)

    def test_dict_form_pair_of_books_is_accepted(self):
        result = self.invoke('reconcile-shift-ledger', {
            'scope': self.scope, 'shift': 'night-14', 'at': 110,
            'ledgers': {'book-a': {'cells': self.book_a}, 'book-b': {'cells': self.book_b}}})
        self.assertTrue(result['unique'])
        self.assertEqual(result['account'], self.authority)

    def test_changed_original_account_is_a_conflict(self):
        self.invoke('reconcile-shift-ledger',
                    {'scope': self.scope, 'shift': 'night-13', 'at': 110,
                     'ledgers': self.ledgers})
        original = self.frames[0]
        self.invoke('observe', {**original, 'sequence': 2, 'at': 105,
                                'payload': {**original['payload'], 'confirmed': 3}})
        with self.assertRaises(ServiceError) as caught:
            self.invoke('reconcile-shift-ledger',
                        {'scope': self.scope, 'shift': 'night-13', 'at': 106,
                         'ledgers': self.ledgers})
        self.assertEqual(caught.exception.code, 'shift_account_changed')


class VerificationPlanTests(unittest.TestCase):
    def test_story_defaults_switch_from_four_tickets_to_three(self):
        decision = reconcile.story_plans()
        self.assertEqual(decision['selected'], 'uniform-check-three')
        self.assertTrue(decision['switched'])
        self.assertEqual(decision['reason'], 'dominates_incumbent')
        history = decision['history']
        self.assertEqual((history['shifts'], history['one_ticket']), (100, 93))
        self.assertEqual(history['one_ticket_rate'], 0.93)
        self.assertEqual((history['night_total_flips'], history['uniform_total_flips']),
                         (400, 300))
        self.assertEqual(history['staff_saved'], 1)

    def test_dominance_switch_rule_covers_both_dimensions(self):
        fewer_tickets = reconcile.choose_plan(
            [{'name': 'night', 'tickets': 4, 'staff': 4},
             {'name': 'uniform', 'tickets': 3, 'staff': 4}], incumbent='night')
        self.assertEqual((fewer_tickets['selected'], fewer_tickets['switched']),
                         ('uniform', True))
        fewer_staff = reconcile.choose_plan(
            [{'name': 'night', 'tickets': 4, 'staff': 4},
             {'name': 'uniform', 'tickets': 4, 'staff': 3}], incumbent='night')
        self.assertEqual((fewer_staff['selected'], fewer_staff['switched']),
                         ('uniform', True))
        tradeoff = reconcile.choose_plan(
            [{'name': 'a', 'tickets': 3, 'staff': 5},
             {'name': 'b', 'tickets': 4, 'staff': 3}], incumbent='a')
        self.assertEqual((tradeoff['selected'], tradeoff['switched']), ('a', False))

    def test_plan_action_accepts_explicit_plans(self):
        decision = reconcile.plan_action(None, {'plans': [
            {'name': 'x', 'tickets': 2, 'staff': 2},
            {'name': 'y', 'tickets': 1, 'staff': 1}], 'incumbent': 'x'})
        self.assertEqual(decision['selected'], 'y')
        self.assertTrue(decision['switched'])
        stats = reconcile.plan_action(None, {'shifts': 100, 'one_ticket': 93})
        self.assertEqual(stats['selected'], 'uniform-check-three')
        self.assertEqual(stats['history']['one_ticket_rate'], 0.93)
        with self.assertRaises(ValueError):
            reconcile.choose_plan([])


class LateCreditAndRecoveryTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.prepare()
        self.feed()
        self.scope = self.request['scope']
        self.credit_data = {'scope': self.scope, 'shift': 'night-10',
                           'ticket': 'glasshouse-desk:g1s2', 'hours': 2, 'at': 125,
                           'target_shift': 'night-11'}

    def test_late_ticket_hours_carry_to_next_shift_and_dedupe(self):
        first = self.invoke('record-late-ticket-credit', self.credit_data)
        self.assertTrue(first['recorded'])
        self.assertEqual(first['next_shift_hours'], 2)
        replay = self.invoke('record-late-ticket-credit', self.credit_data)
        self.assertFalse(replay['recorded'])
        self.assertTrue(replay['replayed'])
        with self.assertRaises(ServiceError) as caught:
            self.invoke('record-late-ticket-credit', {**self.credit_data, 'hours': 3})
        self.assertEqual(caught.exception.code, 'credit_conflict')
        credits = self.invoke('read-shift-credits', {'scope': self.scope})
        self.assertEqual(credits['carried_balances']['night-11'], 2)
        account = self.invoke('reconcile-shift-ledger', {
            'scope': self.scope, 'shift': 'night-11', 'at': 126,
            'authority': {'cell': 1}, 'ledgers': [{'cell': 1}, {'cell': 1}]})
        self.assertEqual(account['carried_hours'], 2)

    def test_original_order_recovery_does_not_duplicate_refund(self):
        order = {'order_id': 'order-original-001', 'scope': self.scope,
                 'shift': 'night-11', 'kind': 'refund', 'amount': 2, 'at': 130}
        first = self.invoke('settle-shift-order', order)
        self.assertTrue(first['recorded'])
        second = self.invoke('refund-shift-order', order)
        self.assertFalse(second['recorded'])
        self.assertTrue(second['replayed'])
        # Interrupt and restart the process: a brand-new Application on the same
        # SQLite file recovers the original settlement from the original order.
        restarted = Application(self.database, workflow.configure,
                                workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        recovered, replayed = restarted.dispatch('settle-shift-order', order)
        self.assertFalse(replayed)
        self.assertTrue(recovered['replayed'])
        self.assertEqual(recovered['amount'], 2)
        with restarted.storage.connection() as db:
            rows = db.execute(
                'SELECT count(*) FROM shift_order_settlement WHERE order_id=?',
                ('order-original-001',)).fetchone()[0]
        self.assertEqual(rows, 1)
        with self.assertRaises(ServiceError) as caught:
            restarted.dispatch('settle-shift-order', {**order, 'amount': 5})
        self.assertEqual(caught.exception.code, 'order_conflict')
        stored = self.invoke('read-shift-settlement', {'order_id': 'order-original-001'})
        self.assertEqual(stored['amount'], 2)


class HttpConcurrentReconcileSlaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.database = Path(cls.directory.name) / 'sla.db'
        cls.app = Application(cls.database, workflow.configure,
                             workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        fixtures = json.loads((FIXTURE_DIRECTORY / 'operator-inputs.json').read_text(encoding='utf-8'))
        stage, request, frames = fixtures['edition'], fixtures['request'], fixtures['observations']
        cls.scope = request['scope']
        cls.app.dispatch('stage-plant-swap-windows', stage)
        cls.app.dispatch('publish-swap-windows', {'edition': 1, 'epoch': 0, 'at': 80})
        for frame in frames:
            cls.app.dispatch('bind-swap-roster',
                             {'scope': frame['scope'], 'key': frame['key'],
                              'expected_generation': 0, 'at': 90})
            cls.app.dispatch('ingest-swap-funnel', frame)
        with cls.app.storage.connection() as db:
            active = workflow.editions.active(db)
            cls.authority, _, _ = reconcile.authority_for_shift(
                db, cls.scope, active['entries'], 110, active['ttl'])
        cls.server = ApiServer(('127.0.0.1', 0), cls.app)
        cls.addClassCleanup(cls.server.server_close)
        cls.worker = Thread(target=cls.server.serve_forever,
                            kwargs={'poll_interval': 0.02}, daemon=True)
        cls.worker.start()
        cls.addClassCleanup(cls.worker.join, 2)
        cls.addClassCleanup(cls.server.shutdown)
        cls.port = cls.server.server_address[1]

    def _post_reconcile(self, index):
        book = dict(self.authority)
        book['glasshouse-desk:confirmed'] = 4 if index % 2 else 5
        payload = json.dumps({
            'scope': self.scope, 'shift': f'sla-shift-{index}', 'at': 110,
            'ledgers': [self.authority, book],
        }).encode('utf-8')
        connection = HTTPConnection('127.0.0.1', self.port, timeout=5)
        start = time.perf_counter()
        connection.request('POST', '/v1/actions/reconcile-shift-ledger', payload,
                           {'Content-Type': 'application/json'})
        response = connection.getresponse()
        body = response.read()
        elapsed_ms = (time.perf_counter() - start) * 1000
        connection.close()
        self.assertEqual(response.status, 200, body[:200])
        parsed = json.loads(body)['result']
        self.assertEqual(parsed['total_cells'], 8)
        return elapsed_ms

    def test_two_workers_reconcile_eight_cells_p95_under_80ms(self):
        self._post_reconcile(0)  # warm up connection/thread paths
        samples = 16
        with ThreadPoolExecutor(max_workers=2) as pool:
            latencies = list(pool.map(self._post_reconcile, range(1, samples + 1)))
        ordered = sorted(latencies)
        p95_index = math.ceil(0.95 * samples) - 1
        p95_ms = ordered[p95_index]
        self.assertLessEqual(p95_ms, 80.0,
                             f'p95={p95_ms:.2f}ms latencies={[round(x, 2) for x in ordered]}')


if __name__ == '__main__':
    unittest.main()
