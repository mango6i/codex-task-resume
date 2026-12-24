"""Automatic login changes and unchanged-account overnight recovery."""
import copy
from pathlib import Path
import tempfile
import unittest

import account_follow
import hook
import monitor
import preferences
import recovery_fast as fast
import recovery_schedule
import state as core
from test_behavior import state, observation


class AccountFollow(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/'state.json'
        s = state()
        s['settings']['followCurrentAccount'] = True
        core.observe(s, observation(), 1000)
        s['runtime']['task'] = {'active': False, 'turnId': 'work-turn', 'seenAt': 1000}
        s['queue']['uncertain'] = {'status': 'uncertain', 'token': 'never-replay'}
        s['automationId'] = 'one-owned-check'
        s['scheduledFor'] = 1220
        core.atomic_write(self.path, s)

    def usage(self, account='b', reset=3000, used=0):
        u = observation(used=used, reset=reset)['usage']
        u['accountId'] = account
        return u

    def follow(self, account='b', now=1106):
        usage = self.usage(account)
        account_follow.reconcile(self.path, usage, lambda: copy.deepcopy(usage), now)
        return core.load(self.path)

    def payload(self, now=1107):
        s = core.load(self.path)
        item = next(i for i in s['queue'].values() if i.get('status') == 'pending')
        return {'threadId': 'task', 'windowKey': item['windowKey'], 'observedAt': now,
            'usage': self.usage(s['accountId'], reset=1050),
            'snapshot': {'polls': [{'thread': {'id': 'task', 'hostId': 'local', 'status': {'type': 'systemError'}},
                'latestTurn': {'id': 'work-turn', 'status': 'failed', 'startedAt': 900,
                    'completedAt': 1105, 'error': {'message': 'You have hit your usage limit.'}}}]}}

    def test_switch_requires_two_live_reads_and_preserves_original_failure_window(self):
        saved = self.follow()
        self.assertEqual(saved['accountId'], 'b')
        self.assertTrue(saved['enabled'])
        self.assertEqual(saved['automationId'], 'one-owned-check')
        self.assertEqual(saved['queue']['uncertain']['token'], 'never-replay')
        item = next(i for i in saved['queue'].values() if i.get('status') == 'pending')
        self.assertEqual(item['resetAt'], 1100)
        self.assertEqual(item['capturedAt'], 1000)
        self.assertEqual(recovery_schedule.due_at(saved, item), 1106)
        self.assertEqual(saved['runtime']['task']['seenAt'], 1000)
        self.assertEqual(len(list(self.path.parent.glob('state.before-account-rebind-*.json'))), 1)

    def test_available_new_account_can_reserve_only_exact_native_quota_failure(self):
        saved = self.follow()
        p = self.payload()
        obs = fast.native_observation(saved, p, 1107)
        self.assertTrue(core.reserve(saved, obs, 'task', p['windowKey'], 1107)['accepted'])
        self.assertFalse(core.reserve(saved, obs, 'task', p['windowKey'], 1107)['accepted'])

    def test_switch_cannot_restart_completed_or_paused_or_different_turn(self):
        for status, turn in [('completed', 'work-turn'), ('interrupted', 'work-turn'), ('failed', 'new-turn')]:
            with self.subTest(status=status, turn=turn):
                saved = self.follow()
                p = self.payload()
                p['snapshot']['polls'][0]['latestTurn'].update(status=status, id=turn)
                obs = fast.native_observation(saved, p, 1107)
                self.assertFalse(core.reserve(saved, obs, 'task', p['windowKey'], 1107)['accepted'])

    def test_switched_account_needs_available_credit_not_the_capture_threshold(self):
        saved = self.follow()
        saved['settings']['threshold'] = 10
        p = self.payload()
        for used, allowed, expected in [(100, True, False), (92, False, False), (92, True, True)]:
            p['usage'] = dict(self.usage('b', used=used), ordinaryUsageAllowed=allowed)
            self.assertEqual(fast.reserve_target(copy.deepcopy(saved), p, 1107)['accepted'], expected)

    def test_same_account_checks_never_move_original_nighttime_due(self):
        original = self.path.read_bytes()
        usage = self.usage('a')
        account_follow.reconcile(self.path, usage, lambda: self.fail('No second query on same account'), 1150)
        self.assertEqual(original, self.path.read_bytes())
        s = core.load(self.path)
        self.assertEqual(next(i for i in fast.plan(s, 1219))['dueAt'], 1220)
        self.assertFalse(core.observe(s, observation(1219, 0, 3000, 'idle', 'quota_interrupted'), 1219)['due'])
        self.assertEqual(len(core.observe(s, observation(1220, 0, 3000, 'idle', 'quota_interrupted'), 1220)['due']), 1)
        s['settings']['delaySeconds'] = 180
        self.assertFalse(core.observe(s, observation(1221, 0, 3000, 'idle', 'quota_interrupted'), 1221)['due'])
        self.assertEqual(len(core.observe(s, observation(1280, 0, 3000, 'idle', 'quota_interrupted'), 1280)['due']), 1)

    def test_confirmed_account_switch_allows_one_recheck_of_unavailable_target(self):
        saved = core.load(self.path)
        item = next(i for i in saved['queue'].values() if i.get('status') == 'pending')
        item['recoveryHold'] = {'at': 1001, 'reason': 'No native target on previous account'}
        core.atomic_write(self.path, saved)
        switched = self.follow()
        carried = next(i for i in switched['queue'].values() if i.get('status') == 'pending')
        self.assertNotIn('recoveryHold', carried)
        retired = next(i for i in switched['queue'].values() if i.get('exclusionReason') == 'account_rebound')
        self.assertIn('recoveryHold', retired)
        self.assertEqual(len(fast.plan(switched, 1107)), 1)
        self.assertEqual(switched['queue']['uncertain']['token'], 'never-replay')

    def test_unstable_or_failed_identity_preserves_binding_and_queue(self):
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, '正在切换'):
            account_follow.reconcile(self.path, self.usage(), lambda: self.usage('c'), 1106)
        self.assertEqual(before, self.path.read_bytes())
        with self.assertRaises(ValueError):
            account_follow.reconcile(self.path, self.usage(), lambda: {}, 1106)
        self.assertEqual(before, self.path.read_bytes())

    def test_manual_off_survives_account_switch_and_old_probe_cannot_reenable(self):
        preferences.update(self.path, {'monitoringEnabled': False}, 1104)
        calls = []
        monitor.tick(self.path, lambda: calls.append(True), 1105)
        self.assertEqual(calls, [])
        self.assertFalse(self.follow()['enabled'])
        self.assertFalse(core.load(self.path)['monitoringRequested'])

    def test_connected_worker_follows_without_creating_idle_candidates_or_timers(self):
        s = core.load(self.path)
        s['queue'] = {}
        s['automationId'] = None
        core.atomic_write(self.path, s)
        monitor.tick(self.path, lambda: self.usage(), 1106)
        saved = core.load(self.path)
        self.assertEqual(saved['accountId'], 'b')
        self.assertTrue(saved['enabled'])
        self.assertEqual(saved['queue'], {})
        self.assertIsNone(saved['automationId'])

    def test_task_event_follows_without_fake_activity_or_wrong_thread_capture(self):
        s = core.load(self.path)
        s['queue'] = {}
        core.atomic_write(self.path, s)
        hook.handle(self.path, {'hook_event_name': 'UserPromptSubmit', 'session_id': 'task',
            'turn_id': 'new-work', 'prompt': 'Do the work'}, lambda: self.usage(used=99), 1106)
        saved = core.load(self.path)
        self.assertEqual(saved['accountId'], 'b')
        self.assertEqual(saved['runtime']['task']['turnId'], 'new-work')
        self.assertTrue(any(i.get('turnId') == 'new-work' and i['status'] == 'pending' for i in saved['queue'].values()))

    def test_switch_back_keeps_send_records_and_uses_current_live_quota(self):
        self.follow()
        saved = self.follow('a', 1108)
        self.assertEqual(saved['accountId'], 'a')
        self.assertEqual(saved['lastQuota']['accountId'], 'a')
        self.assertEqual(saved['queue']['uncertain']['token'], 'never-replay')
        self.assertEqual(sum(i.get('status') == 'pending' for i in saved['queue'].values()), 1)

    def test_return_to_origin_requires_original_reset_and_current_delay_after_multiple_hops(self):
        self.follow('b', 1002)
        self.follow('c', 1003)
        saved = self.follow('a', 1004)
        saved['settings']['delaySeconds'] = 180
        item, = recovery_schedule.pending(saved, 1004)
        self.assertEqual(item['captureAccountId'], 'a')
        self.assertEqual(recovery_schedule.due_at(saved, item), 1280)
        for now, reset, allowed in [(1005, 1100, False), (1279, 3000, False),
                                    (1280, 1100, False), (1280, 3000, True)]:
            obs = observation(now, 0, reset, 'idle', 'quota_interrupted', turnCompletedAt=1001)
            self.assertEqual(core.reserve(saved, obs, 'task', item['windowKey'], now)['accepted'], allowed)

    def test_legacy_switch_history_restores_origin_and_old_account_hold(self):
        saved = core.load(self.path)
        item, = recovery_schedule.pending(saved, 1000)
        item['recoveryHold'] = {'at': 1001, 'reason': 'Recorded task: No Codex thread found for threadId: task'}
        core.atomic_write(self.path, saved)
        self.follow('b', 1002)
        saved = self.follow('a', 1003)
        for row in saved['queue'].values():
            row.pop('captureAccountId', None)
            if row['status'] == 'pending':
                row.pop('recoveryHold', None)
                row.update(accountSwitchReadyAt=1003, recoveryAccountSwitch=True)
        core.atomic_write(self.path, saved)
        migrated = core.load(self.path)
        self.assertFalse(fast.plan(migrated, 1003))
        carried, = recovery_schedule.pending(migrated, 1003, include_held=True)
        self.assertEqual(carried['captureAccountId'], 'a')
        self.assertEqual(carried['dueAt'], 1220)
        self.assertEqual(carried['recoveryHold'], item['recoveryHold'])

    def test_legacy_switch_without_original_ledger_cannot_bypass_delay(self):
        saved = self.follow('b', 1002)
        item, = recovery_schedule.pending(saved, 1002)
        item.pop('captureAccountId')
        saved['queue'] = {'remaining': item}
        core.atomic_write(self.path, saved)
        self.assertEqual(fast.plan(core.load(self.path), 1002)[0]['dueAt'], 1220)
        self.assertEqual(fast.plan(self.follow('c', 1003), 1003)[0]['dueAt'], 1220)

    def test_old_clients_clearing_hold_on_every_switch_cannot_restore_failed_login(self):
        saved = self.follow('b', 1002)
        item, = recovery_schedule.pending(saved, 1002)
        item['recoveryHold'] = {'at': 1003, 'reason': 'No Codex thread found'}
        core.atomic_write(self.path, saved)
        self.follow('c', 1004)
        saved = self.follow('b', 1005)
        item, = recovery_schedule.pending(saved, 1005, include_held=True)
        item.pop('recoveryHold')
        core.atomic_write(self.path, saved)
        self.follow('a', 1006)
        saved = self.follow('b', 1007)
        self.assertEqual(fast.plan(saved, 1007), [])
        self.assertEqual(len(fast.plan(self.follow('d', 1008), 1008)), 1)

    def test_unavailable_target_holds_are_per_login_and_cleared_by_real_activity(self):
        saved = self.follow('b', 1002)
        item, = recovery_schedule.pending(saved, 1002)
        item['recoveryHold'] = {'at': 1003, 'code': 'target_unavailable'}
        saved['automationId'] = None
        core.atomic_write(self.path, saved)
        self.assertEqual(len(fast.plan(self.follow('c', 1004), 1004)), 1)
        self.assertFalse(fast.plan(self.follow('b', 1005), 1005))
        hook.handle(self.path, {'hook_event_name': 'UserPromptSubmit', 'session_id': 'task',
            'turn_id': 'work-turn', 'prompt': 'Resume work'}, lambda: self.fail('Use cache'), 1006)
        self.assertEqual(len(fast.plan(core.load(self.path), 1006)), 1)
        self.follow('c', 1007)
        self.assertEqual(len(fast.plan(self.follow('b', 1008), 1008)), 1)

    def test_previous_login_runtime_cannot_retire_captured_turn_after_switch(self):
        saved = core.load(self.path)
        saved['runtime']['task'].update(active=True, purpose='task', startedAt=900)
        core.atomic_write(self.path, saved)
        monitor.tick(self.path, lambda: self.usage(), 1012)
        current = core.load(self.path)
        self.assertEqual(len(fast.plan(current, 1012)), 1)
        self.assertFalse(core.runtime_threads(current, 1012))
        self.assertTrue(core.reserve(current, {**observation(1013, 0, 3000, 'idle',
            'quota_interrupted', turnCompletedAt=1001), 'usage': self.usage()},
            'task', fast.plan(current, 1013)[0]['windowKey'], 1013)['accepted'])

    def test_previous_login_runtime_requires_new_event_before_low_quota_capture(self):
        saved = core.load(self.path)
        saved.update(automationId=None, queue={})
        saved['runtime']['task'].update(active=True, purpose='task', startedAt=900)
        core.atomic_write(self.path, saved)
        monitor.tick(self.path, lambda: self.usage(used=99), 1012)
        self.assertFalse(core.load(self.path)['queue'])
        hook.handle(self.path, {'hook_event_name': 'PreToolUse', 'session_id': 'task',
            'turn_id': 'work-turn'}, lambda: self.fail('Use cache'), 1013)
        item, = recovery_schedule.pending(core.load(self.path), 1013)
        self.assertEqual(item['captureAccountId'], 'b')
        self.assertEqual(item['capturedAt'], 1013)

    def test_default_threshold_is_ten_and_follow_setting_is_explicitly_boolean(self):
        p = self.path.with_name('fresh.json')
        self.assertEqual(preferences.values(p)['threshold'], 10)
        self.assertTrue(preferences.values(p)['followCurrentAccount'])
        with self.assertRaises(ValueError):
            preferences.update(self.path, {'followCurrentAccount': 'true'})

    def test_return_to_bound_account_restores_only_automatic_suspension(self):
        s = core.load(self.path)
        s.update(enabled=False, monitoringRequested=True, authorization={'at': 900})
        core.atomic_write(self.path, s)
        usage = self.usage('a')
        account_follow.reconcile(self.path, usage, lambda: self.fail('Same account'), 1106)
        saved = core.load(self.path)
        self.assertTrue(saved['enabled'])
        self.assertEqual(saved['scheduledFor'], 1220)
        self.assertEqual(next(i for i in saved['queue'].values() if i.get('status') == 'pending')['resetAt'], 1100)
