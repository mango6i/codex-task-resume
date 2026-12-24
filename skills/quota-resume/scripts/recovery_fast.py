"""Deterministic recovery from native status envelopes. No server, UI or model calls."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

import state as core


def unwrap(value):
    if not isinstance(value, dict) or value.get('isError'):
        raise ValueError('Native status unavailable; no send authorized')
    if isinstance(value.get('structuredContent'), dict):
        return value['structuredContent']
    if 'content' in value:
        for item in value['content']:
            if item.get('type') == 'text':
                try:
                    result = json.loads(item['text'])
                    if isinstance(result, dict):
                        return result
                except (ValueError, TypeError):
                    pass
        raise ValueError('Native status did not contain JSON')
    return value


def read_quota():
    """Fresh account quota only; no desktop state, reservation or sending."""
    import hook
    observed_at = time.time()
    usage = hook.read_usage()
    return {'usage': usage, 'observedAt': observed_at}


def quota_failure(error):
    """Match native account limit errors without treating disk or API errors as account limits."""
    if not isinstance(error, dict):
        return False
    if error.get('codexErrorInfo') is not None:
        return error['codexErrorInfo'] == 'usageLimitExceeded'
    message = error.get('message')
    if not isinstance(message, str):
        return False
    return bool(re.search(
        r"\b(?:hit|reached|exceeded) your (?:codex )?usage limit\b|"
        r"\bworkspace is out of credits\b|"
        r"^(?:(?:codex |chatgpt |account )?(?:usage limit)|(?:codex|chatgpt|account) quota) (?:reached|exhausted|exceeded)\b|"
        r"^quota (?:reached|exhausted|exceeded)[.!]?$|"
        r"(?:您|你)?已达到(?:使用|用量|额度)上限|"
        r"(?:^|Codex|ChatGPT|账号|账户|套餐|五小时|本周|剩余|您的|你的)(?:额度|用量)(?:已)?(?:耗尽|用尽|达到上限)",
        message.strip(), re.IGNORECASE))


def capture_id(s, key, item):
    # The same work turn can be captured again after reactivation or migration.
    identity = [s['controllerId'], s['accountId'], key, item.get('capturedAt')]
    return hashlib.sha256(json.dumps(identity).encode('utf-8')).hexdigest()


def matches_plan(s, key, item, payload):
    return (item.get('status') == 'pending' and item.get('capturePolicy') == 2
            and ('timerId' not in payload or payload['timerId'] == s.get('automationId'))
            and item.get('threadId') == payload['threadId']
            and item.get('windowKey') == payload['windowKey'] and item.get('turnId')
            and ('turnId' not in payload or item['turnId'] == payload['turnId'])
            and ('captureId' not in payload or capture_id(s, key, item) == payload['captureId']))


def native_observation(s, payload, now):
    """Only saved targets and native state/error flags; never inspect conversation text."""
    usage = unwrap(payload['usage'])
    raw = unwrap(payload['snapshot'])
    tid = payload['threadId']
    if not any(matches_plan(s, key, item, payload) and not item.get('recoveryHold')
               for key, item in s['queue'].items()):
        return None
    matches = [p for p in raw.get('polls', []) if p.get('thread', {}).get('id') == tid]
    if len(matches) != 1 or any(e.get('threadId') in (None, tid) for e in raw.get('errors') or []):
        raise ValueError('Exact recorded native target unavailable')
    poll = matches[0]
    thread, turn = poll['thread'], poll.get('latestTurn') or {}
    if (thread.get('hostId') != 'local' or not turn.get('id')
            or thread.get('kind', 'codex') != 'codex' or thread.get('parentThreadId')
            or thread.get('attachedThreadParentId') or thread.get('ephemeral')):
        raise ValueError('Local native identity unavailable')
    status = thread.get('status') or {}
    assessment, reason = 'unknown', None
    if status.get('type') == 'paused' or turn.get('status') in {'interrupted', 'cancelled'}:
        assessment = 'user_paused'
    elif turn.get('status') == 'completed' or poll.get('assistantPhase') == 'final_answer':
        assessment = 'completed'
    elif status.get('activeFlags'):
        assessment = 'awaiting_input'
    elif turn.get('status') == 'failed' and quota_failure(turn.get('error')):
        assessment, reason = 'quota_interrupted', 'quota_exhausted'
    # Root/source binding was verified when this specific local turn was captured.
    # A native inaccessible/archived target or changed turn never gets resumed.
    normalized = {'id': tid, 'hostId': 'local', 'kind': 'codex',
        'archived': bool(thread.get('archived', False)), 'isSubagent': bool(thread.get('isSubagent', False)),
        'status': status.get('type', 'unknown'), 'turnId': turn['id'],
        'turnStartedAt': turn.get('startedAt'), 'turnCompletedAt': turn.get('completedAt'),
        'turnStatus': turn.get('status'), 'purpose': 'task', 'assessment': assessment,
        'stopReason': reason, 'evidence': 'The exact recorded native turn failed with an explicit usage-limit error.'}
    return {'observedAt': payload['observedAt'], 'usage': usage, 'threads': [normalized]}


def plan(s, now):
    if not s['enabled']:
        return []
    selected = s.get('selection', {}).get('threads', {})
    keys = {id(item): key for key, item in s['queue'].items()}
    targets = []
    # An old missed check can leave several days of work. Check the latest
    # eligible window first, keeping the original order within each window.
    pending = core.recovery_schedule.pending(s, now)
    for item in sorted(pending, key=lambda i: core.recovery_schedule.due_at(s, i), reverse=True):
        tid = item['threadId']
        label = selected.get(tid, {}).get('title') or item.get('title')
        targets.append({'threadId': tid, 'windowKey': item['windowKey'], 'turnId': item['turnId'],
                        'captureId': capture_id(s, keys[id(item)], item),
                        'title': label[:80] if isinstance(label, str) and label != tid else None,
                        'dueAt': core.recovery_schedule.due_at(s, item)})
    return targets


def dispatch_plan(s, now):
    result = {'targets': plan(s, now), 'limitId': s['settings']['limitId'],
              'automationId': s.get('automationId'), 'plannedAt': now}
    if result['targets'] and result['automationId']:
        try:
            record = core.recovery_schedule.native_record(result['automationId'])
            if (record and record['kind'] == 'heartbeat' and record['target_thread_id'] == s['controllerId']
                    and isinstance(record.get('last_run_at'), (int, float))):
                wake = record['last_run_at']/1000
                if 0 <= now-wake <= 3600:
                    result['wokeAt'] = wake
        except (OSError, ValueError):
            # Timing metadata is diagnostic only. It cannot authorize a send.
            pass
    return result


def reserve_target(s, payload, now):
    obs = native_observation(s, payload, now)
    if obs is None:
        return {'accepted': False}
    # A large prompt may exceed the host's command-output limit. Transfer it
    # before writing a reservation, then confirm its digest under the same lock.
    message = s['settings']['message']
    long_message = len(json.dumps(message, ensure_ascii=False).encode('utf-8')) > 4096
    if long_message:
        digest = hashlib.sha256(message.encode('utf-8')).hexdigest()
        if payload.get('messageDigest') != digest:
            return {'accepted': False, 'prepareMessage': message, 'messageDigest': digest}
    key = next(k for k, item in s['queue'].items()
               if matches_plan(s, k, item, payload) and not item.get('recoveryHold'))
    result = core.reserve(s, obs, payload['threadId'], payload['windowKey'], now,
                          planned_turn=payload.get('turnId'), planned_key=key)
    if result['accepted']:
        item = s['queue'][key]
        started = payload.get('plannedAt')
        wake = payload.get('wokeAt')
        if isinstance(started, (int, float)) and item['dueAt']-5 <= started <= now:
            item['recoveryStartedAt'] = started
            if isinstance(wake, (int, float)) and item['dueAt'] <= wake <= started:
                item['recoveryWakeAt'] = wake
    if result['accepted'] and long_message:
        result.pop('message')
        result['messageDigest'] = digest
    return result


def defer(s, payload, now):
    """Keep unreadable candidates, but stop automatically re-arming them."""
    reason = str(payload.get('reason', 'Native target unavailable'))[:600]
    changed = 0
    for key, item in s['queue'].items():
        if (payload.get('turnId') and matches_plan(s, key, item, payload)
                and not item.get('recoveryHold')):
            code = core.recovery_schedule.hold_reason({'reason': reason})
            item['recoveryHold'] = {'at': now, 'reason': reason, 'code': code}
            changed += 1
    if changed:
        core.event(s, now, 'recovery_deferred', threadId=payload['threadId'], reason=reason)
    return {'held': changed}


def finish(s, path, now, *, skipped_early=()):
    request = core.recovery_schedule.request(s, path, now, after_pass=True, skipped_early=skipped_early)
    if request:
        return {'action': 'rearm', 'request': request}
    identifier = s.get('automationId')
    record = core.recovery_schedule.native_record(identifier) if identifier else None
    if not record:
        return {'action': 'none'}
    if record['kind'] != 'heartbeat' or record['target_thread_id'] != s['controllerId']:
        raise ValueError('Saved timer ownership mismatch')
    if record['status'] == 'PAUSED' and record['next_run_at'] is None:
        return {'action': 'none'}
    if s['enabled'] and s.get('scheduledFor') and s['scheduledFor'] > now:
        try:
            core.recovery_schedule.verify(s, identifier, s['scheduledFor'], now)
            return {'action': 'none', 'newerCheckPreserved': True}
        except ValueError:
            pass
    if not re.fullmatch(r'[A-Za-z0-9_-]+', identifier):
        raise ValueError('Invalid native timer identity')
    root = Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    native_file = root/'automations'/identifier/'automation.toml'
    match = re.search(r'^rrule\s*=\s*("[^\r\n]*")\s*$', native_file.read_text(encoding='utf-8'), re.M)
    if not match:
        raise ValueError('Saved native timing unavailable')
    return {'action': 'pause', 'arguments': {'mode': 'update', 'id': identifier, 'kind': 'heartbeat',
        'name': record['name'], 'prompt': record['prompt'], 'status': 'PAUSED',
        'targetThreadId': s['controllerId'], 'notificationPolicy': record['notification_policy'],
        'rrule': json.loads(match[1])}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path)
    parser.add_argument('action', choices=['bootstrap', 'read-quota', 'plan', 'reserve', 'defer', 'finish', 'ack-pause', 'commit', 'ack-arm'])
    data = parser.add_mutually_exclusive_group()
    data.add_argument('--json', default=None, help='Legacy/manual JSON input')
    data.add_argument('--payload-base64', help='ASCII transport for UTF-8 JSON; never shell-interpreted')
    args = parser.parse_args()
    path = (args.state or core.data_dir()/'state.json').resolve()
    raw = (base64.b64decode(args.payload_base64, validate=True).decode('utf-8')
           if args.payload_base64 is not None else args.json or '{}')
    payload = json.loads(raw)
    if args.action == 'bootstrap':
        config = {'python': sys.executable, 'script': str(Path(__file__).resolve()), 'state': str(path)}
        with core.locked(path):
            prepared = dispatch_plan(core.load(path), time.time())
        # Cover the common case with a single helper startup. Keep the separate
        # large-output channel for unusually long target lists.
        if len(json.dumps(prepared)) <= 8192:
            config['plan'] = prepared
        print(json.dumps({'code': Path(__file__).with_name('native_dispatch.js').read_text(encoding='utf-8'),
            'config': config}))
        return
    if args.action == 'read-quota':
        # The existing read-only account endpoint is a quota fallback only.
        # It cannot read desktop task state or send, and does not open state.json.
        print(json.dumps(read_quota(), ensure_ascii=False))
        return
    with core.locked(path):
        now = time.time()
        s = core.load(path)
        result = {}
        if args.action == 'plan':
            result = dispatch_plan(s, now)
        elif args.action == 'reserve':
            result = reserve_target(s, payload, now)
        elif args.action == 'defer':
            result = defer(s, payload, now)
        elif args.action == 'commit':
            item = next((i for i in s['queue'].values() if i.get('token') == payload['token']), None)
            if not item or item.get('status') != 'reserved' or payload['outcome'] not in {'sent', 'uncertain'}:
                raise ValueError('Reservation unavailable or already committed')
            item.update(status=payload['outcome'], committedAt=now)
            core.event(s, now, payload['outcome'], threadId=item['threadId'])
            result = {'status': payload['outcome']}
        elif args.action == 'finish':
            result = finish(s, path, now, skipped_early=payload.get('skippedEarly', []))
        elif args.action == 'ack-pause':
            if not payload.get('id') or s.get('automationId') != payload['id']:
                raise ValueError('Native timer changed during pause')
            record = core.recovery_schedule.native_record(s['automationId'])
            if (not record or record['kind'] != 'heartbeat' or record['target_thread_id'] != s['controllerId']
                    or record['status'] != 'PAUSED' or record['next_run_at'] is not None):
                raise ValueError('Native pause not verified')
            if not s.get('armRequest') and not (s.get('scheduledFor') and s['scheduledFor'] > now):
                s.update(scheduledFor=None, scheduleWakeAt=None, prearmResetAt=None, armLeaseUntil=0)
            result = {'paused': True}
        elif args.action == 'ack-arm':
            if not payload.get('id') or s.get('automationId') != payload['id']:
                raise ValueError('Native timer changed during re-arm')
            timing = core.recovery_schedule.verify(s, payload['id'], payload['dueAt'], now)
            s.update(automationId=payload['id'], scheduledFor=payload['dueAt'], scheduleWakeAt=timing['wakeAt'],
                     scheduleVerifiedAt=now, scheduleError=None, armRequest=None, armLeaseUntil=0)
            result = {'armed': True}
        if args.action not in {'plan', 'finish'} and 'prepareMessage' not in result:
            core.atomic_write(path, s)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(2)
