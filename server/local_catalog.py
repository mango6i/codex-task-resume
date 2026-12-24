"""Read-only local inventory and explicit target selection. Never starts a turn."""
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

import state as core
import hook_health
from runtime_paths import find_codex
from hook import quota_environment


class Reader:
    # Bound the entire operation, including multi-page/target validation. The
    # UI waits longer than this plus process cleanup, so no save finishes late.
    total_timeout = 20
    def __enter__(self):
        self.deadline = time.monotonic()+getattr(self, 'total_timeout', float('inf'))
        executable = find_codex()
        self.proc = subprocess.Popen([executable, 'app-server', '--stdio'], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding='utf-8',
            env=quota_environment(),
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        self.messages = queue.Queue()
        self.identifier = 0
        def read():
            try:
                for line in self.proc.stdout:
                    try:
                        self.messages.put(json.loads(line))
                    except json.JSONDecodeError:
                        pass
            finally:
                self.messages.put(None)
        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()
        try:
            self.call('initialize', {'clientInfo': {'name': 'task_resume_inventory', 'version': '1.0.0'},
                'capabilities': {'experimentalApi': True}})
            self.proc.stdin.write(json.dumps({'method': 'initialized', 'params': {}})+'\n')
            self.proc.stdin.flush()
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def call(self, method, params):
        if method not in {'initialize', 'account/rateLimits/read', 'thread/list', 'thread/read', 'hooks/list'}:
            raise ValueError('Inventory only allows read-only requests.')
        if time.monotonic() >= self.deadline:
            raise ValueError('本地对话读取超时，请稍后刷新。')
        self.identifier += 1
        identifier = self.identifier
        self.proc.stdin.write(json.dumps({'id': identifier, 'method': method, 'params': params})+'\n')
        self.proc.stdin.flush()
        deadline = min(time.monotonic()+15, self.deadline)
        while True:
            try:
                message = self.messages.get(timeout=max(0.01, deadline-time.monotonic()))
            except queue.Empty:
                raise ValueError('本地对话读取超时，请稍后刷新。') from None
            if message is None:
                raise ValueError('本地只读连接已关闭。')
            if message.get('id') == identifier:
                if 'error' in message:
                    code = message['error'].get('code') if isinstance(message['error'], dict) else None
                    detail = f'（{method}，{code}）' if isinstance(code, int) else f'（{method}）'
                    raise ValueError('本地服务读取失败'+detail+'，未修改已保存内容。')
                return message['result']
            if time.monotonic() >= deadline:
                raise ValueError('本地读取超时。')

    def __exit__(self, *args):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2)
        self.proc.stdin.close()
        self.proc.stdout.close()
        self.reader.join(timeout=1)


def selection(state):
    return state.get('selection', {'mode': 'automatic', 'threads': {}}) if state else {'mode': 'automatic', 'threads': {}}


def selection_revision(scope):
    # Tracking only the saved scope keeps quota and task events from invalidating drafts.
    content = json.dumps([scope['mode'], sorted(scope['threads'])], separators=(',', ':'))
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def activity_status(activity, now):
    age = now-activity.get('seenAt', 0)
    if not activity or not 0 <= age < 86400:
        return 'unverified'
    if not activity.get('active'):
        return 'observed_stopped'
    if activity.get('awaitingAccountActivity'):
        return 'stale_active'
    return 'observed_active' if age <= 90 else 'stale_active'


def normalize(thread, state):
    identifier = thread.get('id')
    source = thread.get('source')
    # Only explicit, recognized local root sources. No summary inference.
    root_source = source in {'cli', 'vscode', 'exec', 'appServer'} if isinstance(source, str) else False
    cwd = thread.get('cwd')
    local_path = isinstance(cwd, str) and Path(cwd).is_absolute() and not cwd.startswith(('\\\\', '//'))
    allowed = bool(isinstance(identifier, str) and root_source and local_path and not thread.get('ephemeral')
                   and not thread.get('archived', False) and not thread.get('parentThreadId')
                   and not thread.get('isSubagent') and not thread.get('attachedThreadParentId')
                   and (not state or identifier != state.get('controllerId'))
                   and (not state or identifier not in state.get('excluded', [])))
    activity = (state or {}).get('runtime', {}).get(identifier, {})
    return {'id': identifier, 'title': thread.get('name') or thread.get('threadName') or '未命名对话',
            'project': cwd or '', 'updatedAt': thread.get('updatedAt'), 'selectable': allowed,
            'activity': activity_status(activity, time.time()),
            'lastEventAt': activity.get('seenAt') if activity else None,
            'reason': '' if allowed else '不支持的来源、非本地任务、控制对话或已排除任务'}


