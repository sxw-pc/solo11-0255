"""Deliver fixed local byte packets and signed capsule contracts to two synthetic boards."""
from .store import one, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS packet_profiles(
    device TEXT NOT NULL, epoch INTEGER NOT NULL, family TEXT NOT NULL,
    PRIMARY KEY(device,epoch)
);
CREATE TABLE IF NOT EXISTS packet_batch_modes(
    id TEXT PRIMARY KEY, mode INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS packet_runs(
    event_id TEXT PRIMARY KEY, allocation TEXT NOT NULL, family TEXT NOT NULL,
    packet TEXT NOT NULL, width INTEGER NOT NULL, stride INTEGER NOT NULL,
    work INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS packet_capsules(
    id TEXT PRIMARY KEY, contract TEXT NOT NULL, group_id TEXT NOT NULL,
    mode INTEGER NOT NULL, sealed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS packet_capsule_boards(
    capsule TEXT NOT NULL, device TEXT NOT NULL, epoch INTEGER NOT NULL,
    family TEXT NOT NULL, allocation TEXT NOT NULL, generation INTEGER NOT NULL,
    PRIMARY KEY(capsule,device)
);
CREATE TABLE IF NOT EXISTS packet_capsule_commands(
    capsule TEXT NOT NULL, request TEXT NOT NULL, width INTEGER NOT NULL,
    stride INTEGER NOT NULL, weight INTEGER NOT NULL, packet TEXT NOT NULL,
    PRIMARY KEY(capsule,request)
);
CREATE TABLE IF NOT EXISTS packet_permits(
    capsule TEXT NOT NULL, request TEXT NOT NULL, device TEXT NOT NULL,
    epoch INTEGER NOT NULL, family TEXT NOT NULL, allocation TEXT NOT NULL,
    generation INTEGER NOT NULL, packet TEXT NOT NULL, mode INTEGER NOT NULL,
    PRIMARY KEY(capsule,request,device)
);
CREATE TABLE IF NOT EXISTS packet_deliveries(
    event_id TEXT PRIMARY KEY, capsule TEXT NOT NULL, request TEXT NOT NULL,
    device TEXT NOT NULL, family TEXT NOT NULL, allocation TEXT NOT NULL,
    generation INTEGER NOT NULL, epoch INTEGER NOT NULL, packet TEXT NOT NULL,
    width INTEGER NOT NULL, stride INTEGER NOT NULL, work INTEGER NOT NULL
);
"""


def bind_profile(db, cmd):
    device = one(db, """SELECT d.id FROM devices d JOIN plugins p ON p.id=d.plugin
        WHERE d.id=? AND d.status='healthy' AND d.epoch=? AND d.epoch=p.epoch""",
        (cmd['device'],cmd['epoch']))
    if not device or cmd['family'] not in ('E','W'):
        return {'decision':'packet_profile_unavailable'}
    repo = (device['id'],cmd['epoch'])
    old = one(db,'SELECT family FROM packet_profiles WHERE device=? AND epoch=?',repo)
    if old:
        outcome = 'packet_profile_reused' if old['family'] == cmd['family'] else 'packet_profile_conflict'
        return {'decision':outcome}
    db.execute('INSERT INTO packet_profiles VALUES(?,?,?)',(*repo,cmd['family']))
    return {'decision':'packet_profile_recorded'}


def latch_mode(db, cmd):
    if type(cmd['mode']) is not int or cmd['mode'] not in (0,1):
        return {'decision': 'invalid_batch_mode'}
    previous = one(db, 'SELECT mode FROM packet_batch_modes WHERE id=?', (cmd['batch'],))
    if previous:
        outcome = 'packet_batch_reused' if previous['mode'] == cmd['mode'] else 'packet_mode_latched'
        return {'decision': outcome}
    db.execute('INSERT INTO packet_batch_modes VALUES(?,?)', (cmd['batch'],cmd['mode']))
    return {'decision':'packet_mode_latched_new','mode':cmd['mode']}


def decode_packet(family, packet):
    """Run the live original decoder of one board over raw packet bytes."""
    if not isinstance(packet, list) or len(packet) != 3:
        return None
    if any(type(v) is not int or not 0 <= v <= 255 for v in packet):
        return None
    mode, x, y = packet
    if mode == 0:
        width, stride = (x, y) if family == 'E' else (y, x)
    elif mode == 1 and x <= 127:
        width, stride = 2 * x, y
    else:
        return None
    if not 1 <= width <= 255 or not 1 <= stride <= 255:
        return None
    return width, stride


def encode_operands(family, mode, width, stride):
    """Reverse-search the bytes one board must receive for real operands."""
    if type(mode) is not int or mode not in (0,1):
        return None
    if type(width) is not int or type(stride) is not int:
        return None
    if not 1 <= width <= 255 or not 1 <= stride <= 255:
        return None
    if family not in ('E','W'):
        return None
    if mode == 0:
        x, y = (width, stride) if family == 'E' else (stride, width)
        packet = [0, x, y]
    else:
        if width % 2 or width // 2 > 127:
            return None
        packet = [1, width // 2, stride]
    return packet if decode_packet(family, packet) == (width, stride) else None


def common_packet(families, mode, width, stride):
    """One byte string that every signed board restores to the same operands."""
    if not families or any(f not in ('E','W') for f in families):
        return None
    if type(width) is not int or type(stride) is not int:
        return None
    if not 1 <= width <= 255 or not 1 <= stride <= 255:
        return None
    if mode == 0:
        # E and W interpret (x,y) in opposite argument order.  One shared byte
        # string therefore only agrees on symmetric operands.
        if set(families) != {'E'} and set(families) != {'W'} and width != stride:
            return None
        if set(families) == {'W'}:
            packet = [0, stride, width]
        elif set(families) == {'E'}:
            packet = [0, width, stride]
        else:
            packet = [0, width, width]
    elif mode == 1:
        if width % 2 or width // 2 > 127:
            return None
        packet = [1, width // 2, stride]
    else:
        return None
    return packet if all(decode_packet(f, packet) == (width, stride) for f in families) else None


def _resolve_board(db, board):
    if not isinstance(board, dict):
        return None, 'invalid_board'
    device = one(db, """SELECT d.id,d.epoch,d.status,p.epoch AS plugin_epoch,
        p.status AS plugin_status FROM devices d JOIN plugins p ON p.id=d.plugin
        WHERE d.id=?""", (board.get('device'),))
    if not device or device['status'] != 'healthy' or device['plugin_status'] != 'active':
        return None, 'packet_board_unavailable'
    epoch = board.get('epoch', device['epoch'])
    if type(epoch) is not int or epoch != device['epoch'] or epoch != device['plugin_epoch']:
        return None, 'packet_board_unavailable'
    profile = one(db,'SELECT family FROM packet_profiles WHERE device=? AND epoch=?',(device['id'],epoch))
    if not profile or profile['family'] not in ('E','W'):
        return None, 'packet_profile_unavailable'
    family = board.get('family', profile['family'])
    if family != profile['family']:
        return None, 'packet_profile_conflict'
    allocation = one(db,"""SELECT id,device,device_epoch,generation,status
        FROM allocations WHERE id=?""", (board.get('allocation'),))
    if (not allocation or allocation['device'] != device['id'] or
            allocation['status'] not in ('reserved','running') or
            allocation['device_epoch'] != epoch):
        return None, 'packet_allocation_unavailable'
    return {'device':device['id'],'epoch':epoch,'family':family,
            'allocation':allocation['id'],'generation':allocation['generation'],
            'mode':board.get('mode', 0)}, None


def _normalize_requests(cmd):
    requests = cmd.get('requests')
    if not isinstance(requests,list) or not requests:
        return None, {'decision':'invalid_request_set'}
    order = []
    seen = set()
    for request in requests:
        if not isinstance(request,dict):
            return None, {'decision':'invalid_request_set'}
        request_id = request.get('id')
        if not isinstance(request_id,str) or not request_id or request_id in seen:
            return None, {'decision':'invalid_request_set'}
        seen.add(request_id)
        width, stride = request.get('width'), request.get('stride')
        weight = request.get('weight', 1)
        if (type(width) is not int or type(stride) is not int or
                not 1 <= width <= 255 or not 1 <= stride <= 255):
            return None, {'decision':'invalid_request_operands'}
        if type(weight) is not int or weight < 0:
            return None, {'decision':'invalid_request_weight'}
        order.append({'id':request_id,'width':width,'stride':stride,'weight':weight})
    return order, None


def _rejection(request, reason, detail):
    return {'request':request['id'],'width':request['width'],'stride':request['stride'],
            'weight':request['weight'],'reason':reason,'detail':detail}


def _mirror_rejections(families, mode, requests, candidates, approved_ids):
    rejected = []
    for request in requests:
        if request['id'] in approved_ids:
            continue
        other = [m for m in (0,1)
                 if common_packet(families, m, request['width'], request['stride']) is not None]
        if other:
            rejected.append(_rejection(request,'packet_mode_incompatible',
                'encodable only in common mode %s; the capsule latched mode %d and '
                'candidate sets from incompatible modes cannot be merged' % (other[0], mode)))
        elif request['width'] % 2:
            rejected.append(_rejection(request,'packet_operand_not_representable',
                'mode 1 decodes (2*x,y), so width %d is not an even operand; mode 0 publishes '
                'one byte string but E and W decode argument order differently' % request['width']))
        else:
            rejected.append(_rejection(request,'packet_board_decode_mismatch',
                'one mode 0 byte string decodes to (width,stride) on E but (stride,width) on W '
                'for %d,%d' % (request['width'], request['stride'])))
    return rejected


def _insert_board(db, capsule, board):
    db.execute('INSERT INTO packet_capsule_boards VALUES(?,?,?,?,?,?)',
               (capsule,board['device'],board['epoch'],board['family'],
                board['allocation'],board['generation']))


def _insert_command(db, capsule, approved):
    db.execute('INSERT INTO packet_capsule_commands VALUES(?,?,?,?,?,?)',
               (capsule,approved['id'],approved['width'],approved['stride'],
                approved['weight'],bytes(approved['packet']).hex()))


def _insert_permit(db, capsule, board, approved, mode):
    db.execute('INSERT INTO packet_permits VALUES(?,?,?,?,?,?,?,?,?)',
               (capsule,approved['id'],board['device'],board['epoch'],board['family'],
                board['allocation'],board['generation'],bytes(approved['packet']).hex(),mode))


def _publish_group(db, capsule, contract, group, mode, boards, approved):
    db.execute('INSERT INTO packet_capsules VALUES(?,?,?,?,?)',(capsule,contract,group,mode,0))
    for board in boards:
        _insert_board(db,capsule,board)
    for item in approved:
        _insert_command(db,capsule,item)
        for board in boards:
            _insert_permit(db,capsule,board,item,mode)


def _sign_mirror(db, cmd, capsule, group, boards, requests):
    families = [board['family'] for board in boards]
    requested = cmd.get('mode')
    if requested is not None and (type(requested) is not int or requested not in (0,1)):
        return {'decision':'invalid_batch_mode'}
    old = one(db,'SELECT * FROM packet_capsules WHERE id=?',(capsule,))
    if old:
        if old['sealed']:
            return {'decision':'packet_capsule_sealed','capsule':capsule}
        if old['contract'] != 'mirror':
            return {'decision':'packet_capsule_conflict','capsule':capsule,
                    'published_contract':old['contract']}
        # A published capsule keeps its latched mode; a re-sign only reuses.
        mode = old['mode']
        if requested is not None and requested != mode:
            return {'decision':'packet_mode_latched','capsule':capsule,'mode':mode}
    elif rows(db,'SELECT id FROM packet_capsules WHERE group_id=?',(group,)):
        previous = rows(db,'SELECT id FROM packet_capsules WHERE group_id=?',(group,))
        return {'decision':'packet_contract_locked','group':group,
                'capsules':[x['id'] for x in previous]}
    candidates = {}
    for candidate_mode in (0,1):
        candidates[candidate_mode] = [
            {'id':r['id'],'width':r['width'],'stride':r['stride'],'weight':r['weight'],
             'packet':common_packet(families,candidate_mode,r['width'],r['stride'])}
            for r in requests
            if common_packet(families,candidate_mode,r['width'],r['stride']) is not None]
    if old:
        mode = old['mode']
    elif requested is not None:
        mode = requested
    else:
        # Maximise delivered weight inside one common hardware mode.  A tie
        # prefers the default mode 0.  Candidate sets from modes 0 and 1 are
        # never combined.
        scored = [(sum(x['weight'] for x in candidates[m]), -m, m) for m in (0,1)]
        mode = max(scored)[2]
    approved = candidates[mode]
    approved_ids = {x['id'] for x in approved}
    rejected = _mirror_rejections(families,mode,requests,candidates,approved_ids)
    if not approved:
        return {'decision':'packet_contract_unavailable','contract':'mirror',
                'group':group,'capsule':capsule,'bases':[r['id'] for r in requests],
                'rejected':rejected}
    if old:
        return {'decision':'packet_capsule_reused','capsule':capsule,'mode':old['mode']}
    published = []
    for item in approved:
        item = dict(item, packets={board['device']:item['packet'] for board in boards})
        published.append(item)
    _publish_group(db,capsule,'mirror',group,mode,boards,published)
    public = [{k:v for k,v in item.items() if k != 'packets'} | {'packets':item['packets']}
              for item in published]
    return {'decision':'packet_capsule_published','contract':'mirror','group':group,
            'capsule':capsule,'mode':mode,'weight':sum(x['weight'] for x in approved),
            'approved':public,'rejected':rejected}


def _sign_directed(db, cmd, base, group, boards, requests):
    modes = cmd.get('modes')
    if modes is not None and not isinstance(modes,dict):
        return {'decision':'invalid_batch_modes'}
    choices = {}
    for board in boards:
        mode = (modes or {}).get(board['device'], board.get('mode', 0))
        if type(mode) is not int or mode not in (0,1):
            return {'decision':'invalid_batch_mode'}
        choices[board['device']] = mode
    approved, rejected = [], []
    for request in requests:
        packets, failed = {}, None
        for board in boards:
            packet = encode_operands(board['family'],choices[board['device']],
                                     request['width'],request['stride'])
            if packet is None:
                failed = board
                break
            packets[board['device']] = packet
        if failed:
            rejected.append(_rejection(request,'packet_operand_not_representable',
                'board %s family %s cannot encode width=%d stride=%d in latched mode %d' % (
                    failed['device'],failed['family'],request['width'],request['stride'],
                    choices[failed['device']])))
        else:
            approved.append({'id':request['id'],'width':request['width'],
                             'stride':request['stride'],'weight':request['weight'],
                             'packets':packets})
    if not approved:
        return {'decision':'packet_contract_unavailable','contract':'directed',
                'group':group,'capsules':[base+':'+b['device'] for b in boards],
                'bases':[r['id'] for r in requests],'rejected':rejected}
    present = rows(db,'SELECT id,contract,mode,sealed FROM packet_capsules WHERE group_id=?',(group,))
    if present:
        for board in boards:
            name = base+':'+board['device']
            old = [c for c in present if c['id'] == name]
            if not old:
                return {'decision':'packet_contract_locked','group':group,
                        'capsules':[c['id'] for c in present]}
            if old[0]['sealed']:
                return {'decision':'packet_capsule_sealed','capsule':name}
            if old[0]['contract'] != 'directed':
                return {'decision':'packet_capsule_conflict','capsule':name,
                        'published_contract':old[0]['contract']}
            if old[0]['mode'] != choices[board['device']]:
                return {'decision':'packet_mode_latched','capsule':name,
                        'mode':old[0]['mode']}
        return {'decision':'packet_capsule_reused','group':group,
                'capsules':[base+':'+b['device'] for b in boards]}
    capsules = []
    for board in boards:
        name = base+':'+board['device']
        mode = choices[board['device']]
        items = [x for x in approved if x['packets'][board['device']] is not None]
        db.execute('INSERT INTO packet_capsules VALUES(?,?,?,?,?)',(name,'directed',group,mode,0))
        _insert_board(db,name,board)
        for item in items:
            packet = item['packets'][board['device']]
            _insert_command(db,name,{
                'id':item['id'],'width':item['width'],'stride':item['stride'],
                'weight':item['weight'],'packet':packet})
            _insert_permit(db,name,board,{
                'id':item['id'],'width':item['width'],'stride':item['stride'],
                'weight':item['weight'],'packet':packet},mode)
        capsules.append({'capsule':name,'device':board['device'],'family':board['family'],
                         'mode':mode,'allocation':board['allocation'],
                         'generation':board['generation'],
                         'approved':[dict(x,packet=x['packets'][board['device']])
                                     for x in approved]})
    public = [{'id':x['id'],'request':x['id'],'width':x['width'],'stride':x['stride'],
               'weight':x['weight'],'packets':x['packets']} for x in approved]
    return {'decision':'packet_capsule_published','contract':'directed','group':group,
            'capsules':capsules,'approved':public,'rejected':rejected,
            'weight':sum(x['weight'] for x in approved)}


def sign_capsule(db, cmd):
    contract = cmd.get('contract')
    if contract not in ('mirror','directed'):
        return {'decision':'invalid_contract'}
    capsule = cmd.get('capsule')
    if not isinstance(capsule,str) or not capsule:
        return {'decision':'invalid_capsule'}
    requests, error = _normalize_requests(cmd)
    if error:
        return error
    raw_boards = cmd.get('boards')
    if not isinstance(raw_boards,list) or not raw_boards:
        return {'decision':'invalid_board'}
    boards, seen = [], set()
    for raw in raw_boards:
        board, reason = _resolve_board(db,raw)
        if reason:
            return {'decision':reason,'board':raw.get('device') if isinstance(raw,dict) else None}
        if board['device'] in seen:
            return {'decision':'invalid_board','board':board['device']}
        seen.add(board['device'])
        boards.append(board)
    if contract == 'mirror':
        # One shared capsule per live board binding: a second capsule cannot be
        # issued later to smuggle a request the published common mode rejected.
        # After a genuine rebind (new epoch) the binding is a different contract
        # and a fresh capsule may be signed.
        group = 'mirror:'+','.join(sorted(
            '%s@%d' % (b['device'],b['epoch']) for b in boards))
        return _sign_mirror(db,cmd,capsule,group,boards,requests)
    group = cmd.get('group', capsule)
    return _sign_directed(db,cmd,capsule,group,boards,requests)


def _lease(db, cmd):
    return one(db,"""SELECT a.id, a.generation, d.id AS device, d.epoch,
        q.family FROM allocations a JOIN devices d ON d.id=a.device
        JOIN plugins p ON p.id=d.plugin JOIN packet_profiles q ON q.device=d.id AND q.epoch=d.epoch
        WHERE a.id=? AND a.status='running' AND a.holder=? AND a.generation=?
          AND d.status='healthy' AND d.epoch=a.device_epoch AND p.epoch=d.epoch""",
        (cmd['allocation'],cmd['container'],cmd['generation']))


def _decode_packet_run(db, cmd, lease, packet, capsule=None, request=None):
    width, stride = decode_packet(lease['family'], packet)
    work = width * stride
    packet_hex = bytes(packet).hex()
    db.execute('INSERT INTO packet_runs VALUES(?,?,?,?,?,?,?)',
               (cmd['event_id'],lease['id'],lease['family'],packet_hex,width,stride,work))
    if capsule is not None:
        db.execute('INSERT INTO packet_deliveries VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                   (cmd['event_id'],capsule,request,lease['device'],lease['family'],
                    lease['id'],lease['generation'],lease['epoch'],packet_hex,
                    width,stride,work))
        db.execute('UPDATE packet_capsules SET sealed=1 WHERE id=?',(capsule,))
    return width, stride, work


def _execute_capsule(db, cmd):
    capsule = one(db,'SELECT * FROM packet_capsules WHERE id=?',(cmd['capsule'],))
    if not capsule:
        return {'decision':'packet_capsule_unavailable'}
    lease = _lease(db,cmd)
    if not lease:
        return {'decision':'packet_target_unavailable'}
    if cmd.get('device') is not None and cmd['device'] != lease['device']:
        return {'decision':'packet_capsule_board_mismatch','device':lease['device']}
    board = one(db,'SELECT * FROM packet_capsule_boards WHERE capsule=? AND device=?',
                (cmd['capsule'],lease['device']))
    if not board:
        return {'decision':'packet_capsule_board_mismatch','device':lease['device'],
                'capsule':cmd['capsule']}
    request = cmd.get('request')
    permit = one(db,'SELECT * FROM packet_permits WHERE capsule=? AND request=? AND device=?',
                 (cmd['capsule'],request,lease['device']))
    if not permit:
        return {'decision':'packet_request_unavailable','capsule':cmd['capsule'],
                'request':request}
    command = one(db,'SELECT * FROM packet_capsule_commands WHERE capsule=? AND request=?',
                  (cmd['capsule'],request))
    if not command or bytes.fromhex(command['packet']).hex() != permit['packet']:
        return {'decision':'packet_request_unavailable','capsule':cmd['capsule'],
                'request':request}
    if (permit['allocation'] != lease['id'] or permit['generation'] != lease['generation'] or
            permit['epoch'] != lease['epoch'] or permit['family'] != lease['family']):
        return {'decision':'packet_permit_stale','capsule':cmd['capsule'],
                'request':request,'signed_generation':permit['generation'],
                'allocation_generation':lease['generation'],'signed_epoch':permit['epoch'],
                'device_epoch':lease['epoch']}
    packet = list(bytes.fromhex(permit['packet']))
    supplied = cmd.get('packet')
    if supplied is not None:
        if (not isinstance(supplied,list) or not supplied or
                (type(supplied[0]) is int and supplied[0] != capsule['mode'])):
            return {'decision':'packet_mode_latched','capsule':cmd['capsule'],
                    'mode':capsule['mode']}
        if supplied != packet:
            return {'decision':'packet_bytes_mismatch','capsule':cmd['capsule'],
                    'request':request,'expected':packet}
    if packet[0] != capsule['mode'] or permit['mode'] != capsule['mode']:
        return {'decision':'packet_mode_latched','capsule':cmd['capsule'],
                'mode':capsule['mode']}
    decoded = decode_packet(lease['family'],packet)
    if decoded != (command['width'],command['stride']):
        return {'decision':'packet_decode_mismatch','capsule':cmd['capsule'],
                'request':request,'packet':packet}
    width, stride, work = _decode_packet_run(db,cmd,lease,packet,cmd['capsule'],request)
    return {'decision':'packet_executed','capsule':cmd['capsule'],'request':request,
            'device':lease['device'],'family':lease['family'],'generation':lease['generation'],
            'packet':packet,'width':width,'stride':stride,'work':work}


def execute(db, cmd):
    if 'capsule' in cmd:
        return _execute_capsule(db,cmd)
    lease = _lease(db,cmd)
    if not lease:
        return {'decision':'packet_target_unavailable'}
    fields = cmd['packet']
    if not isinstance(fields, list) or len(fields) != 3 or any(type(v) is not int or not 0 <= v <= 255 for v in fields):
        return {'decision':'invalid_command_bytes'}
    mode,x,y = fields
    if 'batch' in cmd:
        batch = one(db, 'SELECT mode FROM packet_batch_modes WHERE id=?', (cmd['batch'],))
        if not batch or batch['mode'] != mode:
            return {'decision':'packet_mode_latched'}
    if mode == 0:
        width,stride = (x,y) if lease['family'] == 'E' else (y,x)
    elif mode == 1 and x <= 127:
        width,stride = 2*x,y
    else:
        return {'decision':'unsupported_command_format'}
    if not 1 <= width <= 255 or not 1 <= stride <= 255:
        return {'decision':'invalid_command_operands'}
    width,stride,work = _decode_packet_run(db,cmd,lease,fields)
    return {'decision':'packet_executed', 'width':width, 'stride':stride, 'work':work}


def receipt(db, cmd):
    """Re-emit and re-verify a completed delivery from its original bytes."""
    capsule, request, device = cmd.get('capsule'), cmd.get('request'), cmd.get('device')
    sql = 'SELECT * FROM packet_deliveries WHERE capsule=?'
    args = [capsule]
    if request is not None:
        sql += ' AND request=?'
        args.append(request)
    if device is not None:
        sql += ' AND device=?'
        args.append(device)
    delivery = one(db, sql+' ORDER BY rowid LIMIT 1', tuple(args))
    if not delivery:
        return {'decision':'packet_receipt_unavailable','capsule':capsule,
                'request':request,'device':device}
    packet = list(bytes.fromhex(delivery['packet']))
    decoded = decode_packet(delivery['family'],packet)
    verified = decoded == (delivery['width'],delivery['stride'])
    return {'decision':'packet_receipt_verified' if verified else 'packet_receipt_mismatch',
            'capsule':capsule,'request':request,'device':delivery['device'],
            'family':delivery['family'],'allocation':delivery['allocation'],
            'generation':delivery['generation'],'epoch':delivery['epoch'],
            'delivery_event':delivery['event_id'],'packet':packet,
            'width':delivery['width'],'stride':delivery['stride'],'work':delivery['work'],
            'verified':verified}
