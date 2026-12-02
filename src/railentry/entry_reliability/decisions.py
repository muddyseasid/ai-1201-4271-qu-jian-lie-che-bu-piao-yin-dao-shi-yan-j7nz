from ..schema import number
from .contracts import applicable


def evaluate_health(frame, policies):
    experiment = frame.fare_trace.get('experiment')
    if not experiment:
        return
    name = experiment['name']
    variant = experiment['variant']
    epoch = experiment['epoch']
    config_sig = frame.config_sig
    current = frame.feedback.get((name, variant, epoch, config_sig))
    # Failures recorded under earlier configurations stay attributed to those configurations;
    # after a rollback they mark the lane as tainted but never count against the restored one.
    tainted = any(window['faults'] > 0 and sig != config_sig
                  for (experiment_name, arm, window_epoch, sig), window in frame.feedback.items()
                  if experiment_name == name and arm == variant and window_epoch == epoch)
    settings = applicable(frame, policies)
    cap = settings[0].values if settings else None
    if experiment['arm'] == variant and cap:
        decide_recovery(frame, experiment, current, tainted, cap)
    experiment['observed'] = current['measured'] if current else None
    arm = experiment['arm']
    for ref, entry in list(frame.eligible_entries.items()):
        if entry.journey_facts.get('arm') != arm:
            frame.reject(ref, 'other_experiment_arm')
        else:
            frame.eligible_entries[ref] = entry.vote('rail_status', 1., experiment_arm=arm)
    if frame.eligible_entries:
        frame.fare_trace['allocation'] = (name, arm, epoch)


def decide_recovery(frame, experiment, window, tainted, cap):
    variant = experiment['variant']
    if window is not None and window['measured'] >= cap['minimum'] and degraded(window, cap):
        switch_to_crew(frame, experiment, 'rail_entry_circuit_open', 'circuit_open')
        return
    if not tainted:
        experiment['health'] = 'normal'
        return
    if window is not None and not degraded(window, cap):
        # A valid healthy receipt under the restored configuration reopens self-service.
        experiment['health'] = 'recovered'
        return
    # The fault history belongs to a superseded configuration and the current one has not yet
    # produced a healthy receipt. Keep human handling while admitting a single canary exposure.
    counter = frame.internal.get('outstanding_probes')
    awaiting = counter(experiment['name'], variant, experiment['epoch']) if callable(counter) else 0
    if awaiting:
        switch_to_crew(frame, experiment, 'rail_entry_recovery_pending', 'recovery_pending')
        return
    experiment['reason'] = 'rail_entry_recovery_probe'
    experiment['health'] = 'recovery_probe'


def switch_to_crew(frame, experiment, reason, health):
    experiment['arm'] = experiment['control']
    experiment['reason'] = reason
    experiment['health'] = health
    frame.fare_exclusions[reason] += 1


def degraded(window, cap):
    return window['faults'] / window['measured'] >= cap['error_cap'] or window['elapsed'] >= window['measured'] * cap['max_elapsed']

def check_ping_ms(record, maximum):
    measured = record.journey_facts.get('ping_ms')
    if measured is None:
        return None
    maximum = number(maximum, 'max_ping_ms', 0, 1_000_000)

    if measured > maximum:
        return None
    clearance = maximum - measured
    ratio = clearance / (90.0 + clearance)
    return 0.38 * ratio, {'units': 'ms', 'observed': measured,
                               'request': maximum, 'constraint': 'max'}



def check_guaranteed_desks(record, minimum):
    measured = record.journey_facts.get('guaranteed_desks')
    if measured is None:
        return None
    minimum = number(minimum, 'min_guaranteed_desks', 0, 1_000_000)

    if measured < minimum:
        return None
    clearance = measured - minimum
    ratio = clearance / (3.0 + clearance)
    return 0.3 * ratio, {'units': 'count', 'observed': measured,
                               'request': minimum, 'constraint': 'min'}



def check_recent_failures(record, maximum):
    measured = record.journey_facts.get('recent_failures')
    if measured is None:
        return None
    maximum = number(maximum, 'max_recent_failures', 0, 1_000_000)

    if measured > maximum:
        return None
    clearance = maximum - measured
    ratio = clearance / (2.0 + clearance)
    return 0.28 * ratio, {'units': 'count', 'observed': measured,
                               'request': maximum, 'constraint': 'max'}



def check_wait_quantile(record, maximum):
    measured = record.journey_facts.get('wait_quantile')
    if measured is None:
        return None
    maximum = number(maximum, 'max_wait_quantile', 0, 1_000_000)

    if measured > maximum:
        return None
    clearance = maximum - measured
    ratio = clearance / (20.0 + clearance)
    return 0.29 * ratio, {'units': 's', 'observed': measured,
                               'request': maximum, 'constraint': 'max'}


def operational_constraints(frame):
    checks = (
        ('max_ping_ms', check_ping_ms, 'ping_ms'),
        ('min_guaranteed_desks', check_guaranteed_desks, 'guaranteed_desks'),
        ('max_recent_failures', check_recent_failures, 'recent_failures'),
        ('max_wait_quantile', check_wait_quantile, 'wait_quantile'),
    )
    filtered = [(field, evaluator, metric, frame.demand.journey_facts[field]) for field, evaluator, metric in checks
                if field in frame.demand.journey_facts]
    if not filtered:
        return
    for ref, entry in list(frame.eligible_entries.items()):
        explanations = dict(entry.journey_facts.get('criteria', {}))
        credibility = []
        for field, verify, metric, value in filtered:
            admissible = verify(entry, value)
            if admissible is None:
                frame.reject(ref, metric + '_constraint')
                break
            weight, proof = admissible
            explanations[field] = proof | {'field': metric, 'stage': 'entry_reliability'}
            credibility.append(weight)
        else:
            frame.eligible_entries[ref] = entry.vote('entry_reliability_measurements', sum(credibility), criteria=explanations)


def assess(frame, policies):
    when_crew_should_handle(frame, policies)
    operational_constraints(frame)
    evaluate_health(frame, policies)



def when_crew_should_handle(frame, sheets):
    signal = frame.fare_trace.get('experiment')
    if not signal:
        return
    intent = frame.demand.journey_facts.get('journey_type','seat')
    if intent == 'standing' and signal['arm'] != signal['control']:
        signal.update(arm=signal['control'],reason='crew_must_review_standing_fare')
        frame.fare_exclusions['crew_must_review_standing_fare'] += 1
    destinations = {row.journey_facts.get('arm') for row in frame.eligible_entries.values()}
    if signal['arm'] not in destinations and signal['control'] in destinations:
        signal.update(arm=signal['control'],reason='pilot_route_unavailable')
        frame.fare_exclusions['pilot_route_unavailable'] += 1
