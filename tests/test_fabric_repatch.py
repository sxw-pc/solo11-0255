import json
from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from devicecourt.store import connect, replay, rows, run

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'fixtures'


def end(device, port, epoch=1):
    return {'device': device, 'port': port, 'epoch': epoch}


def plug(event_id, cable, left, right):
    return {'command': 'fabric', 'input': {'event_id': event_id, 'op': 'plug',
                                           'cable': cable, 'left': left, 'right': right}}


def fab(event_id, op, **kw):
    return {'command': 'fabric', 'input': dict({'event_id': event_id, 'op': op}, **kw)}


def inv(event_id, op, **kw):
    return {'command': 'inventory', 'input': dict({'event_id': event_id, 'op': op}, **kw)}


PROD_STEPS = [
    {'action': 'plug', 'cable': 'sc', 'left': end('S', '2'), 'right': end('C', '0')},
    {'action': 'plug', 'cable': 'gc', 'left': end('C', '1'), 'right': end('G', '2')},
    {'action': 'unplug', 'cable': 'ga'},
    {'action': 'plug', 'cable': 'ga', 'left': end('B', '2'), 'right': end('G', '0')},
    {'action': 'unplug', 'cable': 'gb'},
    {'action': 'plug', 'cable': 'gb', 'left': end('A', '1'), 'right': end('G', '1')},
]
TARGET_AB = {'G.0': ['B', '2'], 'G.1': ['A', '1']}


class RepatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'fabric.sqlite'
        self.db = connect(str(self.path))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    # -- helpers ---------------------------------------------------------

    def seed(self, isolate=()):
        run(self.db, 'inventory', {'event_id': 'plugin', 'op': 'plugin-register',
                                   'id': 'plugin', 'uid': 'plugin-a', 'epoch': 1})
        for name in ('S', 'G', 'A', 'B', 'C'):
            run(self.db, 'inventory', {'event_id': 'id-' + name, 'op': 'device-identify',
                                       'id': name, 'plugin': 'plugin', 'epoch': 1,
                                       'slot': name, 'serial': 'board-' + name,
                                       'model': 'synthetic-fabric', 'topology': 'row-1'})
        for cable, left, right in (
                ('sa', end('S', '0'), end('A', '0')),
                ('ga', end('A', '1'), end('G', '0')),
                ('sb', end('S', '1'), end('B', '0')),
                ('gb', end('B', '1'), end('G', '1'))):
            self.assertEqual(run(self.db, 'fabric', {'event_id': 'plug-' + cable,
                              'op': 'plug', 'cable': cable, 'left': left,
                              'right': right})['decision'], 'fabric_cable_connected')
        for device in isolate:
            self.isolate(device, seq=1)

    def isolate(self, device, seq=1):
        return run(self.db, 'inventory', {'event_id': 'isolate-' + device, 'op': 'health-isolate',
                   'id': 'isolate-' + device, 'device': device, 'epoch': 1,
                   'seq': seq, 'healthy': False, 'severity': 'fatal', 'at': 10 + seq})

    def open_plan(self, plan, licence, steps, target=TARGET_AB, event=None):
        return run(self.db, 'fabric', {'event_id': event or plan + '-open', 'op': 'plan-open',
                   'plan': plan, 'license': licence, 'target': target, 'steps': steps})

    def step(self, plan, event):
        return run(self.db, 'fabric', {'event_id': event, 'op': 'plan-step', 'plan': plan})

    def route(self, event, via=None):
        command = {'event_id': event, 'op': 'route', 'source': 'S', 'destination': 'G',
                   'payload': 'mgmt'}
        if via:
            command['via'] = via
        return run(self.db, 'fabric', command)

    def state(self, event='state'):
        return run(self.db, 'fabric', {'event_id': event, 'op': 'status'})

    # -- tests -----------------------------------------------------------

    def test_fixtures_run_in_order_and_replay(self):
        expected = {
            'production': 'fabric_status',
            'maintenance': 'fabric_status',
            'interrupt': 'fabric_status',
        }
        for name in expected:
            path = Path(self.tmp.name) / (name + '.sqlite')
            with closing(connect(str(path))) as db:
                commands = json.loads((FIXTURES / f'fabric_repatch_{name}.json').read_text(encoding='utf-8'))
                results = [run(db, item['command'], item['input']) for item in commands]
                self.assertEqual(results[-1]['decision'], 'fabric_status')
                final = results[-1]
                if name == 'production':
                    self.assertTrue(final['redundant'])
                    self.assertTrue(final['c_borrowed'])
                    self.assertEqual(final['g_ports']['G.0']['peer'], 'B.2')
                    self.assertEqual(final['g_ports']['G.1']['peer'], 'A.1')
                    self.assertEqual(final['g_ports']['G.2']['peer'], 'C.1')
                elif name == 'maintenance':
                    self.assertEqual(final['g_ports']['G.0']['peer'], 'B.2')
                    self.assertEqual(final['g_ports']['G.1']['peer'], 'A.1')
                    self.assertIsNone(final['g_ports']['G.2'])
                    self.assertFalse(final['c_borrowed'])
                else:
                    interrupted = [r for r in results if r['decision'] == 'fabric_plan_step_paused']
                    self.assertEqual(len(interrupted), 1)
                    self.assertEqual(interrupted[0]['reason'], 'promise_unmet')
                    self.assertTrue(results[-1]['c_borrowed'])
                self.assertTrue(replay(str(path))['verified'])

    def test_production_fixture_delivers_after_a_b_c_packets(self):
        commands = json.loads((FIXTURES / 'fabric_repatch_production.json').read_text(encoding='utf-8'))
        results = [run(self.db, item['command'], item['input']) for item in commands]
        after = [result for item, result in zip(commands, results)
                 if item['input']['event_id'].startswith('wo-prod-after')
                 and item['input']['op'] == 'route']
        self.assertEqual([r['decision'] for r in after], ['fabric_exchange_delivered'] * 3)
        self.assertEqual([r['hops'][-1]['to'] for r in after], ['G', 'G', 'G'])
        late = [run(self.db, item['command'], item['input']) for item in commands
                if item['input']['event_id'].startswith('late-')]
        self.assertEqual([r['decision'] for r in late], ['fabric_port_occupied', 'fabric_cable_id_used'])

    def test_production_plan_delivers_three_trial_channels(self):
        self.seed()
        self.assertEqual(self.open_plan('wo', 'production', PROD_STEPS)['decision'],
                         'fabric_plan_opened')
        applied = [self.step('wo', f'wo-{i}') for i in range(1, 7)]
        self.assertEqual([r['decision'] for r in applied], ['fabric_plan_step_applied'] * 6)
        released = run(self.db, 'fabric', {'event_id': 'release', 'op': 'service-release',
                                           'plan': 'wo'})
        self.assertEqual(released['decision'], 'fabric_service_released')
        self.assertEqual(released['g_ports'], {'G.0': 'B.2', 'G.1': 'A.1', 'G.2': 'C.1'})
        self.assertEqual(sorted(released['channels']), ['A', 'B', 'C'])
        for via in ('A', 'B', 'C'):
            packet = self.route('after-' + via, via)
            self.assertEqual(packet['decision'], 'fabric_exchange_delivered')
            self.assertEqual(packet['path'], released['channels'][via])
            self.assertEqual([hop['from'] for hop in packet['hops']],
                             ['S', via])
            self.assertEqual(packet['hops'][-1]['to'], 'G')

    def test_production_refuses_to_move_a_cable_before_backup_exists(self):
        self.seed()
        result = self.open_plan('wo', 'production', PROD_STEPS[2:])
        self.assertEqual(result['decision'], 'fabric_plan_rejected')
        self.assertEqual(result['reason'], 'production_backup_first')
        self.assertEqual(rows(self.db, 'SELECT id FROM fabric_plans'), [])

    def test_production_refuses_batch_unplug(self):
        self.seed()
        steps = [PROD_STEPS[0], PROD_STEPS[1], PROD_STEPS[2], PROD_STEPS[4]] + PROD_STEPS[3:4] + PROD_STEPS[5:]
        result = self.open_plan('wo', 'production', steps)
        self.assertEqual(result['decision'], 'fabric_plan_rejected')
        self.assertEqual(result['reason'], 'batch_unplug_forbidden')

    def test_plan_rejects_stale_generation_and_occupied_port(self):
        self.seed()
        stale = [dict(PROD_STEPS[0], right=end('C', '0', epoch=0))] + PROD_STEPS[1:]
        result = self.open_plan('wo', 'production', stale)
        self.assertEqual(result['decision'], 'fabric_plan_rejected')
        self.assertEqual(result['reason'], 'endpoint_unavailable')
        # A direct plug command also validates the endpoint generation.
        self.assertEqual(run(self.db, 'fabric', {'event_id': 'plug-stale', 'op': 'plug',
                          'cable': 'x', 'left': end('C', '2'),
                          'right': end('G', '2', epoch=0)})['decision'],
                         'fabric_endpoint_unavailable')
        occupied = [PROD_STEPS[0],
                    {'action': 'plug', 'cable': 'dup', 'left': end('C', '0'),
                     'right': end('G', '2')}]
        result = self.open_plan('wo2', 'production', occupied)
        self.assertEqual(result['decision'], 'fabric_plan_rejected')
        self.assertEqual(result['reason'], 'port_occupied')

    def test_maintenance_plan_keeps_one_working_route_and_never_uses_c(self):
        self.seed()
        self.assertEqual(self.open_plan('wo', 'maintenance', PROD_STEPS[2:])['decision'],
                         'fabric_plan_opened')
        applied = [self.step('wo', f'wo-{i}') for i in range(1, 5)]
        self.assertEqual([r['decision'] for r in applied], ['fabric_plan_step_applied'] * 4)
        for result in applied:
            self.assertTrue(result['path'])
        closed = run(self.db, 'fabric', {'event_id': 'close', 'op': 'plan-close', 'plan': 'wo'})
        self.assertEqual(closed['decision'], 'fabric_repatch_closed')
        self.assertEqual(closed['g_ports']['G.0'], 'B.2')
        self.assertEqual(closed['g_ports']['G.1'], 'A.1')
        self.assertIsNone(closed['g_ports']['G.2'])
        self.assertFalse(closed['c_borrowed'])
        self.assertEqual(self.route('via-a', via='A')['decision'], 'fabric_exchange_delivered')
        self.assertEqual(self.route('via-b', via='B')['decision'], 'fabric_exchange_delivered')
        self.assertEqual(self.route('via-c', via='C')['decision'], 'fabric_exchange_blocked')

    def test_maintenance_refuses_c_spares_and_s_side_changes(self):
        self.seed()
        with_c = [PROD_STEPS[0]] + PROD_STEPS[2:]
        result = self.open_plan('wo', 'maintenance', with_c)
        self.assertEqual(result['decision'], 'fabric_plan_rejected')
        self.assertEqual(result['reason'], 'maintenance_forbids_c')
        # Re-plugging an S-side cable is also outside the maintenance licence.
        moved_s = [PROD_STEPS[2], dict(PROD_STEPS[3], cable='sb',
                  left=end('S', '1'), right=end('B', '2'))]
        self.assertEqual(self.open_plan('wo2', 'maintenance', moved_s)['decision'],
                         'fabric_plan_rejected')
        self.assertEqual(self.open_plan('wo3', 'maintenance', PROD_STEPS[2:])['decision'],
                         'fabric_plan_opened')
        self.assertEqual(self.step('wo3', 'wo3-1')['decision'], 'fabric_plan_step_applied')
        self.assertEqual(self.route('mid-b', via='B')['decision'], 'fabric_exchange_delivered')
        self.assertEqual(self.step('wo3', 'wo3-2')['decision'], 'fabric_plan_step_applied')
        self.assertEqual(self.route('mid-b2', via='B')['decision'], 'fabric_exchange_delivered')
        self.assertEqual(self.route('mid-c', via='C')['decision'], 'fabric_exchange_blocked')

    def test_plan_step_rechecks_promise_and_pauses_on_new_isolation(self):
        self.seed()
        self.assertEqual(self.open_plan('wo', 'production', PROD_STEPS)['decision'],
                         'fabric_plan_opened')
        for i in range(1, 5):
            self.assertEqual(self.step('wo', f'wo-{i}')['decision'], 'fabric_plan_step_applied')
        self.assertEqual(self.isolate('B', seq=2)['decision'], 'isolated')
        paused = self.step('wo', 'wo-5')
        self.assertEqual(paused['decision'], 'fabric_plan_step_paused')
        self.assertEqual(paused['reason'], 'promise_unmet')
        # B.1 is still connected and still occupies G.1; nothing was applied.
        self.assertEqual(rows(self.db, "SELECT connected FROM fabric_cables WHERE id='gb'"),
                         [{'connected': 1}])
        status = run(self.db, 'fabric', {'event_id': 'status', 'op': 'plan-status', 'plan': 'wo'})
        self.assertEqual(status['status'], 'paused')
        self.assertFalse(status['survives']['C'])
        state = run(self.db, 'fabric', {'event_id': 'state', 'op': 'status'})
        self.assertEqual(state['path'], ['sc', 'gc'])
        self.assertEqual(state['survives'], {'A': True, 'B': True, 'C': False})
        self.assertFalse(state['redundant'])
        # A later retry of the same step re-evaluates and still refuses it.
        self.assertEqual(self.step('wo', 'wo-6')['decision'], 'fabric_plan_step_paused')
        self.assertEqual(self.step('wo', 'wo-7')['decision'], 'fabric_plan_step_paused')

    def test_retreat_restores_mutual_backup_and_ignores_late_receipts(self):
        self.seed()
        self.assertEqual(self.open_plan('wo', 'production', PROD_STEPS)['decision'],
                         'fabric_plan_opened')
        for i in range(1, 5):
            self.assertEqual(self.step('wo', f'wo-{i}')['decision'], 'fabric_plan_step_applied')
        self.isolate('B', seq=2)
        self.assertEqual(self.step('wo', 'wo-5')['decision'], 'fabric_plan_step_paused')
        retreat = lambda event, action, cable, **kw: run(
            self.db, 'fabric', {'event_id': event, 'op': 'plan-retreat', 'plan': 'wo',
                                'action': action, 'cable': cable, **kw})
        self.assertEqual(retreat('back-1', 'unplug', 'ga')['decision'],
                         'fabric_plan_retreat_applied')
        self.assertEqual(retreat('back-2', 'plug', 'ga',
                         left=end('A', '1'), right=end('G', '0'))['decision'],
                         'fabric_plan_retreat_applied')
        recovered = run(self.db, 'fabric', {'event_id': 'status', 'op': 'plan-status', 'plan': 'wo'})
        self.assertEqual(recovered['status'], 'recovered')
        self.assertEqual(recovered['path'], ['sa', 'ga'])
        self.assertTrue(recovered['survives']['A'])
        self.assertTrue(recovered['survives']['C'])
        # A retreat that would lose the route is refused.
        self.assertEqual(retreat('back-3', 'unplug', 'ga')['decision'], 'fabric_plan_retreat_rejected')
        # Late receipts for the returned A.1-G.0 wiring cannot re-take the port.
        self.assertEqual(run(self.db, 'fabric', {'event_id': 'late-1', 'op': 'plug',
                          'cable': 'late-ga', 'left': end('A', '1'),
                          'right': end('G', '0')})['decision'], 'fabric_port_occupied')
        self.assertEqual(run(self.db, 'fabric', {'event_id': 'late-2', 'op': 'plug',
                          'cable': 'ga', 'left': end('A', '1'),
                          'right': end('G', '0')})['decision'], 'fabric_cable_id_used')

    def test_isolated_endpoint_keeps_its_port_until_real_unplug(self):
        self.seed()
        self.assertEqual(self.isolate('A', seq=1)['decision'], 'isolated')
        self.assertEqual(self.route('blocked-a', via='A')['decision'], 'fabric_exchange_blocked')
        # A.1 still physically carries ga, so A.1 cannot be reused.
        self.assertEqual(run(self.db, 'fabric', {'event_id': 'steal', 'op': 'plug',
                          'cable': 'steal', 'left': end('A', '1'),
                          'right': end('G', '1')})['decision'], 'fabric_port_occupied')
        self.assertEqual(run(self.db, 'fabric', {'event_id': 'free', 'op': 'unplug',
                          'cable': 'ga'})['decision'], 'fabric_cable_disconnected')
        self.assertEqual(run(self.db, 'fabric', {'event_id': 'steal2', 'op': 'plug',
                          'cable': 'steal', 'left': end('A', '1'),
                          'right': end('G', '1')})['decision'], 'fabric_port_occupied')

    def test_route_is_built_from_current_live_hops(self):
        self.seed()
        self.assertEqual(self.route('direct')['decision'], 'fabric_exchange_delivered')
        self.assertEqual(self.route('direct')['path'], ['sa', 'ga'])
        self.isolate('A', seq=1)
        self.assertEqual(self.route('blocked-a', via='A')['decision'], 'fabric_exchange_blocked')
        self.assertEqual(self.route('via-b', via='B')['path'], ['sb', 'gb'])
        # B carries two separate cables but is still one transit domain.
        self.isolate('B', seq=1)
        self.assertEqual(self.route('via-b2', via='B')['decision'], 'fabric_exchange_blocked')
        self.assertEqual(self.route('direct2')['decision'], 'fabric_exchange_blocked')

    def test_plan_cannot_claim_target_on_a_one_domain_backup(self):
        self.seed()
        # Claiming only B channels cannot satisfy the production redundancy promise.
        target = {'G.0': ['B', '2'], 'G.1': ['B', '1']}
        result = self.open_plan('wo', 'production', PROD_STEPS, target=target)
        self.assertEqual(result['decision'], 'fabric_plan_rejected')

    def test_service_release_requires_real_target_and_health(self):
        self.seed()
        self.assertEqual(self.open_plan('wo', 'production', PROD_STEPS)['decision'],
                         'fabric_plan_opened')
        for i in range(1, 5):
            self.assertEqual(self.step('wo', f'wo-{i}')['decision'], 'fabric_plan_step_applied')
        self.isolate('B', seq=2)
        early = run(self.db, 'fabric', {'event_id': 'release-early', 'op': 'service-release',
                                        'plan': 'wo'})
        self.assertEqual(early['decision'], 'fabric_repatch_incomplete')
        self.assertEqual(early['reason'], 'steps_pending')


if __name__ == '__main__':
    unittest.main()
