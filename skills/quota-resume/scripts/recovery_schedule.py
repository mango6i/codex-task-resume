"""Prepare native timer arguments and verify timing. Never mutates the native store."""
from contextlib import closing
import datetime
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys

FAST_MARKER = 'Codex quota recovery fast path v1.'


def switched_account(s, item):
    ready = item.get('accountSwitchReadyAt')
    origin = item.get('captureAccountId')
    return (s['settings'].get('followCurrentAccount') is True
        and item.get('recoveryAccountSwitch') is True
        and item.get('accountId') == s['accountId']
        and isinstance(origin, str) and bool(origin.strip()) and origin != s['accountId']
        and isinstance(item.get('previousAccountId'), str)
        and item['previousAccountId'] != s['accountId']
        and isinstance(ready, (int, float)) and not isinstance(ready, bool)
        and math.isfinite(ready) and ready > 0)


def due_at(s, item):
    return item['accountSwitchReadyAt'] if switched_account(s, item) else item['resetAt']+s['settings']['delaySeconds']


def fast_prompt(state_path):
    """Reviewed local code orchestrates native tools inside the current model tool session."""
    def quote(value):
        encoded = json.dumps(str(value), ensure_ascii=True).replace("'", "''")
        return "(ConvertFrom-Json '"+encoded+"')"
    helper = Path(__file__).with_name('recovery_fast.py').resolve()
    command = '& '+quote(sys.executable)+' -X utf8 '+quote(helper)+' --state '+quote(state_path)+' bootstrap'
    wrapper = ('const r=await tools.exec_command({cmd:'+json.dumps(command)+',max_output_tokens:12000});'
               'if(r.exit_code!==0)throw Error(r.output);const b=JSON.parse(r.output);'
               'text(await(new Function("tools","config","return (async()=>{"+b.code+"})()"))(tools,b.config));')
    return (FAST_MARKER+' Perform ONE user-authorized recovery pass using CURRENT saved settings. '
        'Execute the following JavaScript with functions.exec immediately. It loads this installed plugin\'s '
        'reviewed native-tool runner, not an independent sender. Do not read the skill/reference, chat history, '
        'source code or all-chat inventory before execution. The runner checks ONLY recorded target IDs, '
        'same-turn native quota failure, completed/paused/active/blocked flags, live quota, original reset '
        'plus current delay, and durable reserve/send-once/commit. It preserves the exact saved prompt and '
        'never overrides models or permissions. It pauses this SAME timer after the pass unless an early '
        'wake or exhausted window needs a later verified wake. No additional monitor or model polling.\n'
        +wrapper+'\nStay quiet when unchanged or non-actionable. Notify only confirmed continuation '
        '(distinguish delivery from a new running turn), meaningful failure or required user action. '
        'If execution fails, report it once; never substitute history inspection or another dispatch backend.')


def saved_prompt(record, state_path):
    old = (record or {}).get('prompt')
    generated = (FAST_MARKER, 'Use the quota-resume skill at ', 'Use $quota-resume at ',
                 'Use the installed $quota-resume skill at ')
    return fast_prompt(state_path) if not old or old.startswith(generated) else old


