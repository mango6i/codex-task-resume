"""Explicit account migration; preserve the user's monitoring intent. Never sends."""
import os
import time

import hook
import account_follow
import preferences
import state as core


def rebind(path, confirmed, usage_provider=hook.read_usage, now=None):
    if confirmed is not True:
        raise ValueError('请点击“绑定当前账号”按钮确认关联。')
    before = core.load(path) if path.exists() else None
    if not before:
        raise ValueError('请先初始化一次控制对话，再使用账号绑定按钮。')
    # Resolve identity from the live account endpoint, never from UI text or a
    # cached quota. A second read rejects a login change during this operation.
    first = core.quota(usage_provider(), before['settings']['limitId'])
    usage = usage_provider()
    quota = core.quota(usage, before['settings']['limitId'])
    if first['accountId'] != quota['accountId']:
        raise ValueError('登录账号正在切换，未修改绑定。请登录稳定后重试。')
    now = time.time() if now is None else now
    with core.locked(path):
        s = core.load(path)
        if (s['accountId'], s['controllerId']) != (before['accountId'], before['controllerId']):
            raise ValueError('绑定已被其他操作修改，请刷新后重试。')
        changed = account_follow.migrate(path, s, usage, now,
            automatic=s['settings'].get('followCurrentAccount', False))
        if changed:
            core.atomic_write(path, s)
    from local_catalog import monitor_state
    return {'changed': changed, 'values': preferences.values(path),
        'quota': {'remaining': quota['remaining'], 'resetAt': quota['reset'], 'readAt': now},
        'monitor': monitor_state(s, quota), 'sent': False}
