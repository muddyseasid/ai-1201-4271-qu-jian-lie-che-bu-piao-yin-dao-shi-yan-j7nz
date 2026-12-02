from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from railentry.cli import SAMPLES, trace_case
from railentry.desk import FareDesk
from railentry.schema import ContractError


class TestReleaseLifecycle(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.filename = Path(root.name) / 'counter.sqlite'
        self.engine = FareDesk(self.filename)
        self.sample = json.loads(SAMPLES.read_text(encoding='utf-8'))

    def test_store_is_wal(self):
        with self.engine.journal.transaction() as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_stale_revision_does_not_publish(self):
        # TRAP-26: the second publisher observes a changed base and must reload.
        self.engine.publish(self.sample['seed'])
        losing = dict(self.sample['seed'], command='old-base')
        with self.assertRaises(ContractError) as seen:
            self.engine.publish(losing)
        self.assertEqual(seen.exception.code, 'revision_conflict')
        self.assertEqual(self.engine.status()['revision'], 1)

    def test_same_command_can_be_replayed_after_restart(self):
        first = self.engine.publish(self.sample['seed'])
        reopened = FareDesk(self.filename)
        replay = reopened.publish(self.sample['seed'])
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['profiles'], first['profiles'])
        changed = dict(self.sample['seed'], reason='changed description')
        with self.assertRaises(ContractError) as seen:
            reopened.publish(changed)
        self.assertEqual(seen.exception.code, 'command_conflict')

    def test_request_does_not_inherit_previous_candidates(self):
        # TRAP-53: a different query evaluated next must not share a prior candidate frame.
        self.engine.publish(self.sample['seed'])
        original = self.sample['demand']
        first = self.engine.lookup(original)
        changed = original | {'query':'unrecognized phrase for this desk', 'scope':'unknown-desk', 'thread':None}
        self.engine.lookup(changed)
        again = self.engine.lookup(original)
        self.assertTrue(first['result'])
        self.assertEqual(first['result'], again['result'])
        self.assertEqual(first['profiles'], again['profiles'])

    def test_release_is_atomic_for_concurrent_publishers(self):
        self.engine.publish(self.sample['seed'])
        later = self.sample['change']
        def publish(item):
            try:
                return FareDesk(self.filename).publish(item)['revision']
            except ContractError as error:
                return error.code
        revisions = [dict(later, command=f'publisher-{n}') for n in (0, 1)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            observed = list(pool.map(publish, revisions))
        self.assertCountEqual(observed, [2, 'revision_conflict'])
        self.assertEqual(self.engine.lookup(self.sample['degraded'])['revision'], 2)

    def test_whole_release_carries_versions_to_receipt(self):
        record = trace_case(self.engine, self.sample)
        self.assertEqual([record[part]['revision'] for part in ('normal','degraded','recheck')], [1,2,3])
        self.assertTrue(record['normal']['result'])
        changed = record['change']['profiles']
        explained = {key: row['version'] for key, row in record['degraded']['profiles'].items()}
        self.assertEqual(changed, explained)
        self.assertGreaterEqual(sum(revision == 2 for revision in changed.values()), 3)
        rows = record['change']['rejected']['entry_routes']
        self.assertEqual([row['code'] for row in rows], ['invalid_window','unmapped_supplier_unit'])
        self.assertEqual(record['restore']['restored_from'], 1)
        self.assertEqual(record['recheck']['profiles']['entry_routes']['version'], 1)
        withdrawn = self.sample['change']['withdrawals']
        self.assertTrue(set(withdrawn).isdisjoint(item['ref'] for item in record['recheck']['result']))

    def test_cli_demo_uses_same_service_and_leaves_database_untouched(self):
        source = Path(__file__).resolve().parents[1] / 'src'
        result = subprocess.run([sys.executable, '-m', 'railentry', '--db', str(self.filename), 'demo'],
                                cwd=source, check=True, capture_output=True, text=True, timeout=8)
        snapshot = json.loads(result.stdout)
        self.assertEqual(snapshot['degraded']['revision'], 2)
        self.assertEqual(self.engine.status()['revision'], 0)

    def test_incremental_postings_match_full_scan_for_active_profile(self):
        first = self.engine.publish(self.sample['seed'])
        changed = self.engine.publish(self.sample['change'])
        from railentry.entry_routes.service import index_rows
        with self.engine.journal.transaction() as db:
            active = self.engine.journal.read_profiles(db, changed['revision'])['entry_routes']
            actual = {(row[0],row[1]) for row in db.execute(
                      'SELECT ref, token FROM postings WHERE stage=? AND profile=?', ('entry_routes', active[0]))}
            self.assertSetEqual(actual, set(index_rows(active[2])))
            self.assertGreater(db.execute('SELECT count(*) FROM postings WHERE stage=? AND profile=?',
                                          ('entry_routes', first['revision'])).fetchone()[0], 0)

    def test_measured_feedback_triggers_circuit_and_replays(self):
        self.engine.publish(self.sample['seed'])
        preview = self.engine.lookup(self.sample['demand'])
        self.assertEqual(preview['context']['experiment']['arm'], 'pilot')
        observation = self.sample['feedback'] | {'exposure': preview['request']}
        self.assertEqual(self.engine.feedback(observation)['status'], 'recorded')
        self.assertEqual(self.engine.feedback(observation)['status'], 'replayed')
        next_time = self.sample['recheck']['at']
        switched = self.engine.lookup(self.sample['demand'] | {'at':next_time})
        self.assertEqual(switched['context']['experiment']['arm'], 'desk')
        self.assertTrue(switched['result'])
        with self.assertRaises(ContractError) as denied:
            self.engine.feedback(observation | {'actor':'wrong-operator'})
        self.assertEqual(denied.exception.code, 'unknown_exposure')

    def _broken_release_then_rollback(self):
        self.engine.publish(self.sample['seed'])
        self.engine.lookup(self.sample['demand'])
        self.engine.publish(self.sample['change'])
        broken = self.engine.lookup(self.sample['degraded'])
        self.assertEqual(broken['context']['experiment']['arm'], 'pilot')
        failure = self.sample['feedback'] | {'exposure': broken['request']}
        self.assertEqual(self.engine.feedback(failure)['status'], 'recorded')
        self.engine.publish(self.sample['restore'])
        return broken, failure

    def test_rollback_recovers_self_service_only_after_healthy_receipt(self):
        broken, failure = self._broken_release_then_rollback()

        # The stale failure belongs to the superseded configuration: the first recheck stays on
        # the crew arm (recovery pending) while a single canary probe is admitted.
        canary = self.engine.lookup(self.sample['recheck'])
        probe = canary['context']['experiment']
        self.assertEqual(probe['arm'], 'pilot')
        self.assertEqual(probe['health'], 'recovery_probe')

        # While the probe is unanswered, later queries keep routing to the crew arm.
        waiting = self.engine.lookup(self.sample['recheck'] | {'at': self.sample['recheck']['at'] + 1})
        self.assertEqual(waiting['context']['experiment']['arm'], 'desk')
        self.assertEqual(waiting['context']['experiment']['reason'], 'rail_entry_recovery_pending')

        # A late retimed retry of the old failure still counts against the old configuration only.
        self.assertEqual(self.engine.feedback(failure | {'at': self.sample['recheck']['at'] + 2})['status'],
                         'retimed')

        # A healthy receipt under the restored configuration reopens normal self-service routing.
        healthy = {'actor': 'operator', 'event': 'canary-healthy', 'success': True,
                   'elapsed_ms': 300, 'at': self.sample['recheck']['at'] + 3}
        self.assertEqual(self.engine.feedback(healthy | {'exposure': canary['request']})['status'], 'recorded')
        recovered = self.engine.lookup(self.sample['recheck'] | {'at': self.sample['recheck']['at'] + 4})
        self.assertEqual(recovered['context']['experiment']['arm'], 'pilot')
        self.assertEqual(recovered['context']['experiment']['health'], 'recovered')

    def test_fault_that_survives_rollback_keeps_routing_to_crew(self):
        _broken, failure = self._broken_release_then_rollback()
        canary = self.engine.lookup(self.sample['recheck'])
        bad_probe = {'actor': 'operator', 'event': 'canary-failed', 'success': False,
                     'elapsed_ms': 1500, 'at': self.sample['recheck']['at'] + 1}
        self.assertEqual(self.engine.feedback(bad_probe | {'exposure': canary['request']})['status'], 'recorded')
        still_manual = self.engine.lookup(self.sample['recheck'] | {'at': self.sample['recheck']['at'] + 2})
        self.assertEqual(still_manual['context']['experiment']['arm'], 'desk')
        self.assertEqual(still_manual['context']['experiment']['reason'], 'rail_entry_circuit_open')

    def test_retimed_receipt_is_not_double_counted_but_changed_outcome_conflicts(self):
        self.engine.publish(self.sample['seed'])
        exposure = self.engine.lookup(self.sample['demand'])['request']
        receipt = self.sample['feedback'] | {'exposure': exposure}
        self.assertEqual(self.engine.feedback(receipt)['status'], 'recorded')
        moved = dict(receipt, at=receipt['at'] + 10)
        self.assertEqual(self.engine.feedback(moved)['status'], 'retimed')
        self.assertEqual(self.engine.feedback(moved)['status'], 'replayed')
        with self.engine.journal.transaction() as db:
            rows = db.execute('SELECT count(*) FROM feedback WHERE exposure=?', (exposure,)).fetchone()[0]
            self.assertEqual(rows, 1)
        with self.assertRaises(ContractError) as denied:
            self.engine.feedback(dict(moved, success=True))
        self.assertEqual(denied.exception.code, 'feedback_conflict')
        with self.assertRaises(ContractError) as denied:
            self.engine.feedback(dict(moved, elapsed_ms=10))
        self.assertEqual(denied.exception.code, 'feedback_conflict')