def native_record(identifier, database=None):
    if database is None:
        home = Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')
        candidates = [home/'sqlite'/name for name in ('codex-dev.db', 'codex.db') if (home/'sqlite'/name).is_file()]
        if not candidates:
            raise ValueError('Native schedule store is missing or ambiguous; client compatibility is not verified')
        if len(candidates) == 1:
            return native_record(identifier, candidates[0])
        # A client upgrade can retain both databases. Identical rows are safe
        # to read; divergent rows require the native timer file's exact update
        # revision and ownership fields. Never prefer by filename or mtime.
        try:
            rows = [_native_row(identifier, p, revision=True) for p in candidates]
            if rows[0] == rows[1]:
                return _without_revision(rows[0])
            # Migration may omit old execution history. Paused copies with no
            # wake and otherwise identical metadata have the same effective
            # state; do not use either copy's historical last-run timestamp.
            if all(row and row['status'] == 'PAUSED' and row['next_run_at'] is None
                   and row['next_run_nominal_at'] is None for row in rows):
                policies = [{k: v for k, v in row.items() if k != 'last_run_at'} for row in rows]
                if policies[0] == policies[1]:
                    return {**_without_revision(rows[0]), 'last_run_at': None}
            if not re.fullmatch(r'[A-Za-z0-9_-]+', identifier):
                raise ValueError('Invalid native timer identity')
            saved = (home/'automations'/identifier/'automation.toml').read_text(encoding='utf-8')
            revision = re.search(r'^updated_at\s*=\s*(\d+)\s*$', saved, re.M)
            metadata = {}
            for key in ('id', 'kind', 'status', 'target_thread_id', 'name', 'prompt'):
                match = re.search(r'^'+key+r'\s*=\s*("[^\r\n]*")\s*$', saved, re.M)
                if not match:
                    raise ValueError('Native timer metadata unavailable')
                metadata[key] = json.loads(match[1])
            matches = [row for row in rows if row and revision
                       and row.get('_revision') == int(revision[1])
                       and all(row.get(key) == value for key, value in metadata.items())]
            if len(matches) == 1:
                return _without_revision(matches[0])
        except (ValueError, OSError):
            pass
        raise ValueError('Native schedule store is ambiguous; client compatibility is not verified')
    return _native_row(identifier, database)


def _without_revision(row):
    return {k: v for k, v in row.items() if k != '_revision'} if row else None


def _native_row(identifier, database, revision=False):
    database = Path(database)
    if not database.is_file():
        raise ValueError('Native schedule metadata unavailable; recovery timing is not verified')
    try:
        with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro', uri=True, timeout=.5)) as conn:
            conn.row_factory = sqlite3.Row
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(automations)')}
            extra = ',updated_at AS _revision' if revision and 'updated_at' in columns else ''
            row = conn.execute('SELECT id,name,prompt,kind,status,target_thread_id,notification_policy,'
                               'next_run_at,next_run_nominal_at,last_run_at'+extra+' FROM automations WHERE id=?', (identifier,)).fetchone()
            return dict(row) if row else None
    except sqlite3.Error:
        raise ValueError('Native schedule metadata unavailable; recovery timing is not verified') from None


def hold_reason(hold):
    """Expose a stable category only. Older queues contain just a diagnostic string."""
    if not hold:
        return None
    if not isinstance(hold, dict):
        return 'check_failed'
    code = hold.get('code')
    if code in ('target_unavailable', 'quota_unavailable', 'status_unavailable', 'check_failed'):
        return code
    reason = str(hold.get('reason', '')).lower()
    if 'no codex thread found' in reason:
        return 'target_unavailable'
    if 'live quota' in reason or 'read-only quota' in reason:
        return 'quota_unavailable'
    if 'recorded task status' in reason or 'native target unavailable' in reason:
        return 'status_unavailable'
    return 'check_failed'


def pending(s, now, *, include_held=False):
    scope = s.get('selection', {})
    return [i for i in s.get('queue', {}).values() if i.get('status') == 'pending'
            and (include_held or not i.get('recoveryHold'))
            and i.get('capturePolicy') == 2 and i.get('turnId') and i.get('expiresAt', 0) >= now
            and i.get('hostId') == 'local' and i['threadId'] != s.get('controllerId')
            and i['threadId'] not in s.get('excluded', [])
            and (scope.get('mode') != 'selected' or i['threadId'] in scope.get('threads', {}))]


def wake_candidates(s, items, now):
    """Choose a timer without changing individual reset times or dropping late work."""
    q = s.get('lastQuota', {})
    fresh = q.get('accountId') == s['accountId'] and 0 <= now-q.get('observedAt', 0) <= 90
    if fresh and q.get('remaining', 100) < s['settings']['threshold'] and q.get('reset', 0) > now:
        # A missed earlier check must not pull a newly captured window forward
        # while the old turn cannot pass the same-account reservation gate.
        # A confirmed account switch with usable credit remains actionable.
        current = [item for item in items if abs(item['resetAt']-q['reset']) <= 60
                   and now < due_at(s, item) <= item['expiresAt']]
        if current:
            return [item for item in items if due_at(s, item) > now
                    or (switched_account(s, item) and q.get('allowed') is True)]
    return items


