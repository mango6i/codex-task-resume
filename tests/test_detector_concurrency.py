"""Lifecycle events arriving during a quota read must keep their real ordering."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'server'), str(ROOT/'skills/quota-resume/scripts')]
from test_behavior import state, observation
import hook
import monitor
import state as core


class DetectorConcurrency(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)/'state.json'
        self.reset_state()

    def reset_state(self):
        saved = state()
        saved['runtime']['task'] = {'active': True, 'purpose': 'task',
            'turnId': 'work-turn', 'startedAt': 900, 'seenAt': 990}
        core.atomic_write(self.path, saved)
        self.clock = 1000

    def query_with_event(self, **event):
        with core.locked(self.path):
            saved = core.load(self.path)
            saved['runtime']['task'].update(seenAt=1005, **event)
            core.atomic_write(self.path, saved)
        self.clock = 1010
        return observation()['usage']

    def test_worker_captures_activity_arriving_during_quota_read(self):
        with patch.object(monitor.time, 'time', side_effect=lambda: self.clock):
            monitor.tick(self.path, self.query_with_event)
        saved = core.load(self.path)
        self.assertEqual(len(saved['queue']), 1)
        self.assertEqual(saved['lastQuota']['observedAt'], 1010)
        self.assertEqual(saved['lastProbeSuccessAt'], 1010)
        self.assertEqual(saved['runtime']['task']['seenAt'], 1005)

    def test_work_hook_captures_fresher_same_turn_event_and_arms_once(self):
        payload = {'session_id': 'task', 'turn_id': 'work-turn', 'hook_event_name': 'PreToolUse'}
        with patch.object(hook.time, 'time', side_effect=lambda: self.clock):
            result = hook.handle(self.path, payload, self.query_with_event)
        saved = core.load(self.path)
        self.assertEqual(len(saved['queue']), 1)
        self.assertEqual(saved['lastQuota']['observedAt'], 1010)
        self.assertEqual(saved['armRequest']['requestedAt'], 1010)
        self.assertIn('hookSpecificOutput', result)

    def test_late_quota_result_never_resurrects_a_stopped_turn(self):
        for detector in ('worker', 'hook'):
            with self.subTest(detector=detector):
                self.reset_state()
                def query():
                    return self.query_with_event(active=False)
                with patch.object(hook.time, 'time', side_effect=lambda: self.clock):
                    if detector == 'worker':
                        monitor.tick(self.path, query)
                    else:
                        hook.handle(self.path, {'session_id': 'task', 'turn_id': 'work-turn',
                            'hook_event_name': 'PreToolUse'}, query)
                saved = core.load(self.path)
                self.assertEqual(saved['queue'], {})
                self.assertFalse(saved['runtime']['task']['active'])

    def test_stop_snapshot_uses_event_identity_after_slow_query(self):
        def query():
            self.clock = 1010
            return observation()['usage']
        with patch.object(hook.time, 'time', side_effect=lambda: self.clock):
            result = hook.handle(self.path, {'session_id': 'task', 'turn_id': 'work-turn',
                'hook_event_name': 'Stop'}, query)
        saved = core.load(self.path)
        self.assertEqual(len(saved['queue']), 1)
        self.assertEqual(saved['lastQuota']['observedAt'], 1010)
        self.assertEqual(next(iter(saved['queue'].values()))['capturedAt'], 1000)
        self.assertFalse(saved['runtime']['task']['active'])
        self.assertIsNone(result)
        recovered = observation(1220, 0, 2000, 'idle', 'quota_interrupted', turnCompletedAt=1000)
        item = next(iter(saved['queue'].values()))
        self.assertTrue(core.reserve(saved, recovered, 'task', item['windowKey'], 1220)['accepted'])

    def test_intervening_stop_prevents_old_stop_snapshot_from_replaying(self):
        def query():
            return self.query_with_event(active=False)
        with patch.object(hook.time, 'time', side_effect=lambda: self.clock):
            hook.handle(self.path, {'session_id': 'task', 'turn_id': 'work-turn',
                'hook_event_name': 'Stop'}, query)
        self.assertEqual(core.load(self.path)['queue'], {})

    def test_old_stop_cannot_capture_a_newer_turn_after_quota_read(self):
        def query():
            return self.query_with_event(active=True, turnId='next-turn', startedAt=1005)
        with patch.object(hook.time, 'time', side_effect=lambda: self.clock):
            hook.handle(self.path, {'session_id': 'task', 'turn_id': 'work-turn',
                'hook_event_name': 'Stop'}, query)
        saved = core.load(self.path)
        self.assertEqual([item['turnId'] for item in saved['queue'].values()], ['next-turn'])
        self.assertIsNone(saved.get('armRequest'))

    def test_quota_window_ending_during_read_is_not_captured_as_future_reset(self):
        def query():
            self.clock = 1010
            return observation(reset=1005)['usage']
        with patch.object(monitor.time, 'time', side_effect=lambda: self.clock):
            monitor.tick(self.path, query)
        self.assertEqual(core.load(self.path)['queue'], {})

    def test_slow_read_does_not_freshen_expired_task_activity(self):
        def query():
            self.clock = 1100
            return observation()['usage']
        with patch.object(monitor.time, 'time', side_effect=lambda: self.clock):
            monitor.tick(self.path, query)
        self.assertEqual(core.load(self.path)['queue'], {})

    def test_cached_events_do_not_extend_live_quota_age(self):
        saved = state()
        saved['settings']['checkSeconds'] = 3600
        core.atomic_write(self.path, saved)
        calls = []
        def read():
            calls.append(1)
            return observation(reset=8000)['usage']
        for now in (4000, 4080, 4160, 4240):
            hook.handle(self.path, {'hook_event_name': 'UserPromptSubmit',
                'session_id': str(now), 'turn_id': str(now)}, read, now)
        current = core.load(self.path)
        self.assertEqual(len(calls), 1)
        self.assertEqual(current['lastQuota']['observedAt'], 4000)
        self.assertEqual([i['turnId'] for i in current['queue'].values()], ['4000', '4080'])

    def test_failed_probe_cannot_reuse_earlier_low_quota_for_new_work(self):
        core.atomic_write(self.path, state())
        def failed():
            raise OSError('offline')
        event = {'hook_event_name': 'UserPromptSubmit', 'session_id': 'new', 'turn_id': 'new-turn'}
        monitor.tick(self.path, lambda: observation()['usage'], 1000)
        monitor.tick(self.path, failed, 1060)
        hook.handle(self.path, event, lambda: self.fail('Within throttle'), 1060)
        current = core.load(self.path)
        self.assertTrue(current['lastProbeError'])
        self.assertEqual(current['queue'], {})

    def test_pre_reset_activity_cannot_retire_work_at_first_post_reset_tick(self):
        saved = state()
        saved['settings']['delaySeconds'] = 60
        core.observe(saved, observation(), 1000)
        saved['runtime']['task'] = {'active': True, 'purpose': 'task',
            'turnId': 'work-turn', 'startedAt': 900, 'seenAt': 1095}
        core.atomic_write(self.path, saved)
        monitor.tick(self.path, lambda: observation(now=1160, reset=5000, used=0)['usage'], 1160)
        current = core.load(self.path)
        self.assertEqual(next(iter(current['queue'].values()))['status'], 'pending')
        current['runtime']['task']['seenAt'] = 1161
        fresh = observation(1161, 0, 5000)
        fresh['threads'] = core.runtime_threads(current, 1161)
        core.observe(current, fresh, 1161)
        self.assertEqual(next(iter(current['queue'].values()))['exclusionReason'],
                         'already_running_after_recovery')

    def test_non_window_block_does_not_authorize_later_reset(self):
        usage = observation(used=2)['usage']
        usage['ordinaryUsageAllowed'] = False
        self.assertEqual(core.quota(usage, 'codex')['blockingReset'], 0)
        usage['rateLimitsByLimitId']['codex']['secondary']['usedPercent'] = 100
        self.assertEqual(core.quota(usage, 'codex')['blockingReset'], 9000)

    def test_stop_snapshot_is_not_proof_of_running_after_recovery(self):
        saved = core.load(self.path)
        core.observe(saved, observation(), 1000)
        core.atomic_write(self.path, saved)
        hook.handle(self.path, {'hook_event_name': 'Stop', 'session_id': 'task',
            'turn_id': 'work-turn'}, lambda: observation(1220, 99, 3000)['usage'], 1220)
        current = core.load(self.path)
        self.assertFalse(current['runtime']['task']['active'])
        self.assertEqual(next(iter(current['queue'].values()))['status'], 'pending')

    def test_throttled_workers_coalesce_heartbeat_writes_without_delaying_probes(self):
        calls = []
        def read():
            calls.append(1)
            return observation(used=2)['usage']
        with patch.object(core, 'atomic_write', wraps=core.atomic_write) as write:
            monitor.tick(self.path, read, 1000)
            write.reset_mock()
            for now in (1001, 1005, 1009, 1010, 1011, 1015, 1020):
                monitor.tick(self.path, read, now)
                self.assertLess(now - core.load(self.path)['serviceHeartbeatAt'], 20)
            self.assertEqual(write.call_count, 2)
            monitor.tick(self.path, read, 1060)
        self.assertEqual(len(calls), 2)