def saved_state(path):
    return core.load(path) if path.exists() else None


def candidate_status(state, item, now):
    identifier = item['threadId']
    activity = state.get('runtime', {}).get(identifier, {})
    if activity.get('turnId') != item['turnId']:
        activity = {}
    label = selection(state)['threads'].get(identifier, {}).get('title') or item.get('title')
    hold = item.get('recoveryHold')
    # No raw tool errors, user prompts, account IDs or reservation tokens in the view.
    return {'threadId': identifier, 'title': label if label and label != identifier else None,
            'dueAt': core.recovery_schedule.due_at(state, item),
            'held': bool(hold), 'reason': core.recovery_schedule.hold_reason(hold) if hold else None,
            'lastEventAt': activity.get('seenAt'), 'activity': activity_status(activity, now)}


def last_delivery(state):
    """Summarize confirmed deliveries, without exposing prompts, tokens or account IDs."""
    def timestamp(value):
        return type(value) in (float, int) and math.isfinite(value) and value > 0

    sent = [i for i in (state or {}).get('queue', {}).values()
            if i.get('status') == 'sent' and timestamp(i.get('committedAt')) and timestamp(i.get('dueAt'))]
    if not sent:
        return None
    item = max(sent, key=lambda i: i['committedAt'])
    due, confirmed = item['dueAt'], item['committedAt']
    wake, started = item.get('recoveryWakeAt'), item.get('recoveryStartedAt')
    result = {'confirmedAt': confirmed, 'dueAt': due}
    if timestamp(started) and due <= started <= confirmed:
        result['startedAt'] = started
        if timestamp(wake) and due <= wake <= started:
            result['wokeAt'] = wake
    return result


def monitor_state(state, quota):
    now = time.time()
    items = core.recovery_schedule.pending(state or {}, now, include_held=True)
    candidates = [candidate_status(state, item, now) for item in items]
    candidates.sort(key=lambda entry: (entry['held'], entry['dueAt'], entry['threadId']))
    pending = len(items)
    held = sum(bool(item.get('recoveryHold')) for item in items)
    enabled = bool(state and state['enabled'])
    scheduled = False
    wake_at = None
    schedule_error = (state or {}).get('scheduleError')
    if enabled and pending > held and state.get('automationId') and state.get('scheduledFor'):
        try:
            timing = core.recovery_schedule.verify(state, state['automationId'], state['scheduledFor'], now)
            wake_at = timing['wakeAt']
            scheduled = True
            schedule_error = None
        except ValueError as error:
            schedule_error = str(error)
    threshold = (state or {}).get('settings', {}).get('threshold', 10)
    health = hook_health.cached()
    if not state:
        phase = 'setup_required'
    elif not enabled:
        phase = 'disabled'
    elif health['status'] in {'review_required', 'disabled'}:
        phase = 'hooks_blocked'
    elif health['status'] == 'unavailable':
        phase = 'hooks_unavailable'
    elif scheduled:
        phase = 'schedule_record'
    elif pending > held:
        phase = 'pending_unscheduled'
    elif held:
        phase = 'recovery_held'
    elif quota['remaining'] >= threshold:
        phase = 'waiting_threshold'
    else:
        phase = 'low_quota'
    return {'initialized': bool(state), 'enabled': enabled, 'threshold': threshold,
            'pendingCount': pending, 'heldCount': held, 'scheduled': scheduled, 'phase': phase,
            'candidates': candidates, 'readyCount': pending-held, 'scheduledFor': wake_at,
            'scheduleError': schedule_error, 'lastDelivery': last_delivery(state),
            'selectedCount': len(selection(state)['threads']),
            'lastCheckedAt': (state or {}).get('lastQuota', {}).get('observedAt'),
            'lastEventAt': max([v.get('seenAt', 0) for v in (state or {}).get('runtime', {}).values()] or [0]) or None,
            'serviceConnected': 0 <= now-(state or {}).get('serviceHeartbeatAt', 0) < 20,
            'lastProbeError': (state or {}).get('lastProbeError'),
            'hookTrust': health['status'], 'hookReviewCount': health['reviewCount'], 'modelFreeRead': True}