def verify(s, identifier, due, now, database=None):
    if not s.get('enabled'):
        raise ValueError('Monitor is disabled')
    items = pending(s, now)
    if not items:
        raise ValueError('No recorded low-quota work; no recovery timer authorized')
    if due < min(due_at(s, i) for i in wake_candidates(s, items, now)):
        raise ValueError('Saved delay changed; recalculate the original recovery time')
    record = native_record(identifier, database)
    if (not record or record['kind'] != 'heartbeat' or record['status'] != 'ACTIVE'
            or record['target_thread_id'] != s['controllerId']):
        raise ValueError('Native recovery timer is missing, paused, or targets another conversation')
    values = [record['next_run_at'], record['next_run_nominal_at']]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
        raise ValueError('Native next wake is unavailable')
    actual, nominal = (v/1000 for v in values)
    if actual < due or actual <= now:
        raise ValueError('Native wake is too early; move the SAME timer later and verify again')
    if max(actual, nominal) > max(due, now)+1800:
        raise ValueError('Native wake is on another cycle; correct the SAME timer')
    return {'wakeAt': actual, 'nominalAt': nominal, 'verifiedAt': now}


def request(s, state_path, now, database=None, *, after_pass=False, skipped_early=()):
    items = pending(s, now)
    if not s.get('enabled') or not items:
        return None
    q = s.get('lastQuota', {})
    # Recorded work below the threshold is the only scheduling authority.
    # Healthy work must never create empty model-powered recovery checks.
    block_until = 0
    reason = 'captured_work'
    if (q.get('accountId') == s['accountId'] and 0 <= now-q.get('observedAt', 0) <= 90
            and q.get('allowed') is False and q.get('blockingReset', 0) > now):
        block_until = q['blockingReset']+s['settings']['delaySeconds']
    # A different pending turn cannot justify a wake for an expired candidate.
    # After this pass, ambiguous overdue records must not cause a minute loop.
    times = []
    for item in wake_candidates(s, items, now):
        wake = max(due_at(s, item), block_until)
        if wake <= item['expiresAt'] and (not after_pass or wake > now or wake in skipped_early):
            times.append(wake)
    if not times:
        return None
    due = min(times)
    identifier = s.get('automationId')
    record = native_record(identifier, database) if identifier else None
    if record and (record['kind'] != 'heartbeat' or record['target_thread_id'] != s['controllerId']):
        raise ValueError('Saved timer belongs to another workflow; no update authorized')
    last_run = (record or {}).get('last_run_at')
    saved_due = s.get('scheduledFor')
    # Do not silently add five minutes to the user's reset delay. Compensate
    # only for an observed early native offset, then verify the actual wake.
    early_offset = 0
    if record:
        actual, native_nominal = record.get('next_run_at'), record.get('next_run_nominal_at')
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
               for v in (actual, native_nominal)):
            offset = (native_nominal-actual)/1000
            if 0 < offset <= 600:
                early_offset = offset+1
    # The configured delay is already in due. A late arm inside that delay
    # must not add a second full minute to a still-future deadline.
    nominal = math.ceil((max(due, now+5) if due > now else now+60)+early_offset)
    local = datetime.datetime.fromtimestamp(nominal, datetime.timezone.utc).astimezone()
    prompt = saved_prompt(record, state_path)
    args = {'mode': 'update' if record else 'create', 'kind': 'heartbeat',
            'name': (record or {}).get('name') or 'Codex 任务续接 · 额度恢复检查',
            'prompt': prompt, 'status': 'ACTIVE', 'targetThreadId': s['controllerId'],
            'rrule': f'FREQ=DAILY;BYHOUR={local.hour};BYMINUTE={local.minute};BYSECOND={local.second}'}
    if record:
        args['id'] = identifier
        args['notificationPolicy'] = record.get('notification_policy')
    cycle_due = min(due, saved_due) if due <= now and isinstance(saved_due, (int, float)) else due
    recent_wake = (bool(record) and record['status'] == 'ACTIVE'
                   and isinstance(last_run, (int, float)) and not isinstance(last_run, bool)
                   and cycle_due <= last_run/1000 <= now and now-last_run/1000 < 600)
    return {'dueAt': due, 'reason': reason, 'resetAt': due-s['settings']['delaySeconds'],
            'nominalAt': nominal, 'nominalLocal': local.isoformat(),
            'recentRecoveryWake': recent_wake, 'arguments': args}
