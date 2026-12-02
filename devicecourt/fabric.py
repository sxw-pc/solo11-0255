"""Offline patch-panel ledger: cables, routed customer packets and repatch work orders.

The module keeps two independent pieces of truth:

* the physical occupancy of every port (a cable keeps a port even after the
  device behind it is isolated, until an actual unplug receipt arrives);
* the set of paths that can currently carry a packet (every hop must still pass
  the device generation and health checks).

A repatch work order is validated against the licence that is in force and is
re-checked immediately before every cable action.  A forward step whose
resulting promise can no longer be met is never applied.
"""
import json

from .store import one, rows

TRANSITS = ('A', 'B', 'C')
PROMISE_REDUNDANT = 'redundant'
PROMISE_CONNECTED = 'connected'

SCHEMA = """
CREATE TABLE IF NOT EXISTS fabric_cables(
    id TEXT PRIMARY KEY, left_uid TEXT NOT NULL, left_port TEXT NOT NULL,
    left_epoch INTEGER NOT NULL, right_uid TEXT NOT NULL, right_port TEXT NOT NULL,
    right_epoch INTEGER NOT NULL, connected INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS fabric_exchanges(
    id TEXT PRIMARY KEY, source TEXT NOT NULL, destination TEXT NOT NULL,
    cable TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fabric_exchange_hops(
    event TEXT NOT NULL, seq INTEGER NOT NULL, cable TEXT NOT NULL,
    source TEXT NOT NULL, destination TEXT NOT NULL,
    PRIMARY KEY(event, seq)
);
CREATE TABLE IF NOT EXISTS fabric_plans(
    id TEXT PRIMARY KEY, license TEXT NOT NULL, status TEXT NOT NULL,
    target TEXT NOT NULL, note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fabric_plan_steps(
    plan TEXT NOT NULL, seq INTEGER NOT NULL, action TEXT NOT NULL,
    cable TEXT NOT NULL, step TEXT NOT NULL, promise TEXT NOT NULL,
    state TEXT NOT NULL, PRIMARY KEY(plan, seq)
);
CREATE TABLE IF NOT EXISTS fabric_plan_actions(
    id TEXT PRIMARY KEY, plan TEXT NOT NULL, seq INTEGER NOT NULL,
    action TEXT NOT NULL, cable TEXT NOT NULL, decision TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


# ---------------------------------------------------------------------------
# physical layer helpers


def active_device(db, uid, epoch):
    return one(db, """
        SELECT d.id FROM devices d JOIN plugins p ON p.id=d.plugin
        WHERE d.id=? AND d.epoch=? AND p.epoch=d.epoch AND d.status='healthy'
    """, (uid, epoch)) is not None


def _endpoint(value):
    if not isinstance(value, dict):
        return None
    device, port, epoch = value.get('device'), value.get('port'), value.get('epoch')
    if not isinstance(device, str) or not device:
        return None
    if not isinstance(port, str) or not port:
        return None
    if not isinstance(epoch, int):
        return None
    return {'device': device, 'port': port, 'epoch': epoch}


def _cable_endpoints(cable):
    return {
        'left': {'device': cable['left_uid'], 'port': cable['left_port'], 'epoch': cable['left_epoch']},
        'right': {'device': cable['right_uid'], 'port': cable['right_port'], 'epoch': cable['right_epoch']},
    }


def load_cables(db):
    """Connected cables keyed by cable id, in a deterministic order."""
    state = {}
    for cable in rows(db, 'SELECT * FROM fabric_cables WHERE connected=1 ORDER BY id'):
        state[cable['id']] = _cable_endpoints(cable)
    return state


def _state_ports(state):
    ports = {}
    for cable_id, cable in state.items():
        for side in ('left', 'right'):
            end = cable[side]
            other = cable['right' if side == 'left' else 'left']
            ports[(end['device'], end['port'])] = (cable_id, other['device'], other['port'])
    return ports


def _live_edges(db, state):
    """Edges whose both endpoints still pass generation and health checks."""
    edges = []
    for cable_id, cable in sorted(state.items()):
        left, right = cable['left'], cable['right']
        if active_device(db, left['device'], left['epoch']) and active_device(db, right['device'], right['epoch']):
            edges.append((left['device'], right['device'], cable_id))
    return edges


def _adjacency(edges, blocked=(), excluded_cables=()):
    adj = {}
    for left, right, cable_id in edges:
        if cable_id in excluded_cables or left in blocked or right in blocked:
            continue
        adj.setdefault(left, []).append((right, cable_id))
        adj.setdefault(right, []).append((left, cable_id))
    for node in adj:
        adj[node].sort(key=lambda item: (item[1], item[0]))
    return adj


def _bfs(edges, source, destination, blocked=(), excluded_cables=()):
    if source == destination:
        return []
    adj = _adjacency(edges, blocked, excluded_cables)
    previous = {source: None}
    queue = [source]
    for node in queue:
        for neighbour, cable_id in adj.get(node, ()):
            if neighbour in previous:
                continue
            previous[neighbour] = (node, cable_id)
            if neighbour == destination:
                path = []
                cursor = destination
                while previous[cursor] is not None:
                    cursor, used = previous[cursor]
                    path.append(used)
                path.reverse()
                return path
            queue.append(neighbour)
    return None


def _route(edges, source, destination, via=None, blocked=()):
    """Deterministic shortest route; optionally forced through a transit domain."""
    if via not in TRANSITS:
        return _bfs(edges, source, destination, blocked)
    first = _bfs(edges, source, via, blocked)
    if first is None:
        return None
    second = _bfs(edges, via, destination, blocked, excluded_cables=tuple(first))
    if second is None:
        return None
    return first + second


def _survives(edges, source, destination, offline):
    return _bfs(edges, source, destination, blocked=(offline,)) is not None


def _resilience(db, state, source='S', destination='G'):
    edges = _live_edges(db, state)
    path = _bfs(edges, source, destination)
    survive = {domain: bool(_survives(edges, source, destination, domain)) for domain in TRANSITS}
    return {
        'path': path,
        'path_ok': path is not None,
        'survives': survive,
        'score': (1 if path is not None else 0, sum(1 for ok in survive.values() if ok)),
    }


def _promise_holds(db, state, promise):
    resilience = _resilience(db, state)
    if promise == PROMISE_REDUNDANT:
        return bool(resilience['path_ok'] and all(resilience['survives'].values()))
    return bool(resilience['path_ok'])


def _backup_present(state):
    """The two spare C cables are physically in place (S.2-C.0 and C.1-G.2)."""
    ports = _state_ports(state)

    def linked(first, second):
        peer = ports.get(first)
        return peer is not None and (peer[1], peer[2]) == second

    return linked(('S', '2'), ('C', '0')) and linked(('C', '1'), ('G', '2'))


def _c_borrowed(state):
    return any('C' in (cable['left']['device'], cable['right']['device']) for cable in state.values())


def _simulate(state, step):
    """Return (new_state, None) or (None, reason) for a single cable action."""
    action, cable_id = step['action'], step['cable']
    if action == 'unplug':
        if cable_id not in state:
            return None, 'cable_not_connected'
        new_state = dict(state)
        new_state.pop(cable_id)
        return new_state, None
    if action != 'plug':
        return None, 'unknown_action'
    left, right = _endpoint(step.get('left')), _endpoint(step.get('right'))
    if left is None or right is None or left['device'] == right['device']:
        return None, 'endpoint_shape'
    if cable_id in state:
        return None, 'cable_id_used'
    ports = _state_ports(state)
    for end in (left, right):
        if (end['device'], end['port']) in ports:
            return None, 'port_occupied'
    new_state = dict(state)
    new_state[cable_id] = {'left': left, 'right': right}
    return new_state, None


# ---------------------------------------------------------------------------
# primitive cable operations


def connect_cable(db, command):
    left, right = _endpoint(command.get('left')), _endpoint(command.get('right'))
    if left is None or right is None or left['device'] == right['device']:
        return {'decision': 'fabric_endpoint_unavailable'}
    existing = one(db, 'SELECT * FROM fabric_cables WHERE id=?', (command['cable'],))
    if existing and existing['connected']:
        return {'decision': 'fabric_cable_id_used'}
    for endpoint in (left, right):
        port = (endpoint['device'], endpoint['port'])
        if one(db, """SELECT id FROM fabric_cables WHERE connected=1 AND
            ((left_uid=? AND left_port=?) OR (right_uid=? AND right_port=?))""",
               port + port):
            return {'decision': 'fabric_port_occupied'}
    if not all(active_device(db, end['device'], end['epoch']) for end in (left, right)):
        return {'decision': 'fabric_endpoint_unavailable'}
    fields = (command['cable'], left['device'], left['port'], left['epoch'],
              right['device'], right['port'], right['epoch'], 1)
    if existing:
        db.execute('UPDATE fabric_cables SET left_uid=?,left_port=?,left_epoch=?,'
                   'right_uid=?,right_port=?,right_epoch=?,connected=1 WHERE id=?',
                   fields[1:7] + (command['cable'],))
    else:
        db.execute('INSERT INTO fabric_cables VALUES(?,?,?,?,?,?,?,?)', fields)
    return {'decision': 'fabric_cable_connected', 'cable': command['cable']}


def disconnect_cable(db, cable_id):
    change = db.execute('UPDATE fabric_cables SET connected=0 WHERE id=? AND connected=1', (cable_id,))
    return {'decision': 'fabric_cable_disconnected' if change.rowcount else 'fabric_cable_absent'}


def exchange(db, command):
    """Deliver a customer packet over a fully validated hop sequence."""
    source, destination = command['source'], command['destination']
    state = load_cables(db)
    route = _route(_live_edges(db, state), source, destination, via=command.get('via'))
    if route is None:
        result = {'decision': 'fabric_exchange_blocked'}
        if command.get('via') in TRANSITS:
            result['via'] = command['via']
        return result
    cable_text = '+'.join(route)
    db.execute('INSERT INTO fabric_exchanges VALUES(?,?,?,?,?)',
               (command['event_id'], source, destination, cable_text, command['payload']))
    hops = []
    for index, cable_id in enumerate(route):
        cable = state[cable_id]
        left, right = cable['left']['device'], cable['right']['device']
        if index == 0:
            hop_source = source if left == source else right
        else:
            previous = state[route[index - 1]]
            junction = {previous['left']['device'], previous['right']['device']}
            hop_source = (left if left in junction else right)
        hop_destination = right if hop_source == left else left
        db.execute('INSERT INTO fabric_exchange_hops VALUES(?,?,?,?,?)',
                   (command['event_id'], index, cable_id, hop_source, hop_destination))
        hops.append({'seq': index, 'cable': cable_id,
                     'from': hop_source, 'to': hop_destination})
    return {'decision': 'fabric_exchange_delivered', 'cable': cable_text,
            'path': route, 'hops': hops}


# ---------------------------------------------------------------------------
# work orders


def _normalise_step(step, seq):
    action = step.get('action')
    cable = step.get('cable')
    if action not in ('plug', 'unplug') or not isinstance(cable, str) or not cable:
        return None
    out = {'action': action, 'cable': cable}
    if action == 'plug':
        left, right = _endpoint(step.get('left')), _endpoint(step.get('right'))
        if left is None or right is None:
            return None
        out['left'], out['right'] = left, right
    elif 'left' in step or 'right' in step:
        return None
    return out


def _step_endpoints(state, step):
    if step['action'] == 'unplug':
        cable = state.get(step['cable'])
        if cable is None:
            return None
        return (cable['left']['device'], cable['left']['port']), (cable['right']['device'], cable['right']['port'])
    return (step['left']['device'], step['left']['port']), (step['right']['device'], step['right']['port'])


def _check_licence(licence, steps, initial, target, db):
    """Reject a plan that cannot honour its shift licence or final wiring."""
    state = dict(initial)
    backup_ready = False
    last_action = None
    for seq, step in enumerate(steps, 1):
        action, cable_id = step['action'], step['cable']
        endpoints = _step_endpoints(state, step)
        if endpoints is None:
            return 'step_cable_absent'
        devices = {end[0] for end in endpoints}
        if licence == 'maintenance':
            if 'C' in devices:
                return 'maintenance_forbids_c'
            if action == 'plug' and 'S' in devices:
                return 'maintenance_forbids_s_side_spare'
        if licence == 'production':
            if action == 'unplug' and 'C' in devices:
                return 'production_keeps_c'
            if action == 'unplug' and not backup_ready:
                return 'production_backup_first'
        if action == 'unplug':
            if 'S' in devices:
                return 's_side_immutable'
            if last_action == 'unplug':
                return 'batch_unplug_forbidden'
        else:
            if not all(active_device(db, end['device'], end['epoch']) for end in (step['left'], step['right'])):
                return 'endpoint_unavailable'
            if any(device == 'S' and port in ('0', '1') for device, port in endpoints):
                return 's_side_immutable'
            if any(device == 'G' and port == '2' and 'C' not in devices for device, port in endpoints):
                return 'g2_reserved_for_c'
        new_state, reason = _simulate(state, step)
        if reason:
            return reason
        state = new_state
        if licence == 'production' and _backup_present(state):
            backup_ready = True
        promise = PROMISE_REDUNDANT if licence == 'production' else PROMISE_CONNECTED
        if not _promise_holds(db, state, promise):
            return f'promise_unmet_after_step_{seq}'
        last_action = action
    if last_action == 'unplug':
        return 'plan_ends_unplugged'
    if target is None or not isinstance(target, dict) or not target:
        return 'target_missing'
    for port, peer in target.items():
        if not isinstance(port, str) or '.' not in port or not isinstance(peer, (list, tuple)) or len(peer) != 2:
            return 'target_shape'
    missing = _target_missing(state, target)
    if missing:
        return 'target_unmet_after_plan'
    if licence == 'production':
        if not _c_borrowed(state):
            return 'production_requires_c'
        for domain in TRANSITS:
            if _route(_live_edges(db, state), 'S', 'G', via=domain) is None:
                return f'production_channel_missing_{domain}'
    if licence == 'maintenance':
        if _c_borrowed(state):
            return 'maintenance_forbids_c'
        if _state_ports(state).get(('G', '2')) is not None:
            return 'maintenance_forbids_c'
        if _route(_live_edges(db, state), 'S', 'G', via='A') is None:
            return 'maintenance_channel_missing_A'
        if _route(_live_edges(db, state), 'S', 'G', via='B') is None:
            return 'maintenance_channel_missing_B'
    return None


def _target_missing(state, target):
    ports = _state_ports(state)
    missing = []
    for port, peer in target.items():
        device, number = port.split('.', 1)
        entry = ports.get((device, number))
        if entry is None or (entry[1], entry[2]) != (peer[0], peer[1]):
            missing.append(port)
    return missing


def plan_open(db, command):
    plan_id = command['plan']
    licence = command.get('license')
    if licence not in ('production', 'maintenance'):
        return {'decision': 'fabric_plan_rejected', 'reason': 'unknown_license'}
    if one(db, 'SELECT id FROM fabric_plans WHERE id=?', (plan_id,)):
        return {'decision': 'fabric_plan_rejected', 'reason': 'plan_id_used'}
    steps = []
    for seq, raw in enumerate(command.get('steps') or [], 1):
        step = _normalise_step(raw, seq)
        if step is None:
            return {'decision': 'fabric_plan_rejected', 'reason': f'bad_step_{seq}'}
        steps.append(step)
    if not steps:
        return {'decision': 'fabric_plan_rejected', 'reason': 'no_steps'}
    initial = load_cables(db)
    target = command.get('target')
    reason = _check_licence(licence, steps, initial, target, db)
    if reason:
        return {'decision': 'fabric_plan_rejected', 'reason': reason}
    db.execute('INSERT INTO fabric_plans VALUES(?,?,?,?,?)',
               (plan_id, licence, 'active', json.dumps(target, sort_keys=True), ''))
    for seq, step in enumerate(steps, 1):
        promise = PROMISE_REDUNDANT if licence == 'production' else PROMISE_CONNECTED
        db.execute('INSERT INTO fabric_plan_steps VALUES(?,?,?,?,?,?,?)',
                   (plan_id, seq, step['action'], step['cable'],
                    json.dumps(step, sort_keys=True), promise, 'pending'))
    return {'decision': 'fabric_plan_opened', 'plan': plan_id, 'license': licence,
            'steps': len(steps), 'promise': PROMISE_REDUNDANT if licence == 'production' else PROMISE_CONNECTED}


def _pending_step(db, plan_id):
    return one(db, """SELECT * FROM fabric_plan_steps WHERE plan=? AND state='pending'
                      ORDER BY seq LIMIT 1""", (plan_id,))


def _plan_row(db, plan_id):
    return one(db, 'SELECT * FROM fabric_plans WHERE id=?', (plan_id,))


def plan_step(db, command):
    plan_id = command['plan']
    plan = _plan_row(db, plan_id)
    if not plan:
        return {'decision': 'fabric_plan_unknown'}
    if plan['status'] in ('closed', 'cancelled'):
        return {'decision': 'fabric_plan_closed', 'plan_status': plan['status']}
    pending = _pending_step(db, plan_id)
    if not pending:
        return {'decision': 'fabric_plan_complete'}
    seq = command.get('seq', pending['seq'])
    if seq != pending['seq']:
        return {'decision': 'fabric_plan_step_out_of_order',
                'expected_seq': pending['seq'], 'requested_seq': seq}
    step = json.loads(pending['step'])
    state = load_cables(db)
    candidate, reason = _simulate(state, step)
    if reason:
        return _pause(db, plan_id, pending, reason, 'physical', command['event_id'])
    promise = PROMISE_REDUNDANT if plan['license'] == 'production' else PROMISE_CONNECTED
    if not _promise_holds(db, candidate, promise):
        return _pause(db, plan_id, pending, 'promise_unmet', promise, command['event_id'])
    if step['action'] == 'plug':
        evidence = connect_cable(db, {'action': 'plug', 'cable': step['cable'],
                                      'left': step['left'], 'right': step['right']})
        expected = 'fabric_cable_connected'
    else:
        evidence = disconnect_cable(db, step['cable'])
        expected = 'fabric_cable_disconnected'
    if evidence['decision'] != expected:
        return _pause(db, plan_id, pending, evidence['decision'], promise, command['event_id'])
    db.execute("UPDATE fabric_plan_steps SET state='done' WHERE plan=? AND seq=?", (plan_id, pending['seq']))
    resilience = _resilience(db, load_cables(db))
    return {'decision': 'fabric_plan_step_applied', 'plan': plan_id, 'seq': pending['seq'],
            'action': step['action'], 'cable': step['cable'], 'promise': promise,
            'promise_ok': True, 'path': resilience['path']}


def _pause(db, plan_id, pending, reason, promise, event_id):
    db.execute("UPDATE fabric_plans SET status='paused', note=? WHERE id=?", (str(reason), plan_id))
    db.execute('INSERT INTO fabric_plan_actions VALUES(?,?,?,?,?,?,?)',
               (event_id, plan_id, pending['seq'], pending['action'], pending['cable'],
                'fabric_plan_step_paused', str(reason)))
    return {'decision': 'fabric_plan_step_paused', 'plan': plan_id, 'seq': pending['seq'],
            'reason': reason, 'promise': promise}


def plan_retreat(db, command):
    """Apply a retreat action while connectivity is maintained or improved."""
    plan_id = command['plan']
    plan = _plan_row(db, plan_id)
    if not plan:
        return {'decision': 'fabric_plan_unknown'}
    if plan['status'] in ('closed', 'cancelled'):
        return {'decision': 'fabric_plan_closed', 'plan_status': plan['status']}
    step = _normalise_step(command, None)
    if step is None:
        return {'decision': 'fabric_plan_retreat_rejected', 'reason': 'bad_step'}
    state = load_cables(db)
    endpoints = _step_endpoints(state, step)
    if endpoints is None:
        return {'decision': 'fabric_plan_retreat_rejected', 'reason': 'cable_not_connected'}
    devices = {end[0] for end in endpoints}
    if plan['license'] == 'maintenance' and 'C' in devices:
        return {'decision': 'fabric_plan_retreat_rejected', 'reason': 'maintenance_forbids_c'}
    if plan['license'] == 'production' and step['action'] == 'unplug' and 'C' in devices:
        return {'decision': 'fabric_plan_retreat_rejected', 'reason': 'production_keeps_c'}
    if step['action'] == 'unplug' and 'S' in devices:
        return {'decision': 'fabric_plan_retreat_rejected', 'reason': 's_side_immutable'}
    candidate, reason = _simulate(state, step)
    if reason:
        return {'decision': 'fabric_plan_retreat_rejected', 'reason': reason}
    before = _resilience(db, state)
    after = _resilience(db, candidate)
    if not after['path_ok'] or after['score'] < before['score']:
        return {'decision': 'fabric_plan_retreat_rejected', 'reason': 'connectivity_would_regress',
                'before': before['score'], 'after': after['score']}
    promise = PROMISE_REDUNDANT if plan['license'] == 'production' else PROMISE_CONNECTED
    if step['action'] == 'plug':
        evidence = connect_cable(db, {'action': 'plug', 'cable': step['cable'],
                                      'left': step['left'], 'right': step['right']})
        expected = 'fabric_cable_connected'
    else:
        evidence = disconnect_cable(db, step['cable'])
        expected = 'fabric_cable_disconnected'
    if evidence['decision'] != expected:
        return {'decision': 'fabric_plan_retreat_rejected', 'reason': evidence['decision']}
    db.execute("UPDATE fabric_plan_steps SET state='reverted' WHERE plan=? AND cable=? AND state='done'",
               (plan_id, step['cable']))
    restored = _promise_holds(db, load_cables(db), promise)
    db.execute("UPDATE fabric_plans SET status=?, note=? WHERE id=?",
               ('recovered' if restored else 'paused', '' if restored else 'retreat_incomplete', plan_id))
    db.execute('INSERT INTO fabric_plan_actions VALUES(?,?,?,?,?,?,?)',
               (command['event_id'], plan_id, 0, step['action'], step['cable'],
                'fabric_plan_retreat_applied', json.dumps({'before': before['score'],
                                                           'after': after['score']}, sort_keys=True)))
    return {'decision': 'fabric_plan_retreat_applied', 'plan': plan_id,
            'action': step['action'], 'cable': step['cable'], 'promise': promise,
            'promise_ok': restored, 'plan_status': 'recovered' if restored else 'paused',
            'before': list(before['score']), 'after': list(after['score'])}


def _completion_problems(plan, state, db):
    problems = []
    target = json.loads(plan['target'])
    problems.extend('target:' + port for port in _target_missing(state, target))
    if plan['license'] == 'production':
        if not _c_borrowed(state):
            problems.append('c_borrow_missing')
        for domain in TRANSITS:
            if _route(_live_edges(db, state), 'S', 'G', via=domain) is None:
                problems.append('channel:' + domain)
        if not _promise_holds(db, state, PROMISE_REDUNDANT):
            problems.append('promise:redundant')
    else:
        if _c_borrowed(state):
            problems.append('c_borrowed')
        if _route(_live_edges(db, state), 'S', 'G', via='A') is None:
            problems.append('channel:A')
        if _route(_live_edges(db, state), 'S', 'G', via='B') is None:
            problems.append('channel:B')
        if not _promise_holds(db, state, PROMISE_CONNECTED):
            problems.append('promise:connected')
    return problems


def plan_close(db, command, service=False):
    plan_id = command['plan']
    plan = _plan_row(db, plan_id)
    if not plan:
        return {'decision': 'fabric_plan_unknown'}
    if plan['status'] == 'cancelled':
        return {'decision': 'fabric_plan_cancelled'}
    pending = _pending_step(db, plan_id)
    if pending:
        return {'decision': 'fabric_repatch_incomplete',
                'reason': 'steps_pending', 'next_seq': pending['seq']}
    state = load_cables(db)
    problems = _completion_problems(plan, state, db)
    if problems:
        return {'decision': 'fabric_repatch_incomplete', 'reason': problems[0], 'problems': problems}
    db.execute("UPDATE fabric_plans SET status='closed', note='' WHERE id=?", (plan_id,))
    route = _route(_live_edges(db, state), 'S', 'G')
    ports = _state_ports(state)
    g_ports = {f'G.{number}': (f'{ports[("G", number)][1]}.{ports[("G", number)][2]}'
                               if ('G', number) in ports else None)
               for number in ('0', '1', '2')}
    result = {'decision': 'fabric_service_released' if service else 'fabric_repatch_closed',
              'plan': plan_id, 'license': plan['license'],
              'path': route, 'g_ports': g_ports, 'c_borrowed': _c_borrowed(state)}
    if plan['license'] == 'production':
        result['channels'] = {domain: _route(_live_edges(db, state), 'S', 'G', via=domain)
                              for domain in TRANSITS}
    return result


def plan_status(db, command):
    plan_id = command['plan']
    plan = _plan_row(db, plan_id)
    if not plan:
        return {'decision': 'fabric_plan_unknown'}
    steps = []
    for step in rows(db, 'SELECT * FROM fabric_plan_steps WHERE plan=? ORDER BY seq', (plan_id,)):
        steps.append({'seq': step['seq'], 'action': step['action'],
                      'cable': step['cable'], 'state': step['state']})
    state = load_cables(db)
    resilience = _resilience(db, state)
    return {'decision': 'fabric_plan_status', 'plan': plan_id, 'license': plan['license'],
            'status': plan['status'], 'note': plan['note'], 'steps': steps,
            'path': resilience['path'], 'survives': resilience['survives'],
            'c_borrowed': _c_borrowed(state)}


def plan_cancel(db, command):
    plan_id = command['plan']
    plan = _plan_row(db, plan_id)
    if not plan:
        return {'decision': 'fabric_plan_unknown'}
    db.execute("UPDATE fabric_plans SET status='cancelled', note=? WHERE id=?", ('cancelled_by_operator', plan_id))
    return {'decision': 'fabric_plan_cancelled', 'plan': plan_id}


def status(db, command):
    state = load_cables(db)
    resilience = _resilience(db, state)
    ports = {f'{device}.{number}': {'cable': entry[0], 'peer': f'{entry[1]}.{entry[2]}'}
             for (device, number), entry in sorted(_state_ports(state).items())}
    return {'decision': 'fabric_status',
            'cables': [{'cable': cable_id,
                        'left': f"{cable['left']['device']}.{cable['left']['port']}",
                        'right': f"{cable['right']['device']}.{cable['right']['port']}"}
                       for cable_id, cable in sorted(state.items())],
            'ports': ports,
            'g_ports': {f'G.{number}': ports.get(f'G.{number}') for number in ('0', '1', '2')},
            'path': resilience['path'],
            'survives': resilience['survives'],
            'redundant': bool(resilience['path_ok'] and all(resilience['survives'].values())),
            'c_borrowed': _c_borrowed(state)}


# ---------------------------------------------------------------------------
# dispatch


def handle(db, command):
    op = command['op']
    if op == 'plug':
        return connect_cable(db, command)
    if op == 'unplug':
        return disconnect_cable(db, command['cable'])
    if op in ('exchange', 'route'):
        return exchange(db, command)
    if op in ('plan-open', 'repatch-plan', 'open-plan'):
        return plan_open(db, command)
    if op in ('plan-step', 'plan-apply', 'repatch-step'):
        return plan_step(db, command)
    if op in ('plan-retreat', 'plan-rollback'):
        return plan_retreat(db, command)
    if op in ('plan-close', 'repatch-close'):
        return plan_close(db, command)
    if op in ('service-release', 'service-allow'):
        return plan_close(db, command, service=True)
    if op == 'plan-status':
        return plan_status(db, command)
    if op in ('plan-cancel', 'plan-abandon'):
        return plan_cancel(db, command)
    if op in ('status', 'fabric-status'):
        return status(db, command)
    return {'decision': 'unknown_operation'}
