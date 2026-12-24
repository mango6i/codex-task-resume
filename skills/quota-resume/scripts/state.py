"""Persistent quota queue. Standard library only; never sends or infers."""
import argparse
import contextlib
import json
import math
import os
from pathlib import Path
import sys
import time
import uuid
import recovery_schedule

VERSION = 1
DEFAULT_MESSAGE = "请从上次中断的位置衔接，继续完成本对话中尚未完成的工作。沿用原有目标、要求和权限，跳过已经完成的内容；对完成一半的部分，保留已有成果并继续完成。推进剩余修改及必要验证，直至达到原定完成标准，无需额外汇报结果。"
TERMINAL = {'sent', 'reserved', 'uncertain', 'completed', 'user_paused',
            'awaiting_input', 'excluded', 'expired'}
ASSESSMENTS = {'unknown', 'incomplete', 'quota_interrupted', 'completed',
               'user_paused', 'awaiting_input'}


def data_dir():
    if os.name == 'nt':
        root = os.environ.get('LOCALAPPDATA')
        if not root:
            raise ValueError('LOCALAPPDATA is unavailable; specify --state')
        return Path(root) / 'SkillHubQuotaResume'
    return Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'skillhub-quota-resume'


def number(value, name, minimum=0, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{name} must be a finite number')
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f'{name} is out of range')
    return value


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def atomic_write(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('x', encoding='utf-8', newline='\n') as stream:
            json.dump(obj, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(temp, path)
                break
            except PermissionError as error:
                # Windows readers/antivirus can briefly deny replacement.
                # Never overwrite in place or discard the old durable ledger.
                if getattr(error, 'winerror', None) not in {5, 32, 33} or attempt == 4:
                    raise
                time.sleep(.05 * (attempt+1))
    finally:
        if temp.exists():
            temp.unlink()


@contextlib.contextmanager
def locked(path):
    """OS-owned lock releases automatically on crash; no stale PID heuristics."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lockfile = path.with_name(path.name + '.lock')
    with lockfile.open('a+b') as stream:
        deadline = time.monotonic() + 3
        while True:
            try:
                stream.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ValueError('State is busy; defer until the next event')
                time.sleep(0.05)
        try:
            # Windows permits locking beyond EOF. Initialize only after owning
            # the byte range: two first writers must not flush into a range
            # that the other process has already locked.
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b'0')
                stream.flush()
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def account_history(queue):
    """Index previous bindings in ledger order, without reviving old deliveries."""
    origins, unavailable, delivered = {}, {}, set()
    for item in queue.values():
        turn = (item.get('threadId'), item.get('turnId'))
        if item.get('status') in {'reserved', 'sent', 'uncertain'}:
            delivered.add(turn)
        if item.get('exclusionReason') != 'account_rebound' or not item.get('accountId'):
            continue
        if not item.get('recoveryAccountSwitch'):
            # A manual rebind starts a new reset baseline, even for the same turn.
            identity = (*turn, item.get('windowKey'), item.get('capturedAt'))
            origins[identity] = item['accountId']
        account_turn = (*turn, item['accountId'])
        hold = item.get('recoveryHold') or {}
        if recovery_schedule.hold_reason(hold) == 'target_unavailable':
            unavailable[account_turn] = hold
        elif item.get('recoveryHoldReleasedAt'):
            # Older clients cleared holds on every login change. Absence
            # alone does not prove that a new work event released this hold.
            unavailable.pop(account_turn, None)
    return origins, unavailable, delivered


def load(path):
    s = read_json(path)
    if not isinstance(s, dict) or type(s.get('version')) is not int or s['version'] != VERSION:
        raise ValueError('Unsupported state version')
    if not isinstance(s.get('enabled'), bool):
        raise ValueError('Invalid saved monitoring switch; no action authorized')
    if 'monitoringRequested' in s and not isinstance(s['monitoringRequested'], bool):
        raise ValueError('Invalid saved monitoring preference; no action authorized')
    for key in ('accountId', 'controllerId'):
        if not isinstance(s.get(key), str) or not s[key].strip():
            raise ValueError('Invalid saved ownership; no action authorized')
    cfg = s.get('settings')
    if not isinstance(cfg, dict):
        raise ValueError('Invalid saved settings')
    if 'followCurrentAccount' in cfg and not isinstance(cfg['followCurrentAccount'], bool):
        raise ValueError('Invalid saved account-follow setting')
    for key, lo, hi in [('threshold', .01, 99), ('delaySeconds', 60, 3600),
                        ('checkSeconds', 30, 3600), ('expiryHours', 1, 720)]:
        number(cfg.get(key), key, lo, hi)
    if (not isinstance(cfg.get('message'), str) or not cfg['message'].strip()
            or len(cfg['message']) > 12000 or not isinstance(cfg.get('limitId'), str) or not cfg['limitId']):
        raise ValueError('Invalid saved continuation settings')
    scope = s.get('selection', {'mode': 'automatic', 'threads': {}})
    if (not isinstance(scope, dict) or scope.get('mode') not in {'automatic', 'selected'}
            or not isinstance(scope.get('threads'), dict)):
        raise ValueError('Invalid saved target scope; no action authorized')
    if (not isinstance(s.get('queue'), dict) or not isinstance(s.get('runtime'), dict)
            or any(not isinstance(item, dict) for item in s['queue'].values())):
        raise ValueError('Invalid saved queue or activity')
    if not isinstance(s.get('excluded'), list) or any(not isinstance(t, str) for t in s['excluded']):
        raise ValueError('Invalid saved exclusions; no action authorized')
    # Older automatic migrations only stored the previous login. A→B→A
    # must still respect A's original reset. Do not guess from the last hop.
    legacy = [item for item in s['queue'].values() if item.get('status') == 'pending'
              and item.get('recoveryAccountSwitch') and 'captureAccountId' not in item]
    if legacy:
        origins, unavailable, _ = account_history(s['queue'])
        for item in legacy:
            turn = (item['threadId'], item.get('turnId'))
            identity = (*turn, item.get('windowKey'), item.get('capturedAt'))
            item['captureAccountId'] = origins.get(identity)
            hold = unavailable.get((*turn, s['accountId']))
            if hold and not item.get('recoveryHold'):
                item['recoveryHold'] = hold.copy()
            item['dueAt'] = recovery_schedule.due_at(s, item)
    return s


def event(s, now, kind, **fields):
    s['events'] = (s.get('events', []) + [{'at': now, 'type': kind, **fields}])[-100:]


def quota(usage, limit_id):
    account = usage.get('accountId')
    if not isinstance(account, str) or not account.strip():
        raise ValueError('Live account identity unavailable')
    buckets = usage.get('rateLimitsByLimitId')
    if buckets:
        bucket = buckets.get(limit_id)
    else:
        legacy = usage.get('rateLimits') or {}
        bucket = legacy if legacy.get('limitId') == limit_id else None
    if not isinstance(bucket, dict):
        raise ValueError('Configured quota bucket unavailable')
    windows = []
    for field in ['primary', 'secondary', 'individualLimit']:
        w = bucket.get(field)
        if w is not None:
            if not isinstance(w, dict):
                raise ValueError('Malformed quota window')
            used = number(w.get('usedPercent'), 'usedPercent', 0, 100)
            duration = number(w.get('windowDurationMins'), 'windowDurationMins', 1)
            reset = number(w.get('resetsAt'), 'resetsAt', 1)
            windows.append({'used': used, 'duration': duration, 'reset': reset})
    short = [w for w in windows if w['duration'] == 300]
    if len(short) != 1:
        raise ValueError('An unambiguous five-hour quota window is required')
    w = short[0]
    return {'accountId': account, 'remaining': max(0, 100-w['used']),
            'reset': w['reset'], 'key': f'{limit_id}:{w["reset"]:.6f}'.rstrip('0').rstrip('.'),
            'allowed': usage.get('ordinaryUsageAllowed') is True
                       and bucket.get('spendControlReached', False) is False
                       and bucket.get('rateLimitReachedType') is None
                       and all(x['used'] < 100 for x in windows),
            'blockingReset': max((x['reset'] for x in windows if x['used'] >= 100), default=0)}


def validate_observation(obs, s, now):
    at = number(obs.get('observedAt'), 'observedAt', 1)
    if not -5 <= now-at <= 90:
        raise ValueError('Observation is stale or in the future')
    usage = obs.get('usage')
    if not isinstance(usage, dict):
        raise ValueError('Live quota required')
    q = quota(usage, s['settings']['limitId'])
    threads = obs.get('threads', [])
    if not isinstance(threads, list):
        raise ValueError('threads must be an array')
    indexed = {}
    for t in threads:
        if not isinstance(t, dict) or not isinstance(t.get('id'), str) or not t['id']:
            raise ValueError('Invalid thread identity')
        if t.get('assessment', 'unknown') not in ASSESSMENTS:
            raise ValueError('Unknown task assessment')
        if t['id'] in indexed and indexed[t['id']] != t:
            raise ValueError('Conflicting duplicate thread observations')
        indexed[t['id']] = t
    return q, indexed


def eligible(s, t):
    selection = s.get('selection', {})
    return (t.get('hostId') == 'local' and t.get('kind') == 'codex'
            and t.get('archived') is False and t.get('isSubagent') is False
            and t['id'] != s['controllerId'] and t['id'] not in s['excluded']
            and (selection.get('mode') != 'selected' or t['id'] in selection.get('threads', {})))


def canonical_quota(s, q):
    # The server can round the same reset timestamp by a second across reads.
    previous = s.get('lastQuota', {})
    if previous.get('key') and 'e+' not in previous['key'] and abs(previous.get('reset', 0)-q['reset']) <= 60:
        q['key'] = previous['key']
    return q


def runtime_threads(s, now):
    """Only fresh, identified work turns; selection alone proves no activity."""
    return [{'id': tid, 'hostId': 'local', 'kind': 'codex', 'archived': False,
             'isSubagent': False, 'status': 'active', 'assessment': 'unknown',
             'turnId': rt['turnId'], 'turnStartedAt': rt['startedAt'],
             'activityObservedAt': rt['seenAt'], 'purpose': 'task'}
            for tid, rt in s.get('runtime', {}).items()
            if rt.get('active') and not rt.get('awaitingAccountActivity')
            and rt.get('purpose') == 'task' and rt.get('turnId')
            and isinstance(rt.get('startedAt'), (int, float))
            and 0 <= now-rt.get('seenAt', 0) <= 90]


def start_monitoring(s, now):
    """A new activation cannot replay work captured before it was enabled."""
    s['monitoringStartedAt'] = now
    # Lifecycle records remain bound to exact turns. Do not freshen their
    # timestamps: only actual subsequent events can renew stale activity.
    s.setdefault('runtime', {})
    s['scheduledFor'] = None
    s['armRequest'] = None
    s['armLeaseUntil'] = s['nextArmAfter'] = 0
    for item in s['queue'].values():
        if item['status'] == 'pending':
            item.update(status='excluded', exclusionReason='previous_activation')


def monitoring_requested(s):
    """Account suspension is separate from the user's saved monitoring switch."""
    if isinstance(s.get('monitoringRequested'), bool):
        return s['monitoringRequested']
    if s['enabled']:
        return True
    # Migrate legacy account-change suspensions without undoing a later user stop.
    for entry in reversed(s.get('events', [])):
        if entry.get('type') == 'account_changed':
            return bool(s.get('authorization'))
        if entry.get('type') in {'disabled', 'settings_saved', 'account_rebound'}:
            return False
    return False


def expire(s, now):
    changes = []
    for item in s['queue'].values():
        if item['status'] == 'pending' and now > item['expiresAt']:
            item['status'] = 'expired'
            changes.append({'threadId': item['threadId'], 'status': 'expired'})
            event(s, now, 'expired', threadId=item['threadId'])
    return changes


def observe(s, obs, now, *, capture=True, planned_turn=None):
    if not s['enabled']:
        return {'enabled': False, 'due': [], 'scheduleMode': 'disabled', 'nextWakeAt': None}
    q, threads = validate_observation(obs, s, now)
    q = canonical_quota(s, q)
    if q['accountId'] != s['accountId']:
        if s['settings'].get('followCurrentAccount') is True:
            return {'enabled': s['enabled'], 'due': [], 'scheduleMode': 'event',
                    'nextWakeAt': None, 'reason': 'account_changed'}
        s.setdefault('monitoringRequested', s['enabled'])
        s['enabled'] = False
        event(s, now, 'account_changed')
        return {'enabled': False, 'due': [], 'scheduleMode': 'disabled',
                'nextWakeAt': None, 'reason': 'account_changed'}
    settings = s['settings']
    newer = s.get('lastQuota', {})
    if (newer.get('accountId') == s['accountId']
            and obs['observedAt'] < newer.get('observedAt', 0) <= now+5):
        # A monitor probe can finish while native status is still being read.
        # Never rewind the quota clock or replace a newer block with stale credit.
        if not newer.get('allowed') or newer.get('reset') != q['reset'] or (
                newer.get('remaining', 0) < settings['threshold'] <= q['remaining']):
            return {'enabled': True, 'due': [], 'scheduleMode': 'event',
                    'nextWakeAt': None, 'reason': 'quota_changed_during_check'}
    else:
        s['lastQuota'] = {**q, 'observedAt': obs['observedAt']}
    changes = expire(s, now)
    if capture and q['remaining'] < settings['threshold'] and now < q['reset']:
        for t in threads.values():
            if not eligible(s, t) or t.get('status') != 'active':
                continue
            started = t.get('turnStartedAt')
            if (t.get('purpose') != 'task' or not isinstance(t.get('turnId'), str) or not t['turnId']
                    or isinstance(started, bool) or not isinstance(started, (int, float))
                    or not 0 < started <= now+5):
                continue
            if t.get('assessment') in {'completed', 'user_paused', 'awaiting_input'}:
                continue
            captured_at = t.get('activityObservedAt', now)
            if (isinstance(captured_at, bool) or not isinstance(captured_at, (int, float))
                    or not 0 <= now-captured_at <= 90 or captured_at < started):
                continue
            if any(item.get('threadId') == t['id'] and item.get('turnId') == t['turnId']
                   and item.get('status') in {'sent', 'reserved', 'uncertain'} for item in s['queue'].values()):
                continue
            key = q['key'] + ':' + t['id'] + ':' + t['turnId']
            previous = s['queue'].get(key)
            if (previous and previous.get('status') == 'excluded'
                    and previous.get('exclusionReason') == 'previous_activation'):
                # A fresh active observation after explicit re-enablement is
                # a new capture, not permission to replay the retired entry.
                key += ':activation:' + str(s.get('monitoringStartedAt', now))
            if key not in s['queue']:
                due = q['reset'] + settings['delaySeconds']
                s['queue'][key] = {'threadId': t['id'], 'hostId': 'local',
                    'title': t.get('title', t['id']), 'windowKey': q['key'],
                    'captureAccountId': s['accountId'],
                    'resetAt': q['reset'], 'dueAt': due, 'capturedAt': captured_at,
                    'expiresAt': due + settings['expiryHours']*3600,
                    'status': 'pending', 'capturePolicy': 2, 'captureSource': 'observed_running',
                    'turnId': t['turnId'], 'turnStartedAt': started}
                changes.append({'threadId': t['id'], 'status': 'captured'})
    due = []
    for key, item in s['queue'].items():
        if item['status'] != 'pending':
            continue
        item['dueAt'] = recovery_schedule.due_at(s, item)
        if item.get('capturePolicy') != 2 or not item.get('turnId'):
            item.update(status='excluded', exclusionReason='unbound_legacy_candidate')
            changes.append({'threadId': item['threadId'], 'status': 'excluded'})
            continue
        t = threads.get(item['threadId'])
        # The native lookup can be older than a new hook captured while it
        # was in flight. Only the turn in that lookup's plan may be retired.
        if t and planned_turn is not None and item['turnId'] != planned_turn:
            continue
        if item['threadId'] in s['excluded']:
            item['status'] = 'excluded'
        elif t:
            assessment = t.get('assessment', 'unknown')
            if t.get('turnId') and t['turnId'] != item['turnId']:
                item.update(status='excluded', exclusionReason='superseded_turn')
                changes.append({'threadId': item['threadId'], 'status': 'excluded'})
                continue
            if assessment in {'completed', 'user_paused', 'awaiting_input'}:
                item['status'] = assessment
                changes.append({'threadId': item['threadId'], 'status': assessment})
            elif t.get('archived') is True or t.get('isSubagent') is True:
                item.update(status='excluded', exclusionReason='unsupported_native_target')
                changes.append({'threadId': item['threadId'], 'status': 'excluded'})
            elif (eligible(s, t) and t.get('status') == 'active' and q['allowed']
                  and t.get('activityObservedAt', now) >= item['dueAt']
                  and not t.get('stopping')
                  and now >= item['dueAt'] and (q['reset'] > item['resetAt']+60
                      or recovery_schedule.switched_account(s, item))):
                # It is already working after recovery. Retire this old window
                # rather than re-arming a model check on each subsequent tool.
                item.update(status='excluded', exclusionReason='already_running_after_recovery')
                changes.append({'threadId': item['threadId'], 'status': 'excluded'})
            elif (eligible(s, t) and t.get('status') in {'idle', 'notLoaded', 'systemError'}
                  and assessment == 'quota_interrupted' and t.get('purpose') == 'task'
                  and t.get('turnId') == item['turnId'] and t.get('turnStatus') == 'failed'
                  and t.get('stopReason') == 'quota_exhausted'
                  and isinstance(t.get('turnCompletedAt'), (int, float))
                  and item['capturedAt']-5 <= t['turnCompletedAt'] <= min(now+5, item['resetAt']+120)
                  and isinstance(t.get('evidence'), str) and t['evidence'].strip()
                  and now >= item['dueAt'] and (q['reset'] > item['resetAt'] + 60
                      or recovery_schedule.switched_account(s, item))
                  and q['allowed'] and (q['remaining'] >= settings['threshold']
                      or recovery_schedule.switched_account(s, item))):
                due.append({'key': key, **item, 'message': settings['message']})
    pending = [i for i in s['queue'].values() if i['status'] == 'pending']
    actionable = recovery_schedule.pending(s, now)
    future = [i['dueAt'] for i in actionable if i['dueAt'] > now]
    if future:
        mode, wake = 'reset', min(future)
    elif actionable and not q['allowed'] and q['blockingReset'] > now:
        mode, wake = 'reset', q['blockingReset'] + settings['delaySeconds']
    else:
        # No model-powered polling. Further activity will trigger local checks.
        mode, wake = 'event', None
    return {'enabled': True, 'quota': q, 'due': due, 'changes': changes,
            'scheduleMode': mode, 'nextWakeAt': wake,
            'pendingCount': len(pending)}


def reserve(s, obs, thread, window, now, *, planned_turn=None, planned_key=None):
    result = observe(s, obs, now, capture=False, planned_turn=planned_turn)
    match = next((i for i in result['due'] if i['threadId'] == thread and i['windowKey'] == window
                  and (planned_key is None or i['key'] == planned_key)), None)
    if match is None:
        return {'accepted': False, **({'reason': result['reason']} if result.get('reason') else {})}
    item = s['queue'][match['key']]
    # Duplicate captures and account migrations share one send authority per
    # exact work turn, even when their window keys differ.
    if any(other is not item and other.get('threadId') == thread
           and other.get('turnId') == item.get('turnId')
           and other.get('status') in {'sent', 'reserved', 'uncertain'}
           for other in s['queue'].values()):
        item.update(status='excluded', exclusionReason='duplicate_turn_delivery')
        return {'accepted': False}
    if item.get('recoveryHold'):
        return {'accepted': False}
    token = uuid.uuid4().hex
    item.update(status='reserved', token=token, reservedAt=now, reservedMessage=s['settings']['message'])
    return {'accepted': True, 'token': token, 'threadId': thread, 'hostId': 'local', 'message': item['reservedMessage']}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--state', type=Path)
    p.add_argument('--now', type=float, help='Test clock only')
    subs = p.add_subparsers(dest='command', required=True)
    init = subs.add_parser('init')
    init.add_argument('--account', required=True)
    init.add_argument('--controller', required=True)
    init.add_argument('--authorized', action='store_true')
    init.add_argument('--preserve-enabled-state', action='store_true', help='Edit settings without activating a disabled monitor')
    init.add_argument('--limit-id', default='codex')
    init.add_argument('--threshold', type=float)
    init.add_argument('--delay-seconds', type=int)
    init.add_argument('--check-seconds', type=int)
    init.add_argument('--expiry-hours', type=int)
    init.add_argument('--message-file', type=Path)
    subs.add_parser('status')
    subs.add_parser('recovery-status')
    subs.add_parser('arm-plan')
    subs.add_parser('paths')
    subs.add_parser('disable')
    observe_p = subs.add_parser('observe')
    observe_p.add_argument('--input', type=Path, required=True)
    reserve_p = subs.add_parser('reserve')
    reserve_p.add_argument('--thread', required=True)
    reserve_p.add_argument('--window', required=True)
    reserve_p.add_argument('--input', type=Path, required=True)
    commit = subs.add_parser('commit')
    commit.add_argument('--token', required=True)
    commit.add_argument('--outcome', choices=['sent', 'uncertain'], required=True)
    automation = subs.add_parser('set-automation')
    automation.add_argument('--id', required=True)
    automation.add_argument('--due-at', type=float, required=True)
    missing = subs.add_parser('forget-missing-automation')
    missing.add_argument('--id', required=True)
    missing.add_argument('--confirmed-missing', action='store_true')
    exclude = subs.add_parser('exclude')
    exclude.add_argument('--thread', required=True)
    args = p.parse_args()
    path = args.state or data_dir() / 'state.json'
    path = path.resolve()
    now = args.now if args.now is not None else time.time()
    number(now, 'now', 1)
    if args.command == 'paths':
        print(json.dumps({'state': str(path), 'script': str(Path(__file__).resolve())}))
        return
    with locked(path):
        if args.command == 'init':
            if not args.authorized or not args.account.strip() or not args.controller.strip():
                raise ValueError('Explicit enable authorization and identities required')
            if path.exists():
                s = load(path)
                if s['accountId'] != args.account or s['controllerId'] != args.controller:
                    raise ValueError('State belongs to another account/controller; stop its monitor and explicitly migrate state first')
                previous_enabled = s['enabled']
            else:
                previous_enabled = False
                s = {'version': VERSION, 'accountId': args.account,
                    'controllerId': args.controller, 'queue': {}, 'excluded': [],
                    'events': [], 'runtime': {}, 'settings': {}, 'automationId': None}
            cfg = s['settings']
            pref_path = path.with_name('preferences.json')
            if not path.exists() and pref_path.exists():
                saved = read_json(pref_path)
                if not isinstance(saved, dict):
                    raise ValueError('Invalid saved preferences')
                cfg.update({k: v for k, v in saved.items() if k in {
                    'threshold', 'delaySeconds', 'checkSeconds', 'expiryHours', 'message', 'limitId', 'followCurrentAccount'}})
            defaults = {'threshold': 10, 'delaySeconds': 120, 'checkSeconds': 60,
                        'expiryHours': 72, 'message': DEFAULT_MESSAGE, 'limitId': args.limit_id,
                        'followCurrentAccount': True}
            for key, value in defaults.items():
                cfg.setdefault(key, value)
            for arg, key, lo, hi in [
                ('threshold', 'threshold', 0.01, 99),
                ('delay_seconds', 'delaySeconds', 60, 3600),
                ('check_seconds', 'checkSeconds', 30, 3600),
                ('expiry_hours', 'expiryHours', 1, 720)]:
                value = getattr(args, arg)
                if value is not None:
                    cfg[key] = number(value, arg, lo, hi)
            if args.message_file:
                with args.message_file.open(encoding='utf-8-sig', newline='') as stream:
                    msg = stream.read()
                if not msg.strip() or len(msg) > 12000:
                    raise ValueError('Continuation text must contain 1 to 12000 characters')
                cfg['message'] = msg
            for key, lo, hi in [('threshold', 0.01, 99), ('delaySeconds', 60, 3600),
                                ('checkSeconds', 30, 3600), ('expiryHours', 1, 720)]:
                number(cfg[key], key, lo, hi)
            if not isinstance(cfg['message'], str) or not cfg['message'].strip() or len(cfg['message']) > 12000:
                raise ValueError('Invalid continuation message')
            if args.delay_seconds is not None or args.expiry_hours is not None:
                for item in s['queue'].values():
                    if item['status'] == 'pending':
                        item['dueAt'] = recovery_schedule.due_at(s, item)
                        item['expiresAt'] = item['dueAt'] + cfg['expiryHours'] * 3600
            s['enabled'] = previous_enabled if args.preserve_enabled_state else True
            if s['enabled'] and not previous_enabled:
                start_monitoring(s, now)
            if s['enabled'] and not args.preserve_enabled_state:
                s['monitoringRequested'] = True
                s['authorization'] = {'at': now, 'scope': 'local active root codex chats at threshold',
                                      'messageConfiguredByUser': True}
            event(s, now, 'configured' if args.preserve_enabled_state else 'enabled')
            result = {'enabled': s['enabled'], 'settings': cfg, 'state': str(path)}
        else:
            if not path.exists():
                if args.command in {'status', 'recovery-status'}:
                    print(json.dumps({'enabled': False, 'state': str(path), 'configured': False}))
                    return
                raise ValueError('Plugin has not been enabled')
            s = load(path)
            if args.command == 'status':
                result = s
            elif args.command == 'recovery-status':
                scope = s.get('selection', {'mode': 'automatic', 'threads': {}})
                result = {'enabled': s['enabled'], 'accountId': s['accountId'],
                    'controllerId': s['controllerId'], 'automationId': s.get('automationId'),
                    'settings': {k: s['settings'][k] for k in ('limitId', 'threshold', 'delaySeconds')},
                    'scope': {'mode': scope['mode'], 'threadIds': list(scope['threads']) if scope['mode'] == 'selected' else []},
                    'excluded': s['excluded'],
                    'pending': [{'key': key, **{k: item.get(k) for k in ('threadId', 'hostId', 'turnId',
                        'windowKey', 'capturePolicy', 'capturedAt', 'resetAt', 'expiresAt')},
                        'dueAt': recovery_schedule.due_at(s, item)}
                        for key, item in s['queue'].items() if item.get('status') == 'pending']}
            elif args.command == 'arm-plan':
                result = {'request': recovery_schedule.request(s, path, now)}
            elif args.command == 'disable':
                s['enabled'] = False
                s['monitoringRequested'] = False
                event(s, now, 'disabled')
                result = {'enabled': False, 'automationId': s.get('automationId')}
            elif args.command == 'set-automation':
                if not s['enabled']:
                    raise ValueError('Monitor is disabled')
                number(args.due_at, 'due-at', 1)
                try:
                    timing = recovery_schedule.verify(s, args.id, args.due_at, now)
                except ValueError as error:
                    try:
                        record = recovery_schedule.native_record(args.id)
                    except ValueError:
                        record = None
                    if (record and record['kind'] == 'heartbeat'
                            and record['target_thread_id'] == s['controllerId']):
                        # A confirmed create can have an early native wake.
                        # Keep its identity for correction without claiming a
                        # successfully verified schedule or creating a duplicate.
                        s['automationId'] = args.id
                    s['scheduleError'] = str(error)
                    s['armLeaseUntil'] = 0
                    s['nextArmAfter'] = now+60
                    atomic_write(path, s)
                    raise
                s['automationId'] = args.id
                s['scheduledFor'] = args.due_at
                s['prearmResetAt'] = None
                s['scheduleWakeAt'] = timing['wakeAt']
                s['scheduleVerifiedAt'] = now
                s['scheduleError'] = None
                s['armRequest'] = None
                s['armLeaseUntil'] = 0
                result = {'automationId': args.id, 'scheduledFor': args.due_at, **timing}
            elif args.command == 'forget-missing-automation':
                if not args.confirmed_missing or s.get('automationId') != args.id:
                    raise ValueError('Exact native missing-timer confirmation is required')
                s.setdefault('retiredAutomations', []).append({'id': args.id, 'accountId': s['accountId'],
                    'controllerId': s['controllerId'], 'retiredAt': now, 'reason': 'native_not_found'})
                s.update(automationId=None, scheduledFor=None, scheduleWakeAt=None, armRequest=None,
                    armLeaseUntil=0, nextArmAfter=0, scheduleError=None)
                result = {'forgottenMissingId': args.id, 'pendingCount': len(recovery_schedule.pending(s, now))}
            elif args.command in {'observe', 'reserve'}:
                obs = read_json(args.input)
                result = (reserve(s, obs, args.thread, args.window, now) if args.command == 'reserve'
                          else observe(s, obs, now))
            elif args.command == 'commit':
                item = next((i for i in s['queue'].values() if i.get('token') == args.token), None)
                if not item or item['status'] != 'reserved':
                    raise ValueError('Reservation is unavailable or already committed')
                item['status'] = args.outcome
                item['committedAt'] = now
                event(s, now, args.outcome, threadId=item['threadId'])
                result = {'status': args.outcome, 'threadId': item['threadId']}
            elif args.command == 'exclude':
                if args.thread not in s['excluded']:
                    s['excluded'].append(args.thread)
                for item in s['queue'].values():
                    if item['threadId'] == args.thread and item['status'] == 'pending':
                        item['status'] = 'excluded'
                result = {'excluded': s['excluded']}
        if args.command not in {'status', 'recovery-status', 'arm-plan'}:
            atomic_write(path, s)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, json.JSONDecodeError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(2)
