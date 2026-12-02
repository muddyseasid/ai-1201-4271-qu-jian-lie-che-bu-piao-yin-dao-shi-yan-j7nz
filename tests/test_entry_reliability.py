import json
from pathlib import Path
from unittest import TestCase

from railentry.schema import FareInquiry, FareDestination, TicketReview
from railentry.entry_reliability import service
from railentry.entry_reliability import decisions as engine


DATA = json.loads((Path(__file__).resolve().parents[1] / 'sample_data' / 'interval_fare_entries.json').read_text(encoding='utf-8'))
ROWS = DATA['seed']['operations']['entry_reliability']
BASE_FACTS = ('trip_code', 'journey_type', 'occupied_namespaces')
CLOCK = DATA['demand']['at']


def incoming(at=CLOCK, **journey_facts):
    request = DATA['demand'] | {'at': at, 'facts': {name: value for name, value in DATA['demand']['facts'].items()
                                                    if name in BASE_FACTS} | journey_facts}
    return TicketReview(FareInquiry.parse(request))



def ready(values, **request):
    frame = incoming(**request)
    frame.eligible_entries['option'] = FareDestination('option','candidate','north',values)
    return frame

def traffic(stats, epoch='reissue-v2', sig='cfg-restored'):
    frame = ready({})
    frame.fare_trace['experiment'] = {'name':'interval-fare','epoch':'reissue-v2',
                                   'variant':'pilot','control':'desk','arm':'pilot'}
    frame.config_sig = sig
    frame.feedback[('interval-fare', 'pilot', epoch, sig)] = stats
    return frame


def with_probe_outstanding(frame):
    frame.internal['outstanding_probes'] = lambda experiment, arm, epoch: 1
    return frame


class TestBusinessRules(TestCase):
    def test_reject_duplicate_references(self):
        # TRAP-14: same sheet has two competing updates for a single business key.
        updates = [ROWS[0], ROWS[0]]
        stored, denied = service.apply_patch([], updates, 1)
        self.assertEqual(stored, [])
        self.assertEqual([row['code'] for row in denied], ['duplicate_patch_key'] * 2)

    def test_all_supplied_rows_round_trip(self):
        stored, denied = service.apply_patch([], ROWS, 1)
        self.assertEqual(denied, [])
        self.assertEqual(len(stored), len(ROWS))
        actual = [type(row['ref']) for row in stored]
        self.assertEqual(actual, [str] * len(ROWS))

    def test_tombstone_writes_one_record(self):
        stored, _ = service.apply_patch([], ROWS, 1)
        after, denied = service.apply_patch(stored, [{'ref': ROWS[0]['ref'], 'delete': True}], 2)
        self.assertEqual(denied, [])
        self.assertEqual(len(after), len(stored) - 1)
        self.assertNotIn(ROWS[0]['ref'], {row['ref'] for row in after})


    def test_failure_window_shifts_to_manual_arm(self):
        demand = traffic({'measured':4, 'faults':4, 'elapsed':3000})
        service.evaluate(demand, ROWS)
        self.assertEqual(demand.fare_trace['experiment']['arm'], 'desk')
        self.assertEqual(demand.fare_exclusions['rail_entry_circuit_open'], 1)

    def test_fresh_epoch_ignores_stale_failures(self):
        demand = traffic({'measured':4, 'faults':4, 'elapsed':3000}, 'superseded-epoch')
        service.evaluate(demand, ROWS)
        self.assertEqual(demand.fare_trace['experiment']['arm'], 'pilot')

    def test_below_observation_floor_does_not_trip(self):
        demand = traffic({'measured':1, 'faults':1, 'elapsed':5000})
        service.evaluate(demand, [dict(ROWS[0], minimum=2)])
        self.assertEqual(demand.fare_trace['experiment']['arm'], 'pilot')

    def test_stale_config_failures_keep_crew_until_healthy_receipt(self):
        # After rollback the failures stay attributed to the old configuration: self-service is
        # held on the crew arm (recovery pending), but one canary probe is admitted.
        demand = traffic({'measured':1, 'faults':0, 'elapsed':100})
        demand.feedback.clear()
        demand.feedback[('interval-fare', 'pilot', 'reissue-v2', 'cfg-bad')] = {
            'measured': 4, 'faults': 4, 'elapsed': 3000}
        service.evaluate(demand, ROWS)
        experiment = demand.fare_trace['experiment']
        self.assertEqual(experiment['arm'], 'pilot')
        self.assertEqual(experiment['reason'], 'rail_entry_recovery_probe')
        self.assertEqual(experiment['health'], 'recovery_probe')

    def test_outstanding_probe_blocks_a_second_self_service_exposure(self):
        demand = with_probe_outstanding(traffic({'measured':1, 'faults':0, 'elapsed':100}))
        demand.feedback.clear()
        demand.feedback[('interval-fare', 'pilot', 'reissue-v2', 'cfg-bad')] = {
            'measured': 4, 'faults': 4, 'elapsed': 3000}
        service.evaluate(demand, ROWS)
        experiment = demand.fare_trace['experiment']
        self.assertEqual(experiment['arm'], 'desk')
        self.assertEqual(experiment['reason'], 'rail_entry_recovery_pending')
        self.assertEqual(demand.fare_exclusions['rail_entry_recovery_pending'], 1)

    def test_healthy_receipt_under_restored_config_resumes_self_service(self):
        demand = traffic({'measured':2, 'faults':0, 'elapsed':400})
        demand.feedback[('interval-fare', 'pilot', 'reissue-v2', 'cfg-bad')] = {
            'measured': 4, 'faults': 4, 'elapsed': 3000}
        service.evaluate(demand, ROWS)
        experiment = demand.fare_trace['experiment']
        self.assertEqual(experiment['arm'], 'pilot')
        self.assertEqual(experiment['health'], 'recovered')
        self.assertNotIn('rail_entry_circuit_open', demand.fare_exclusions)

    def test_faulty_receipt_under_restored_config_keeps_crew(self):
        demand = traffic({'measured':2, 'faults':1, 'elapsed':400})
        demand.feedback[('interval-fare', 'pilot', 'reissue-v2', 'cfg-bad')] = {
            'measured': 4, 'faults': 4, 'elapsed': 3000}
        service.evaluate(demand, ROWS)
        experiment = demand.fare_trace['experiment']
        self.assertEqual(experiment['arm'], 'desk')
        self.assertEqual(experiment['reason'], 'rail_entry_circuit_open')

    def test_late_failure_from_superseded_config_does_not_taint_other_epoch(self):
        demand = traffic({'measured':2, 'faults':0, 'elapsed':400})
        demand.feedback[('interval-fare', 'pilot', 'superseded-epoch', 'cfg-bad')] = {
            'measured': 4, 'faults': 4, 'elapsed': 3000}
        service.evaluate(demand, ROWS)
        self.assertEqual(demand.fare_trace['experiment']['arm'], 'pilot')
        self.assertEqual(demand.fare_trace['experiment']['health'], 'normal')