def read_quota(path, reader_factory=Reader):
    state = saved_state(path)
    usage = None
    for attempt in range(2):
        try:
            connection = reader_factory()
            connection.total_timeout = 8
            with connection as reader:
                usage = reader.call('account/rateLimits/read', {})
            break
        except (ValueError, OSError):
            if attempt == 0:
                time.sleep(0.3)
    if usage is None:
        cached = (state or {}).get('lastQuota', {})
        age = time.time()-cached.get('observedAt', 0)
        if (state and cached.get('accountId') == state.get('accountId') and 0 <= age <= 300
                and isinstance(cached.get('remaining'), (float, int)) and isinstance(cached.get('reset'), (float, int))):
            return {'quota': {'remaining': cached['remaining'], 'resetAt': cached['reset'],
                             'readAt': cached['observedAt']}, 'stale': True,
                    'monitor': monitor_state(state, cached)}
        raise ValueError('暂时无法连接额度服务，请稍后重试。')
    import account_follow
    def confirm():
        with reader_factory() as reader:
            return reader.call('account/rateLimits/read', {})
    usage = account_follow.reconcile(path, usage, confirm)
    state = saved_state(path)
    quota = core.quota(usage, (state or {}).get('settings', {}).get('limitId', 'codex'))
    if reader_factory is Reader:
        hook_health.refresh(Reader)
    if state and quota['accountId'] != state['accountId']:
        raise ValueError('登录账号已改变，请点击续接设置顶部的“识别当前账号”。')
    return {'quota': {'remaining': quota['remaining'], 'resetAt': quota['reset'], 'readAt': time.time()}, 'stale': False,
            'monitor': monitor_state(state, quota)}


def list_threads(path, cursor=None, reader_factory=Reader):
    state = saved_state(path)
    with reader_factory() as reader:
        usage = reader.call('account/rateLimits/read', {})
        import account_follow
        usage = account_follow.reconcile(path, usage, lambda: reader.call('account/rateLimits/read', {}))
        state = saved_state(path)
        quota = core.quota(usage, (state or {}).get('settings', {}).get('limitId', 'codex'))
        if state and quota['accountId'] != state['accountId']:
            raise ValueError('登录账号已改变，请点击续接设置顶部的“识别当前账号”。')
        params = {'limit': 100, 'sortKey': 'updated_at', 'archived': False, 'useStateDbOnly': True,
                  'sourceKinds': ['cli', 'vscode', 'exec', 'appServer']}
        if cursor is not None:
            params['cursor'] = cursor
        result = reader.call('thread/list', params)
    chosen = selection(state)
    if reader_factory is Reader:
        hook_health.refresh(Reader)
    return {'threads': [normalize(thread, state) for thread in result['data']],
            'nextCursor': result.get('nextCursor'), 'selection': {'mode': chosen['mode'],
                'threadIds': list(chosen['threads']), 'revision': selection_revision(chosen)},
            'quota': {'remaining': quota['remaining'], 'resetAt': quota['reset']},
            'monitor': monitor_state(state, quota)}


