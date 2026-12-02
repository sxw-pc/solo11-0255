from pathlib import Path
import tempfile
import unittest

from devicecourt import packet
from devicecourt.store import connect, replay, rows, run

A = {'id': 'A', 'width': 6, 'stride': 9, 'weight': 8}
B = {'id': 'B', 'width': 5, 'stride': 5, 'weight': 5}
C = {'id': 'C', 'width': 4, 'stride': 4, 'weight': 2}
D = {'id': 'D', 'width': 5, 'stride': 9, 'weight': 1}
REQUESTS = [A, B, C, D]
BOARD_E = {'device': 'gpu-e', 'epoch': 1, 'allocation': 'alloc-e'}
BOARD_W = {'device': 'gpu-w', 'epoch': 1, 'allocation': 'alloc-w'}
BOARDS = [BOARD_E, BOARD_W]
TARGETS = [('gpu-e', 'alloc-e', 'container-e', 'E'),
           ('gpu-w', 'alloc-w', 'container-w', 'W')]


class PortablePacketTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'portable.sqlite'
        self.db = connect(str(self.path))
        self.install_boards()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def step(self, command, **input):
        return run(self.db, command, input)

    def install_boards(self):
        self.step('inventory', event_id='i1', op='plugin-register', id='plugin-a',
                  uid='plugin-uid', epoch=1)
        for device, slot, serial in (('gpu-e', '0000:01', 'serial-e'),
                                     ('gpu-w', '0000:02', 'serial-w')):
            self.step('inventory', event_id='id-' + device, op='device-identify',
                      id=device, plugin='plugin-a', epoch=1, slot=slot, serial=serial,
                      model='gpu-x', topology='rack-a')
        self.step('allocate', event_id='quota', op='quota', tenant='t1', limit=2)
        for device, request in (('gpu-e', 'req-e'), ('gpu-w', 'req-w')):
            self.step('allocate', event_id='eval-' + device, op='request-evaluate',
                      id=request, tenant='t1', model='gpu-x', topology='rack-a')
            self.step('allocate', event_id='reserve-' + device, op='device-reserve',
                      id='alloc-' + device.split('-')[1], request=request,
                      device=device, holder='container-' + device.split('-')[1])
        self.step('inventory', event_id='profile-e', op='packet-profile',
                  device='gpu-e', epoch=1, family='E')
        self.step('inventory', event_id='profile-w', op='packet-profile',
                  device='gpu-w', epoch=1, family='W')
        for device in ('gpu-e', 'gpu-w'):
            self.step('runtime', event_id='start-' + device, op='startup-confirm',
                      id='start-' + device, allocation='alloc-' + device.split('-')[1],
                      device=device, plugin_epoch=1,
                      container_uid='container-' + device.split('-')[1])

    def execute(self, capsule, request, device, container, generation=1,
                event_id=None, **extra):
        return self.step('runtime', event_id=event_id or 'exec-%s-%s-%s' % (
            capsule, device, request), op='packet-execute', capsule=capsule,
            request=request, allocation='alloc-' + device.split('-')[1],
            container=container, generation=generation, **extra)

    def sign_mirror(self, capsule='mirror-1', requests=None, event_id=None, **extra):
        return self.step('runtime', event_id=event_id or 'sign-' + capsule,
                         op='capsule-sign', contract='mirror', capsule=capsule,
                         boards=BOARDS, requests=requests or REQUESTS, **extra)

    def sign_directed(self, capsule='directed-1', requests=None, modes=None):
        return self.step('runtime', event_id='sign-' + capsule, op='capsule-sign',
                         contract='directed', capsule=capsule, boards=BOARDS,
                         requests=requests or REQUESTS, modes=modes or {})

    def test_mirror_contract_delivers_the_maximum_weight_common_subset(self):
        signed = self.sign_mirror()
        self.assertEqual(signed['decision'], 'packet_capsule_published')
        self.assertEqual(signed['mode'], 1)
        self.assertEqual([x['id'] for x in signed['approved']], ['A', 'C'])
        self.assertEqual(signed['weight'], 10)
        rejected = {x['request']: x for x in signed['rejected']}
        self.assertEqual(set(rejected), {'B', 'D'})
        self.assertEqual(rejected['B']['reason'], 'packet_mode_incompatible')
        self.assertEqual(rejected['D']['reason'], 'packet_operand_not_representable')
        for item in signed['approved']:
            self.assertEqual(item['packets']['gpu-e'], item['packets']['gpu-w'])
        self.assertEqual(signed['approved'][0]['packet'], [1, 3, 9])

        for device, _, container, _ in TARGETS:
            for request in ('A', 'C'):
                result = self.execute('mirror-1', request, device, container)
                self.assertEqual(result['decision'], 'packet_executed')
                if request == 'A':
                    self.assertEqual((result['width'], result['stride'], result['work']),
                                     (6, 9, 54))
                    self.assertEqual(result['packet'], [1, 3, 9])
                else:
                    self.assertEqual((result['width'], result['stride'], result['work']),
                                     (4, 4, 16))
                    self.assertEqual(result['packet'], [1, 2, 4])

        self.assertEqual(self.execute('mirror-1', 'B', 'gpu-e', 'container-e')['decision'],
                         'packet_request_unavailable')
        self.assertEqual(len(rows(self.db, 'SELECT * FROM packet_deliveries')), 4)
        self.assertEqual(rows(self.db, 'SELECT DISTINCT width,stride FROM packet_runs ORDER BY width'),
                         [{'width': 4, 'stride': 4}, {'width': 6, 'stride': 9}])
        self.assertTrue(replay(str(self.path))['verified'])

    def test_second_capsule_cannot_smuggle_the_rejected_request(self):
        self.sign_mirror()
        second = self.sign_mirror(capsule='mirror-2', requests=[B])
        self.assertEqual(second['decision'], 'packet_contract_locked')
        self.assertEqual(second['capsules'], ['mirror-1'])
        # Even a capsule that would be legal alone may not be appended to the
        # already published mirror contract to enlarge its approved set.
        self.assertEqual(self.execute('mirror-1', 'B', 'gpu-e', 'container-e')['decision'],
                         'packet_request_unavailable')
        self.assertEqual(len(rows(self.db, 'SELECT * FROM packet_runs')), 0)
        self.assertTrue(replay(str(self.path))['verified'])

    def test_directed_contract_delivers_every_request_on_both_boards(self):
        signed = self.sign_directed()
        self.assertEqual(signed['decision'], 'packet_capsule_published')
        self.assertEqual([x['id'] for x in signed['approved']], ['A', 'B', 'C', 'D'])
        self.assertEqual(signed['weight'], 16)
        capsules = {x['device']: x for x in signed['capsules']}
        self.assertEqual(capsules['gpu-e']['mode'], 0)
        self.assertEqual(capsules['gpu-w']['mode'], 0)
        packets = {x['request']: x['packets'] for x in signed['approved']}
        self.assertEqual(packets['A']['gpu-e'], [0, 6, 9])
        self.assertEqual(packets['A']['gpu-w'], [0, 9, 6])
        self.assertEqual(packets['D']['gpu-e'], [0, 5, 9])
        self.assertEqual(packets['D']['gpu-w'], [0, 9, 5])
        self.assertNotEqual(packets['A']['gpu-e'], packets['A']['gpu-w'])
        self.assertNotEqual(packets['D']['gpu-e'], packets['D']['gpu-w'])

        seen = {}
        for device, _, container, _ in TARGETS:
            for request in ('A', 'B', 'C', 'D'):
                result = self.execute('directed-1:' + device, request, device, container)
                self.assertEqual(result['decision'], 'packet_executed')
                self.assertEqual(result['device'], device)
                pair = (result['width'], result['stride'], result['work'])
                seen.setdefault(request, set()).add(pair)
        self.assertEqual(seen, {'A': {(6, 9, 54)}, 'B': {(5, 5, 25)},
                                'C': {(4, 4, 16)}, 'D': {(5, 9, 45)}})
        self.assertEqual(len(rows(self.db, 'SELECT * FROM packet_deliveries')), 8)
        for delivery in rows(self.db, 'SELECT * FROM packet_deliveries'):
            self.assertEqual(delivery['generation'], 1)
            self.assertEqual(delivery['epoch'], 1)
        self.assertTrue(replay(str(self.path))['verified'])

    def test_directed_capsule_is_board_bound_and_not_a_shared_capsule(self):
        self.sign_directed()
        # The W board cannot consume the capsule generated for E.
        shared = self.execute('directed-1:gpu-e', 'A', 'gpu-w', 'container-w')
        self.assertEqual(shared['decision'], 'packet_capsule_board_mismatch')
        self.assertEqual(rows(self.db, "SELECT * FROM packet_deliveries WHERE device='gpu-w'"), [])
        relabel = self.sign_mirror(capsule='directed-1:gpu-e')
        self.assertEqual(relabel['decision'], 'packet_capsule_conflict')
        self.assertEqual(relabel['published_contract'], 'directed')
        self.assertTrue(replay(str(self.path))['verified'])

    def test_published_mode_latches_and_the_first_result_seals_the_capsule(self):
        self.sign_mirror()
        latched = self.sign_mirror(capsule='mirror-1', requests=REQUESTS, mode=0,
                                   event_id='sign-latched')
        self.assertEqual(latched['decision'], 'packet_mode_latched')
        self.assertEqual(latched['mode'], 1)
        reused = self.sign_mirror(capsule='mirror-1', requests=REQUESTS, mode=1,
                                  event_id='sign-reused')
        self.assertEqual(reused['decision'], 'packet_capsule_reused')

        first = self.execute('mirror-1', 'A', 'gpu-e', 'container-e', event_id='first-A-E')
        self.assertEqual(first['decision'], 'packet_executed')
        resent = self.execute('mirror-1', 'A', 'gpu-e', 'container-e', event_id='first-A-E')
        self.assertEqual(resent, first)
        self.assertEqual(len(rows(self.db, 'SELECT * FROM packet_deliveries')), 1)

        sealed = self.sign_mirror(capsule='mirror-1', requests=REQUESTS, mode=0,
                                  event_id='sign-sealed')
        self.assertEqual(sealed['decision'], 'packet_capsule_sealed')
        wrong_mode = self.execute('mirror-1', 'A', 'gpu-e', 'container-e',
                                  packet=[0, 6, 9], event_id='wrong-mode-bytes')
        self.assertEqual(wrong_mode['decision'], 'packet_mode_latched')
        wrong_bytes = self.execute('mirror-1', 'A', 'gpu-e', 'container-e',
                                   packet=[1, 4, 9], event_id='wrong-matched-mode-bytes')
        self.assertEqual(wrong_bytes['decision'], 'packet_bytes_mismatch')
        self.assertEqual(len(rows(self.db, 'SELECT * FROM packet_runs')), 1)
        self.assertTrue(replay(str(self.path))['verified'])

    def test_rebind_blocks_the_old_permit_while_the_receipt_still_verifies(self):
        self.sign_mirror(requests=[A, C])
        first_event = 'rebind-A-E'
        first = self.execute('mirror-1', 'A', 'gpu-e', 'container-e', event_id=first_event)
        self.assertEqual(first['decision'], 'packet_executed')
        resent = self.execute('mirror-1', 'A', 'gpu-e', 'container-e', event_id=first_event)
        self.assertEqual(resent, first)
        self.assertEqual(len(rows(self.db, 'SELECT * FROM packet_deliveries')), 1)

        self.step('inventory', event_id='p2', op='plugin-register', id='plugin-a',
                  uid='plugin-new', epoch=2)
        for device, slot, serial in (('gpu-e', '0000:01', 'serial-e'),
                                     ('gpu-w', '0000:02', 'serial-w')):
            self.step('inventory', event_id='re-id-' + device, op='device-identify',
                      id=device, plugin='plugin-a', epoch=2, slot=slot, serial=serial,
                      model='gpu-x', topology='rack-a')
            self.step('inventory', event_id='re-profile-' + device, op='packet-profile',
                      device=device, epoch=2,
                      family='E' if device == 'gpu-e' else 'W')
        for device, allocation, container, _ in TARGETS:
            self.assertEqual(self.step('runtime', event_id='rebind-' + device,
                                       op='rebind-confirm', id='rebind-' + device,
                                       allocation=allocation, container_uid=container,
                                       plugin_epoch=2,
                                       runtime_receipt='runtime-' + device)['decision'],
                             'device_rebound')

        stale = self.execute('mirror-1', 'A', 'gpu-e', 'container-e', generation=2,
                             event_id='after-rebind')
        self.assertEqual(stale['decision'], 'packet_permit_stale')
        self.assertEqual(stale['signed_generation'], 1)
        self.assertEqual(stale['allocation_generation'], 2)
        self.assertEqual(self.execute('mirror-1', 'A', 'gpu-e', 'container-e',
                                      generation=1, event_id='old-generation')['decision'],
                         'packet_target_unavailable')
        self.assertEqual(len(rows(self.db, 'SELECT * FROM packet_runs')), 1)

        receipt = self.step('runtime', event_id='receipt-A-E', op='packet-receipt',
                            capsule='mirror-1', request='A', device='gpu-e')
        self.assertEqual(receipt['decision'], 'packet_receipt_verified')
        self.assertTrue(receipt['verified'])
        self.assertEqual(receipt['packet'], [1, 3, 9])
        self.assertEqual((receipt['width'], receipt['stride'], receipt['work']), (6, 9, 54))
        self.assertEqual(receipt['generation'], 1)
        self.assertEqual(receipt['delivery_event'], first_event)
        self.assertTrue(replay(str(self.path))['verified'])

    def test_odd_width_cannot_match_the_non_default_common_mode(self):
        self.assertIsNone(packet.encode_operands('E', 1, 5, 5))
        self.assertIsNone(packet.encode_operands('W', 1, 5, 5))
        self.assertIsNone(packet.common_packet(['E', 'W'], 1, 5, 5))
        self.assertEqual(packet.common_packet(['E', 'W'], 0, 5, 5), [0, 5, 5])

        signed = self.sign_mirror()
        self.assertNotIn('B', {x['id'] for x in signed['approved']})
        self.assertEqual(self.execute('mirror-1', 'B', 'gpu-w', 'container-w')['decision'],
                         'packet_request_unavailable')
        # The rejected request gains no late permit by replaying the batch.
        late = self.sign_mirror(capsule='mirror-3', requests=[B], mode=1)
        self.assertEqual(late['decision'], 'packet_contract_locked')
        self.assertEqual(len(rows(self.db, 'SELECT * FROM packet_runs')), 0)
        self.assertTrue(replay(str(self.path))['verified'])

    def test_signed_bytes_still_wait_for_the_real_startup_receipt(self):
        self.step('inventory', event_id='late-id', op='device-identify', id='gpu-late',
                  plugin='plugin-a', epoch=1, slot='0000:03', serial='serial-late',
                  model='gpu-x', topology='rack-a')
        self.step('allocate', event_id='late-quota', op='quota', tenant='t1', limit=3)
        self.step('allocate', event_id='late-eval', op='request-evaluate', id='req-late',
                  tenant='t1', model='gpu-x', topology='rack-a')
        self.step('allocate', event_id='late-reserve', op='device-reserve', id='alloc-late',
                  request='req-late', device='gpu-late', holder='container-late')
        self.step('inventory', event_id='late-profile', op='packet-profile',
                  device='gpu-late', epoch=1, family='E')
        signed = self.step('runtime', event_id='late-sign', op='capsule-sign',
                           contract='mirror', capsule='late-capsule',
                           boards=[{'device': 'gpu-late', 'epoch': 1,
                                    'allocation': 'alloc-late'}], requests=[A], mode=1)
        self.assertEqual(signed['decision'], 'packet_capsule_published')
        self.assertEqual(signed['approved'][0]['packet'], [1, 3, 9])
        early = self.step('runtime', event_id='late-exec-early', op='packet-execute',
                          capsule='late-capsule', request='A', allocation='alloc-late',
                          container='container-late', generation=1)
        self.assertEqual(early['decision'], 'packet_target_unavailable')
        self.assertEqual(rows(self.db, 'SELECT * FROM packet_runs'), [])
        self.assertEqual(self.step('runtime', event_id='late-start', op='startup-confirm',
                                   id='late-start', allocation='alloc-late',
                                   device='gpu-late', plugin_epoch=1,
                                   container_uid='container-late')['decision'],
                         'device_delivered')
        executed = self.step('runtime', event_id='late-exec', op='packet-execute',
                             capsule='late-capsule', request='A', allocation='alloc-late',
                             container='container-late', generation=1)
        self.assertEqual((executed['decision'], executed['width'], executed['stride'],
                          executed['work']), ('packet_executed', 6, 9, 54))
        self.assertEqual(rows(self.db, 'SELECT family,packet,width,stride FROM packet_runs'),
                         [{'family': 'E', 'packet': '010309', 'width': 6, 'stride': 9}])
        self.assertTrue(replay(str(self.path))['verified'])

    def test_arbitrary_positive_byte_operands_are_signed_without_hardcoding(self):
        general = [
            {'id': 'wide', 'width': 200, 'stride': 17, 'weight': 4},
            {'id': 'odd', 'width': 255, 'stride': 3, 'weight': 2},
        ]
        mirror = self.sign_mirror(requests=general)
        self.assertEqual([x['id'] for x in mirror['approved']], ['wide'])
        self.assertEqual(mirror['approved'][0]['packet'], [1, 100, 17])
        self.assertEqual(mirror['approved'][0]['packets']['gpu-w'], [1, 100, 17])
        self.assertEqual(mirror['rejected'][0]['request'], 'odd')

        directed = self.sign_directed(capsule='directed-any', requests=general)
        packets = {x['request']: x['packets'] for x in directed['approved']}
        self.assertEqual(packets['wide'], {'gpu-e': [0, 200, 17], 'gpu-w': [0, 17, 200]})
        self.assertEqual(packets['odd'], {'gpu-e': [0, 255, 3], 'gpu-w': [0, 3, 255]})
        result = self.execute('directed-any:gpu-w', 'odd', 'gpu-w', 'container-w')
        self.assertEqual((result['width'], result['stride'], result['work']), (255, 3, 765))
        self.assertTrue(replay(str(self.path))['verified'])


if __name__ == '__main__':
    unittest.main()
