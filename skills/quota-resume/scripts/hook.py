"""Read-only event detector. No inference, thread mutation, or message sending."""
import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import uuid
import urllib.request
from queue import Empty
from runtime_paths import find_codex

# Load the sibling state helper without modifying global import paths.
import importlib.util
spec = importlib.util.spec_from_file_location('skillhub_state', Path(__file__).with_name('state.py'))
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)


def quota_environment():
    """Give the read-only child the configured Windows proxy, without global changes."""
    env = os.environ.copy()
    if os.name == 'nt':
        # urllib also reads Windows Internet Settings when no proxy env is set.
        # Preserve explicit upper/lower-case env overrides, including empty ones.
        for scheme, value in urllib.request.getproxies().items():
            key = scheme.lower()+'_proxy'
            if scheme.lower() in {'http', 'https', 'no'} and not any(k.lower() == key for k in env):
                env[key.upper()] = value
    return env


def read_usage(codex=None):
    executable = codex or find_codex()
    # Independent read-only server: never use its thread status for desktop state.
    proc = subprocess.Popen([executable, 'app-server', '--stdio'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding='utf-8', env=quota_environment(),
        creationflags=(subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0))
    replies = queue.Queue()
    def reader():
        try:
            for line in proc.stdout:
                try:
                    replies.put(json.loads(line))
                except json.JSONDecodeError:
                    pass
        finally:
            replies.put({'error': {'message': 'Read-only server closed'}})
    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    def send(obj):
        proc.stdin.write(json.dumps(obj) + '\n')
        proc.stdin.flush()
    def call(identifier, method, params):
        send({'id': identifier, 'method': method, 'params': params})
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('Read-only quota query timed out')
            try:
                msg = replies.get(timeout=remaining)
            except Empty:
                raise ValueError('Read-only quota query timed out') from None
            if msg.get('id') == identifier or ('error' in msg and 'id' not in msg):
                if 'error' in msg:
                    raise ValueError('Read-only quota query failed')
                return msg['result']
    try:
        call(1, 'initialize', {'clientInfo': {'name': 'skillhub_quota_reader',
             'title': 'Task Resume read-only quota detector', 'version': '1.0.0'}})
        send({'method': 'initialized', 'params': {}})
        return call(2, 'account/rateLimits/read', {})
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        for stream in [proc.stdin, proc.stdout]:
            stream.close()
        thread.join(timeout=1)


def observed_threads(s, now, sid, stopped):
    threads = core.runtime_threads(s, now)
    current = s['runtime'].get(sid, {})
    if (stopped and current.get('turnId') == stopped['turnId']
            and not current.get('active') and current.get('seenAt') == stopped['seenAt']):
        # Stop proves preceding work, never that the turn is still running.
        for thread in core.runtime_threads({**s, 'runtime': {sid: stopped}}, now):
            threads.append({**thread, 'stopping': True})
    return threads


def handle(path, payload, usage_provider=read_usage, now=None):
    import account_follow
    fixed_now = now
    now = time.time() if now is None else now
    event_at = now
    if not path.exists():
        return None
    event_name = payload.get('hook_event_name')
    sid = payload.get('session_id')
    source = payload.get('source')
    if (not isinstance(sid, str) or not sid or isinstance(source, dict)
            or source in ('fork', 'subagent')
            or payload.get('parent_thread_id') or payload.get('is_subagent') is True):
        return None
    probe_token = None
    stopping_activity = None
    with core.locked(path):
        s = core.load(path)
        if sid == s['controllerId']:
            # The controller is already performing recovery. Its own prompt,
            # tools and Stop must never redirect it into another arm step.
            return None
        turn_id = payload.get('turn_id')
        previous = s['runtime'].get(sid, {})
        if event_name == 'UserPromptSubmit':
            if not isinstance(turn_id, str) or not turn_id:
                return None
            prompt = payload.get('prompt', '')
            setup = isinstance(prompt, str) and 'quota-resume' in prompt.lower()
            s['runtime'][sid] = {'active': True, 'seenAt': now, 'startedAt': now,
                                 'turnId': turn_id, 'purpose': 'plugin_setup' if setup else 'task'}
            for item in s['queue'].values():
                if item.get('status') == 'pending' and item.get('threadId') == sid and item.get('turnId') != turn_id:
                    item.update(status='excluded', exclusionReason='superseded_turn')
        elif event_name in {'PreToolUse', 'PostToolUse'}:
            # Async callbacks cannot resurrect a stopped or superseded turn.
            if not turn_id or previous.get('turnId') != turn_id or not previous.get('active'):
                return None
            previous['seenAt'] = now
            previous.pop('awaitingAccountActivity', None)
        elif event_name in {'Stop', 'Interrupt', 'SessionEnd'}:
            if event_name != 'SessionEnd' and (not turn_id or previous.get('turnId') != turn_id):
                return None
            if event_name == 'Stop' and previous.get('active'):
                # This event proves the captured turn was working immediately
                # before Stop. It does not prove why it stopped; native recovery
                # must still verify the exact turn's quota failure.
                stopping_activity = {**previous, 'seenAt': now}
            s['runtime'][sid] = {**previous, 'active': False, 'seenAt': now}
            if event_name == 'Interrupt':
                for item in s['queue'].values():
                    if item.get('status') == 'pending' and item.get('threadId') == sid:
                        item['status'] = 'user_paused'
        elif event_name != 'SessionStart':
            return None
        if event_name in {'UserPromptSubmit', 'PreToolUse', 'PostToolUse'}:
            for item in s['queue'].values():
                if (item.get('status') == 'pending' and item.get('threadId') == sid
                        and item.get('turnId') == turn_id and item.pop('recoveryHold', None)):
                    item['recoveryHoldReleasedAt'] = now
                    core.event(s, now, 'recovery_hold_released', threadId=sid)
        if not s['enabled'] and not (s['settings'].get('followCurrentAccount')
                and core.monitoring_requested(s) and s.get('authorization')):
            # Keep only local lifecycle bookkeeping while off. No quota query,
            # capture or arm. Stop/Interrupt tombstones prevent a delayed async
            # callback from reviving a task when monitoring is enabled again.
            core.atomic_write(path, s)
            return None
        if event_name in {'Interrupt', 'SessionEnd'}:
            # Interrupt has a short host deadline. Persist the user's stop
            # before returning; never spend that deadline querying the network.
            core.atomic_write(path, s)
            return None
        # Persist activity before an async query; other events keep updating it.
        if (now - s.get('lastProbeAt', 0) >= s['settings']['checkSeconds']
                and now >= s.get('probeLeaseUntil', 0)):
            probe_token = uuid.uuid4().hex
            s.update(probeToken=probe_token, probeLeaseUntil=now+25, lastProbeAt=now)
        core.atomic_write(path, s)
    if probe_token:
        try:
            usage = usage_provider()
            usage = account_follow.reconcile(path, usage, usage_provider, fixed_now, probe_token)
        except Exception:
            with core.locked(path):
                s = core.load(path)
                if s.get('probeToken') == probe_token:
                    s['probeLeaseUntil'] = 0
                    s['lastProbeError'] = 'Read-only quota unavailable; no schedule or send authorized.'
                    core.atomic_write(path, s)
            return None
        with core.locked(path):
            # Keep event_at as the lifecycle identity. A slow live read must
            # assess newer events against its completion time instead.
            now = time.time() if fixed_now is None else fixed_now
            s = core.load(path)
            if not s['enabled'] or s.get('probeToken') != probe_token:
                return None
            s['probeLeaseUntil'] = 0
            try:
                q = core.canonical_quota(s, core.quota(usage, s['settings']['limitId']))
            except ValueError:
                s['lastProbeError'] = 'Quota schema unavailable; fail closed.'
                core.atomic_write(path, s)
                return None
            if q['accountId'] != s['accountId']:
                s.setdefault('monitoringRequested', s['enabled'])
                s['enabled'] = False
                core.event(s, now, 'account_changed')
                core.atomic_write(path, s)
                return {'systemMessage': '任务续接已暂停：登录账号改变，请重新检查配置。'}
            # A twice-confirmed switch can have been detected by this exact
            # event. Other activity from the old login still needs new proof.
            current = s['runtime'].get(sid, {})
            if (event_name in {'UserPromptSubmit', 'PreToolUse', 'PostToolUse'}
                    and current.get('turnId') == turn_id and current.get('seenAt') == event_at):
                current.pop('awaitingAccountActivity', None)
            s['lastProbeError'] = None
            s['lastProbeSuccessAt'] = now
            s['lastProbeSource'] = 'task_event'
            s['lastQuota'] = {**q, 'observedAt': now}
            s['lastLiveUsage'] = usage
            if q['remaining'] < s['settings']['threshold']:
                # Capture event-observed activity, NOT invented cross-process status.
                threads = observed_threads(s, now, sid, stopping_activity)
                core.observe(s, {'observedAt': now, 'usage': usage, 'threads': threads}, now)
            core.atomic_write(path, s)
    with core.locked(path):
        now = time.time() if fixed_now is None else fixed_now
        s = core.load(path)
        if not s['enabled']:
            return None
        core.expire(s, now)
        pending = [i for i in s['queue'].values() if i['status'] == 'pending']
        q = s.get('lastQuota', {})
        # Fresh low-quota cache can capture a task starting within the throttle interval.
        observed_at = q.get('observedAt', 0)
        if (not probe_token and not s.get('lastProbeError')
                and (event_name in {'UserPromptSubmit', 'PreToolUse', 'PostToolUse'} or stopping_activity)
                and s.get('lastProbeSuccessAt', observed_at) == observed_at
                and 0 <= now-observed_at <= min(90, s['settings']['checkSeconds'])
                and q.get('remaining', 100) < s['settings']['threshold']):
            # Reuse the last *live* quota only with the same strict activity gate.
            fresh = s.get('lastLiveUsage')
            if fresh:
                threads = observed_threads(s, now, sid, stopping_activity)
                core.observe(s, {'observedAt': observed_at, 'usage': fresh,
                                 'threads': threads}, now)
                pending = [i for i in s['queue'].values() if i['status'] == 'pending']
        if not pending:
            s['armRequest'] = None
        owns_candidate = any(i['threadId'] == sid and i.get('turnId') == turn_id for i in pending)
        import recovery_schedule
        if (event_name not in {'UserPromptSubmit', 'PreToolUse', 'PostToolUse'} or not owns_candidate
                or now < s.get('armLeaseUntil', 0) or now < s.get('nextArmAfter', 0)):
            core.atomic_write(path, s)
            return None
        try:
            plan = recovery_schedule.request(s, path, now)
        except ValueError as error:
            s['scheduleError'] = str(error)
            core.atomic_write(path, s)
            return None
        if not plan:
            core.atomic_write(path, s)
            return None
        if plan.get('recentRecoveryWake'):
            # Other project events must also leave a just-fired check alone.
            core.atomic_write(path, s)
            return None
        due = plan['dueAt']
        # Successfully scheduled work requires no repeated model instruction.
        if s.get('automationId') and s.get('scheduledFor') == due:
            try:
                recovery_schedule.verify(s, s['automationId'], due, now)
                core.atomic_write(path, s)
                return None
            except ValueError:
                pass
        s['armLeaseUntil'] = now+120
        s['nextArmAfter'] = now+60
        s['armRequest'] = {**plan, 'requestedAt': now, 'status': 'pending'}
        core.atomic_write(path, s)
        context = ('The user enabled quota continuation. This exact work turn was recorded below the saved '
                   'quota threshold and needs a native recovery check. '
                   'Only arm the check now; do not send continuation messages or capture healthy/idle work. '
                   'Call native automation_update ONCE with these exact prepared arguments: '
                   +json.dumps(plan['arguments'], ensure_ascii=False)+'. '
                   'Never use mode=view: displaying a card does not enable a timer. '
                   'Do not add executionEnvironment, destination, model or thinking arguments. '
                   'No further setup, full state dump, skill/reference reload or target inventory is needed '
                   'for this timer-only step; final dispatch will revalidate every target natively. '
                   'After confirmed native update success, run this argv: '
                   +json.dumps(['python', str(Path(__file__).with_name('state.py')), '--state', str(path),
                                'set-automation', '--id', str(plan['arguments'].get('id', '<returned automationId>')),
                                '--due-at', str(due)], ensure_ascii=False)+'. '
                   'Only helper success verifies the actual ACTIVE timer, controller and next wake. '
                   'If timing is early, run arm-plan again for corrected arguments, update the SAME timer '
                   'and re-verify, with at most two corrections; preserve original dueAt. '
                   'On failure retain the queue and report incomplete scheduling once. '
                   'If and only if native automation_update explicitly reports this exact timer ID does not exist, '
                   'run state.py forget-missing-automation --id that-ID --confirmed-missing, then arm-plan '
                   'and create the replacement once. Never do this for a timeout or ambiguous update result. '
                   'On success return immediately to the user task without routine quota commentary. '
                   'The eventual check must pause if no eligible captured quota-interrupted turn remains.')
        return {'hookSpecificOutput': {'hookEventName': event_name, 'additionalContext': context}}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--state', type=Path)
    p.add_argument('--probe', action='store_true', help='Read-only compatibility check; no activation')
    args = p.parse_args()
    if args.probe:
        q = core.quota(read_usage(), 'codex')
        print(json.dumps({'remainingPercent': q['remaining'], 'resetsAt': q['reset'],
                          'readOnly': True, 'inferenceRequested': False}))
        return
    payload = json.load(sys.stdin)
    path = args.state or core.data_dir() / 'state.json'
    result = handle(path, payload)
    # Stop requires JSON on stdout, even if there is nothing to do.
    print(json.dumps(result or {}, ensure_ascii=False))


if __name__ == '__main__':
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    try:
        main()
    except Exception as error:
        if '--probe' in sys.argv:
            print('Read-only compatibility probe failed: '+str(error), file=sys.stderr)
            sys.exit(2)
        # Hooks are advisory. Never break a user's work on detector failure.
        print('{}')
        sys.exit(0)
