"""Cross-window delivery, unavailable targets, and long-tool capture regressions."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_behavior import state, observation
import hook
import local_catalog
import recovery_fast as fast
import recovery_schedule
import state as core


class AuditRegressions(unittest.TestCase):
    def captured(self):
        saved = state()
        core.observe(saved, observation(), 1000)
        return saved, next(iter(saved['queue'].values()))

    def test_delivery_is_once_per_turn_across_windows_and_account_copies(self):
        for outcome in ('reserved', 'sent', 'uncertain'):
            with self.subTest(outcome=outcome):
                saved, item = self.captured()
                prior = deepcopy(item)
                prior.update(status=outcome, windowKey='different-window', token='keep')
                saved['queue']['prior'] = prior
                result = core.reserve(saved, observation(1220, 0, 2000, 'idle', 'quota_interrupted'),
                                      'task', item['windowKey'], 1220)
                self.assertFalse(result['accepted'])
                self.assertEqual(prior['status'], outcome)
                self.assertEqual(prior['token'], 'keep')

    def test_unavailable_turn_is_retained_without_rearming_other_work(self):
        saved, item = self.captured()
        request = {'threadId': 'task', 'turnId': item['turnId'], 'windowKey': item['windowKey'],
                   'reason': 'No Codex thread found'}
        self.assertEqual(fast.defer(saved, request, 1220), {'held': 1})
        self.assertEqual(item['status'], 'pending')
        self.assertEqual(fast.plan(saved, 1220), [])
        self.assertIsNone(recovery_schedule.request(saved, Path('state.json'), 1220))
        self.assertFalse(core.reserve(saved, observation(1220, 0, 2000, 'idle', 'quota_interrupted'),
                                      'task', item['windowKey'], 1220)['accepted'])
        with patch.object(local_catalog.hook_health, 'cached', return_value={'status': 'trusted', 'reviewCount': 0}), \
                patch.object(local_catalog.time, 'time', return_value=1220):
            view = local_catalog.monitor_state(saved, {'remaining': 99})
        self.assertEqual(view['phase'], 'recovery_held')
        self.assertEqual((view['pendingCount'], view['heldCount']), (1, 1))

    def test_late_read_failure_cannot_hold_another_turn_or_a_reserved_send(self):
        saved, item = self.captured()
        payload = {'threadId': 'task', 'turnId': 'older-turn', 'windowKey': item['windowKey']}
        self.assertEqual(fast.defer(saved, payload, 1220), {'held': 0})
        item['status'] = 'reserved'
        payload['turnId'] = item['turnId']
        self.assertEqual(fast.defer(saved, payload, 1220), {'held': 0})

    def test_pre_tool_event_captures_before_a_long_tool_instead_of_waiting_for_completion(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'state.json'
            saved = state()
            core.atomic_write(path, saved)
            prompt = {'session_id': 'task', 'turn_id': 'work-turn',
                      'hook_event_name': 'UserPromptSubmit', 'prompt': 'Finish the feature'}
            hook.handle(path, prompt, lambda: observation(used=20)['usage'], 900)
            # The last event is now older than the worker's 90-second window.
            pre = {**prompt, 'hook_event_name': 'PreToolUse'}
            result = hook.handle(path, pre, lambda: observation()['usage'], 1000)
            current = core.load(path)
            self.assertEqual(len(recovery_schedule.pending(current, 1000)), 1)
            self.assertEqual(current['runtime']['task']['seenAt'], 1000)
            self.assertIn('hookSpecificOutput', result)
            self.assertEqual(current['armRequest']['status'], 'pending')

    def test_only_current_turn_work_event_releases_held_candidate(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'state.json'
            saved, item = self.captured()
            item['recoveryHold'] = {'at': 1000, 'reason': 'Unavailable'}
            saved['runtime']['task'] = {'active': True, 'purpose': 'task', 'turnId': 'work-turn',
                                         'startedAt': 900, 'seenAt': 1000}
            saved['lastProbeAt'] = 1000
            core.atomic_write(path, saved)
            event = {'session_id': 'task', 'turn_id': 'older', 'hook_event_name': 'PostToolUse'}
            hook.handle(path, event, lambda: self.fail('No query'), 1001)
            self.assertTrue(next(iter(core.load(path)['queue'].values()))['recoveryHold'])
            hook.handle(path, {**event, 'turn_id': 'work-turn'}, lambda: self.fail('No query'), 1002)
            self.assertNotIn('recoveryHold', next(iter(core.load(path)['queue'].values())))

    def test_explicit_quota_blocks_are_not_overridden_by_healthy_percentages(self):
        for fields in ({'spendControlReached': True}, {'spendControlReached': None},
                       {'rateLimitReachedType': 'model'}):
            usage = observation(used=10)['usage']
            usage['rateLimitsByLimitId']['codex'].update(fields)
            self.assertFalse(core.quota(usage, 'codex')['allowed'])

    def test_stale_active_badge_does_not_claim_current_runtime_activity(self):
        saved = state()
        saved['runtime']['task'] = {'active': True, 'seenAt': 900}
        thread = {'id': 'task', 'source': 'appServer', 'cwd': str(Path(__file__).parent)}
        with patch.object(local_catalog.time, 'time', return_value=1000):
            self.assertEqual(local_catalog.normalize(thread, saved)['activity'], 'stale_active')

    def test_already_working_after_reset_does_not_rearm_each_tool_event(self):
        saved, item = self.captured()
        core.observe(saved, observation(1220, 0, 2000, 'active'), 1220, capture=False)
        self.assertEqual(item['exclusionReason'], 'already_running_after_recovery')
        self.assertEqual(fast.plan(saved, 1220), [])

    def test_archived_candidate_is_retired_without_altering_send_history(self):
        saved, item = self.captured()
        saved['queue']['prior'] = {'status': 'sent', 'token': 'keep'}
        core.observe(saved, observation(1220, 0, 2000, 'idle', 'quota_interrupted', archived=True),
                     1220, capture=False)
        self.assertEqual(item['exclusionReason'], 'unsupported_native_target')
        self.assertEqual(saved['queue']['prior'], {'status': 'sent', 'token': 'keep'})
