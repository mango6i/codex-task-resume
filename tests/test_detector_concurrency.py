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
