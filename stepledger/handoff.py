"""Derive recovery advice from a single run snapshot and local observations."""
import json

from .worker import observe


ACTIONS = {
    'wait': 'Wait and check the worker or receipt. Do not dispatch again.',
    'inspect': 'Check the original worker, receipt and side effects before deciding on another attempt.',
    'recheck': 'Recheck changed or unavailable evidence and revisions before relying on the result.',
    'unblock': 'Resolve the recorded blocker and verify any side effects.',
    'cancelled': 'Check for partial effects of cancelled work.',
    'review': 'Review recorded results against the definition of done.',
    'empty': 'No steps recorded. Confirm the plan and dispatch history first.',
}


def build(steps, revision, bindings, checked_at):
    report = dict(completed=[], unresolved=[], blocked=[], cancelled=[], recheck=[], prior_workers=[])
    for event in steps:
        step, state = event['step_id'], event['state']
        workers = bindings.get(step, {})
        for event_id, prior in workers.items():
            if event_id != event['event_id']:
                report['prior_workers'].append(dict(step_id=step, event_id=event_id,
                                                    bound_at=prior[2], worker=observe(prior)))
        if state == 'started':
            binding = workers.get(event['event_id'])
            item = dict(step_id=step, event_id=event['event_id'], outcome='unknown',
                        worker=observe(binding), started_at=event['recorded_at'])
            if binding:
                item['bound_at'] = binding[2]
            item['action'] = 'wait' if item['worker'] == 'live' else 'inspect'
            report['unresolved'].append(item)
        else:
            report[state].append(step)
        stale = [e['path'] for e in event['evidence'] if e.get('stale')]
        changed = event.get('revision') is not None and revision != event['revision']
        if stale or changed:
            report['recheck'].append(dict(step_id=step, stale_paths=stale,
                                          revision_changed_or_unavailable=changed))
    unresolved = report['unresolved']
    if report['prior_workers']:
        action = 'inspect'
    elif unresolved:
        action = 'inspect' if any(i['action'] == 'inspect' for i in unresolved) else 'wait'
    elif report['recheck']:
        action = 'recheck'
    elif report['blocked']:
        action = 'unblock'
    elif report['cancelled']:
        action = 'cancelled'
    else:
        action = 'review' if steps else 'empty'
    return dict(report, action=action, guidance=ACTIONS[action], checked_at=checked_at(),
                automatic_retry=False)


def render(result):
    """Keep caller-supplied values quoted, including newlines and terminal escapes."""
    quote = json.dumps
    report = result['handoff']
    lines = ['Run ' + quote(result['run_id']) + '  ' + quote(result['run']['goal']),
             'Checked ' + report['checked_at'], 'Next  ' + report['guidance']]
    pending = {i['step_id']: i for i in report['unresolved']}
    for event in result['steps']:
        step = event['step_id']
        label = event['state']
        if step in pending:
            info = pending[step]
            label = 'unknown outcome, worker %s, %s' % (info['worker'], info['action'])
        lines.append('%s  %s  %s' % (quote(step), label, event['recorded_at']))
        if event.get('outcome') and step not in pending:
            lines.append('  Reported  ' + quote(event['outcome']))
        if event.get('next_action'):
            lines.append('  Caller suggestion  ' + quote(event['next_action']))
    for item in report['prior_workers']:
        lines.append('Earlier start %s on %s  worker %s' %
                     (quote(item['event_id']), quote(item['step_id']), item['worker']))
    for item in report['recheck']:
        if item['revision_changed_or_unavailable']:
            lines.append('Recheck %s  revision changed or unavailable' % quote(item['step_id']))
        for path in item['stale_paths']:
            lines.append('Recheck %s  stale file %s' % (quote(item['step_id']), quote(path)))
    return '\n'.join(lines)
