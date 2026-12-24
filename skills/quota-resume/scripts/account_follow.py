"""Follow a confirmed live login without changing task permissions or sending."""
import copy
import os
import stat
import time
import uuid

import state as core


def migrate(path, s, usage, now, *, automatic=False, probe_token=None):
    """Caller holds the state lock and has confirmed the live identity twice."""
    q = core.quota(usage, s['settings']['limitId'])
    if q['accountId'] == s['accountId']:
        return False
    for item in [path, *path.parents]:
        attrs = item.lstat()
        if item.is_symlink() or getattr(attrs, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
            raise ValueError('绑定路径包含链接，未修改账号。')
    backup = path.with_name('state.before-account-rebind-'+uuid.uuid4().hex+'.json')
    with backup.open('xb') as stream:
        stream.write(path.read_bytes())
        stream.flush()
        os.fsync(stream.fileno())
    old_account = s['accountId']
    requested = core.monitoring_requested(s)
    s.setdefault('accountWindows', {})[old_account] = {
        'lastQuota': copy.deepcopy(s.get('lastQuota')), 'lastSeenAt': now}
    runtime = copy.deepcopy(s['runtime'])
    for activity in runtime.values():
        activity['accountId'] = q['accountId']
        if activity.get('active'):
            # A recent event from the previous login cannot prove that the
            # task is still running, or create a capture for this login.
            activity['awaitingAccountActivity'] = True
    # Automatic following keeps the one owned timer for native revalidation.
    # A missing current-account timer still uses the explicit native-not-found
    # repair, rather than spawning a second monitor from this worker.
    if not automatic and s.get('automationId'):
        s.setdefault('retiredAutomations', []).append({'id': s['automationId'],
            'accountId': old_account, 'controllerId': s['controllerId'], 'retiredAt': now})
    transferred = {}
    scope = s.get('selection', {})
    origins, unavailable, delivered = core.account_history(s['queue'])
    for item in list(s['queue'].values()):
        if item.get('status') != 'pending':
            continue
        turn = (item['threadId'], item.get('turnId'))
        transferable = (item.get('capturePolicy') == 2 and item.get('turnId')
            and item.get('hostId') == 'local' and item.get('expiresAt', 0) >= now
            and item['threadId'] != s['controllerId'] and item['threadId'] not in s['excluded']
            and (scope.get('mode') != 'selected' or item['threadId'] in scope.get('threads', {}))
            and turn not in delivered)
        if transferable:
            carried = copy.deepcopy(item)
            carried.pop('recoveryHold', None)
            carried.pop('recoveryHoldReleasedAt', None)
            if automatic:
                # A switch cannot make a previously inaccessible target readable
                # on a login that already failed to find this exact turn.
                hold = unavailable.get((*turn, q['accountId']))
                if hold:
                    carried['recoveryHold'] = hold.copy()
                if 'captureAccountId' not in carried:
                    identity = (*turn, item.get('windowKey'), item.get('capturedAt'))
                    carried['captureAccountId'] = (origins.get(identity)
                        if item.get('recoveryAccountSwitch') else old_account)
                if carried['captureAccountId'] and carried['captureAccountId'] != q['accountId']:
                    carried.update(accountSwitchReadyAt=now, recoveryAccountSwitch=True, dueAt=now)
                else:
                    carried.pop('accountSwitchReadyAt', None)
                    carried.pop('recoveryAccountSwitch', None)
                    carried['dueAt'] = item['resetAt'] + s['settings']['delaySeconds']
            else:
                due = q['reset']+s['settings']['delaySeconds']
                carried.update(captureAccountId=q['accountId'], resetAt=q['reset'], dueAt=due, windowKey=q['key'],
                    expiresAt=due+s['settings']['expiryHours']*3600)
                carried.pop('accountSwitchReadyAt', None)
                carried.pop('recoveryAccountSwitch', None)
            carried.update(accountId=q['accountId'], reboundAt=now, previousAccountId=old_account)
            key = q['accountId']+':'+carried['windowKey']+':'+item['threadId']+':'+item['turnId']
            transferred[key] = carried
        item.update(status='excluded', exclusionReason='account_rebound', accountId=old_account)
    for key, carried in transferred.items():
        if key in s['queue']:
            key += ':binding:'+uuid.uuid4().hex
        s['queue'][key] = carried
    s.update(accountId=q['accountId'], enabled=requested, monitoringRequested=requested,
        runtime=runtime, scheduledFor=None, scheduleWakeAt=None, scheduleVerifiedAt=None,
        prearmResetAt=None, armRequest=None, armLeaseUntil=0, nextArmAfter=0,
        scheduleError=None, probeToken=probe_token or uuid.uuid4().hex,
        probeLeaseUntil=0, lastProbeAt=now, lastProbeError=None,
        lastQuota={**q, 'observedAt': now}, lastLiveUsage=usage,
        lastProbeSuccessAt=now, lastProbeSource='automatic_account_follow' if automatic else 'account_rebind')
    if not automatic:
        s.update(automationId=None, serviceHeartbeatAt=0)
    core.event(s, now, 'account_rebound', previousAccountId=old_account,
        accountId=q['accountId'], backup=backup.name, transferredCount=len(transferred),
        source='automatic account follow' if automatic else 'explicit account bind button')
    return True


def reconcile(path, usage, usage_provider, now=None, probe_token=None):
    """Two stable live reads; no cached identity, history lookup, or dispatch."""
    if not path.exists():
        return usage
    before = core.load(path)
    first = core.quota(usage, before['settings']['limitId'])
    if not before['settings'].get('followCurrentAccount', False):
        return usage
    if first['accountId'] == before['accountId']:
        # A prior automatic mismatch pause is distinct from the user switching
        # monitoring off. Returning to the bound account restores only the
        # former, keeping all original due times and send reservations.
        if not before['enabled'] and core.monitoring_requested(before) and before.get('authorization'):
            with core.locked(path):
                s = core.load(path)
                if (s['accountId'] == first['accountId'] and not s['enabled']
                        and s['settings'].get('followCurrentAccount') and core.monitoring_requested(s)
                        and s.get('authorization')):
                    s['enabled'] = True
                    core.event(s, time.time() if now is None else now, 'account_follow_resumed')
                    core.atomic_write(path, s)
        return usage
    confirmed = usage_provider()
    second = core.quota(confirmed, before['settings']['limitId'])
    if first['accountId'] != second['accountId']:
        raise ValueError('登录账号正在切换，未修改绑定。请登录稳定后重试。')
    now = time.time() if now is None else now
    with core.locked(path):
        s = core.load(path)
        if not s['settings'].get('followCurrentAccount', False):
            return confirmed
        if probe_token is not None and s.get('probeToken') != probe_token:
            return confirmed
        if s['accountId'] not in {before['accountId'], second['accountId']}:
            raise ValueError('绑定已被其他操作修改，请刷新后重试。')
        if migrate(path, s, confirmed, now, automatic=True, probe_token=probe_token):
            core.atomic_write(path, s)
    return confirmed