def update_selection(path, mode, identifiers, reader_factory=Reader, now=None, *, expected_revision=None):
    if mode not in {'automatic', 'selected'} or not isinstance(identifiers, list) or len(identifiers) > 200:
        raise ValueError('选择格式不正确，最多选择 200 个本地对话。')
    if any(not isinstance(i, str) or not i for i in identifiers) or len(set(identifiers)) != len(identifiers):
        raise ValueError('对话标识无效或重复。')
    before = saved_state(path)
    if not before or not before.get('accountId') or not before.get('controllerId'):
        raise ValueError('全局控制尚未初始化。只需初始化一个控制对话，不需要逐个对话设置。')
    revision = selection_revision(selection(before))
    conflict = '续接范围已在其他窗口更改，请刷新后核对并重新保存。'
    if expected_revision is not None and expected_revision != revision:
        raise ValueError(conflict)
    with reader_factory() as reader:
        usage = reader.call('account/rateLimits/read', {})
        import account_follow
        usage = account_follow.reconcile(path, usage, lambda: reader.call('account/rateLimits/read', {}), now)
        before = saved_state(path)
        quota = core.quota(usage, before['settings']['limitId'])
        if quota['accountId'] != before['accountId']:
            raise ValueError('登录账号已改变，未保存选择。')
        # A separate server cannot thread/read every desktop conversation: an
        # unloaded or removed old choice otherwise rejects the entire save.
        # Validate new choices from catalog metadata; retain historical choices
        # only as an allowlist, never as activity, candidates or send authority.
        chosen = selection(before)['threads']
        remaining = set(identifiers)
        targets, unavailable, cursors = {}, [], set()
        cursor = None
        while remaining:
            params = {'limit': 100, 'sortKey': 'updated_at', 'archived': False,
                      'useStateDbOnly': True, 'sourceKinds': ['cli', 'vscode', 'exec', 'appServer']}
            if cursor is not None:
                params['cursor'] = cursor
            result = reader.call('thread/list', params)
            for raw in result['data']:
                identifier = raw.get('id')
                if identifier not in remaining:
                    continue
                item = normalize(raw, before)
                if not item['selectable']:
                    raise ValueError('所选对话不在支持范围内，未保存选择。')
                targets[identifier] = {k: item[k] for k in ['title', 'project', 'updatedAt']}
                remaining.remove(identifier)
            cursor = result.get('nextCursor')
            if not cursor:
                break
            if cursor in cursors:
                raise ValueError('本地对话分页异常，未保存选择。')
            cursors.add(cursor)
        for identifier in remaining:
            if (identifier not in chosen or identifier == before['controllerId']
                    or identifier in before['excluded']):
                raise ValueError('新选择的对话已不可用，请刷新列表后重新选择。未保存选择。')
            targets[identifier] = chosen[identifier]
            unavailable.append(identifier)
        targets = {identifier: targets[identifier] for identifier in identifiers}
        usage = reader.call('account/rateLimits/read', {})
        if core.quota(usage, before['settings']['limitId'])['accountId'] != before['accountId']:
            raise ValueError('登录账号已改变，未保存选择。')
    now = time.time() if now is None else now
    with core.locked(path):
        state = core.load(path)
        if state['accountId'] != before['accountId'] or state['controllerId'] != before['controllerId']:
            raise ValueError('监控归属已改变，未保存选择。')
        old = selection(state)
        if selection_revision(old) != revision:
            raise ValueError(conflict)
        state['selection'] = {'mode': mode, 'threads': targets, 'savedAt': now}
        for item in state['queue'].values():
            if item['status'] == 'pending' and (mode == 'selected' and item['threadId'] not in targets
                    or item.get('captureSource') == 'manual' and item['threadId'] in old['threads'] and item['threadId'] not in targets):
                item['status'] = 'excluded'
                item['exclusionReason'] = 'selection_removed'
        # Saving an allowlist never creates work. Only observed running turns qualify.
        core.observe(state, {'observedAt': now, 'usage': usage, 'threads': []}, now)
        core.event(state, now, 'selection_saved', count=len(targets), mode=mode)
        core.atomic_write(path, state)
    quota = core.quota(usage, state['settings']['limitId'])
    status = monitor_state(state, quota)
    return {'mode': mode, 'threadIds': list(targets), 'unavailableThreadIds': sorted(unavailable),
            'pendingCount': status['pendingCount'], 'revision': selection_revision(state['selection']),
            'scheduled': status['scheduled'], 'sent': False,
            'quota': {'remaining': quota['remaining'], 'resetAt': quota['reset']},
            'monitor': status}
