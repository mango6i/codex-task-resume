"""Recover only recorded native quota failures, without reading task text."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from test_behavior import state, observation
import state as core
import recovery_fast as fast
import hook


class FastRecovery(unittest.TestCase):
    def test_quota_fallback_reads_fresh_account_data_without_touching_state(self):
        usage = observation(1220, 0, 2000)['usage']
        with patch.object(hook, 'read_usage', return_value=usage) as reader, \
                patch.object(fast.time, 'time', return_value=1220), \
                patch.object(core, 'load', side_effect=AssertionError('No state read for quota fallback')):
            self.assertEqual(fast.read_quota(), {'usage': usage, 'observedAt': 1220})
            reader.assert_called_once_with()

    def setUp(self):
        self.s = state()
        core.observe(self.s, observation(), 1000)
        self.window = next(iter(self.s['queue'].values()))['windowKey']
        self.payload = {'threadId':'task', 'windowKey':self.window, 'observedAt':1220,
            'usage':observation(1220,0,2000)['usage'],
            'snapshot':{'polls':[{'thread':{'id':'task','hostId':'local','status':{'type':'systemError'}},
                'latestTurn':{'id':'work-turn','status':'failed','startedAt':900,'completedAt':1105,
                              'error':{'message':'You’ve hit your usage limit.'}},
                'assistantPhase':'commentary'}]}}

    def reserve(self, payload=None, now=1220):
        obs = fast.native_observation(self.s, payload or self.payload, now)
        return {'accepted':False} if obs is None else core.reserve(self.s,obs,'task',self.window,now)

    def test_native_error_is_sufficient_and_exact_multiline_text_is_preserved(self):
        result = self.reserve()
        self.assertTrue(result['accepted'])
        self.assertEqual(result['message'],self.s['settings']['message'])
        self.assertEqual(result['threadId'],'task')
        self.assertFalse(self.reserve()['accepted'])

    def test_exact_workspace_credit_exhaustion_is_a_quota_failure(self):
        self.payload['snapshot']['polls'][0]['latestTurn']['error']['message'] = 'Your workspace is out of credits. Add credits to continue.'
        self.assertTrue(self.reserve()['accepted'])

    def test_native_quota_signals_are_specific(self):
        self.assertTrue(fast.quota_failure({'message': '您已达到使用上限。升级套餐或充值额度以继续。'}))
        self.assertTrue(fast.quota_failure({'codexErrorInfo': 'usageLimitExceeded'}))
        for message in ('Disk quota exceeded', 'Quota exceeded on storage device', '磁盘额度已耗尽'):
            self.assertFalse(fast.quota_failure({'message': message}))
        self.assertFalse(fast.quota_failure({'codexErrorInfo': 'contextWindowExceeded',
                                             'message': 'You’ve hit your usage limit.'}))

    def test_ambiguous_status_and_attached_tasks_cannot_reserve(self):
        for field in ('attachedThreadParentId', 'ephemeral', 'errors', 'waiting'):
            p = deepcopy(self.payload)
            thread = p['snapshot']['polls'][0]['thread']
            if field == 'waiting':
                thread['status']['activeFlags'] = ['waitingForApproval']
                self.assertFalse(fast.reserve_target(self.s, p, 1220)['accepted'])
            else:
                if field == 'errors':
                    p['snapshot']['errors'] = [{'threadId': 'task'}]
                else:
                    thread[field] = True
                with self.assertRaises(ValueError):
                    fast.reserve_target(self.s, p, 1220)

    def test_slow_check_cannot_reserve_or_discard_replacement_turn(self):
        p = {**self.payload, **fast.plan(self.s, 1220)[0]}
        core.observe(self.s, observation(now=1001, turnId='next-turn', turnStartedAt=1001), 1001)
        self.assertFalse(fast.reserve_target(self.s, p, 1220)['accepted'])
        self.assertEqual(fast.defer(self.s, p, 1220), {'held': 0})
        self.assertEqual([t['turnId'] for t in fast.plan(self.s, 1220)], ['next-turn'])

    def test_same_turn_reactivation_has_separate_identity(self):
        key, original = next(iter(self.s['queue'].items()))
        p = {**self.payload, **fast.plan(self.s, 1220)[0]}
        self.s['queue'][key + '-new'] = dict(original, capturedAt=1003)
        original['recoveryHold'] = {'reason': 'unavailable'}
        self.assertEqual(fast.defer(self.s, p, 1220)['held'], 0)
        self.assertFalse(fast.reserve_target(self.s, p, 1220)['accepted'])
        current = {**self.payload, **fast.plan(self.s, 1220)[0]}
        self.assertTrue(fast.reserve_target(self.s, current, 1220)['accepted'])
        self.assertEqual(original['status'], 'pending')

    def test_newer_blocked_quota_wins_during_native_status_read(self):
        p = {**self.payload, **fast.plan(self.s, 1220)[0]}
        core.observe(self.s, observation(1222, 100, 2000), 1222, capture=False)
        self.assertFalse(fast.reserve_target(self.s, p, 1223)['accepted'])
        self.assertEqual(self.s['lastQuota']['observedAt'], 1222)
        self.assertEqual(fast.finish(self.s, 'state.json', 1223)['request']['dueAt'], 2120)

    def test_long_prompt_changes_before_reservation_do_not_lock_or_send_stale_text(self):
        p = {**self.payload, **fast.plan(self.s, 1220)[0]}
        self.s['settings']['message'] = '中\r\n'*4000
        first = fast.reserve_target(self.s, p, 1220)
        self.assertEqual(first['prepareMessage'], self.s['settings']['message'])
        self.s['settings']['message'] = '新\r\n'*4000
        second = fast.reserve_target(self.s, dict(p, messageDigest=first['messageDigest']), 1220)
        self.assertFalse(second['accepted'])
        self.assertNotEqual(first['messageDigest'], second['messageDigest'])
        item = next(iter(self.s['queue'].values()))
        self.assertEqual(item['status'], 'pending')
        receipt = fast.reserve_target(self.s, dict(p, messageDigest=second['messageDigest']), 1220)
        self.assertTrue(receipt['accepted'])
        self.assertNotIn('message', receipt)
        self.assertEqual(receipt['messageDigest'], second['messageDigest'])
        self.assertEqual(item['reservedMessage'], '新\r\n'*4000)

    def test_mixed_due_times_skip_overdue_and_expiring_without_losing_early_wakes(self):
        self.assertEqual(fast.finish(self.s, 'state.json', 1221, skipped_early=[1220])['request']['dueAt'], 1220)
        self.assertEqual(fast.finish(self.s, 'state.json', 1221)['action'], 'none')
        item = next(iter(self.s['queue'].values()))
        self.s['queue']['later'] = dict(item, threadId='later', resetAt=3000)
        self.s['queue']['expires'] = dict(item, threadId='expires', resetAt=2000, expiresAt=2100)
        self.assertEqual(fast.finish(self.s, 'state.json', 1221)['request']['dueAt'], 3120)
        self.s['lastQuota'].update(allowed=False, blockingReset=2800, observedAt=1221)
        item['expiresAt'] = 2400
        self.assertEqual(fast.finish(self.s, 'state.json', 1221)['request']['dueAt'], 3120)

    def test_completed_paused_waiting_active_and_changed_turns_never_send(self):
        for change in ['completed','final','paused','approval','active','superseded','other_error','archived','subagent']:
            with self.subTest(change=change):
                self.setUp()
                poll = self.payload['snapshot']['polls'][0]
                if change == 'completed':poll['latestTurn']['status']='completed'
                if change == 'final':poll['assistantPhase']='final_answer'
                if change == 'paused':poll['latestTurn']['status']='interrupted'
                if change == 'approval':poll['thread']['status']={'type':'active','activeFlags':['waitingOnApproval']}
                if change == 'active':poll['thread']['status']={'type':'active'}
                if change == 'superseded':poll['latestTurn']['id']='new-user-turn'
                if change == 'other_error':poll['latestTurn']['error']['message']='Network connection failed'
                if change == 'archived':poll['thread']['archived']=True
                if change == 'subagent':poll['thread']['isSubagent']=True
                self.assertFalse(self.reserve()['accepted'])

    def test_quota_delay_identity_and_existing_reservations_still_gate_delivery(self):
        for change in ['early','no_reset','exhausted','account','old_error','disabled','reserved','uncertain','excluded']:
            with self.subTest(change=change):
                self.setUp()
                q=self.payload['usage']['rateLimitsByLimitId']['codex']['primary']
                if change=='early':self.s['settings']['delaySeconds']=300
                if change=='no_reset':q['resetsAt']=1100
                if change=='exhausted':q['usedPercent']=100
                if change=='account':self.payload['usage']['accountId']='different'
                if change=='old_error':self.payload['snapshot']['polls'][0]['latestTurn']['completedAt']=500
                if change=='disabled':self.s['enabled']=False
                if change in {'reserved','uncertain'}:next(iter(self.s['queue'].values()))['status']=change
                if change=='excluded':self.s['excluded']=['task']
                self.assertFalse(self.reserve()['accepted'])

    def test_unrecorded_native_target_and_failed_envelopes_are_rejected(self):
        p=deepcopy(self.payload)
        p['threadId']='unrecorded'
        self.assertIsNone(fast.native_observation(self.s,p,1220))
        self.payload['snapshot']={'isError':True,'content':[{'type':'text','text':'not available'}]}
        with self.assertRaises(ValueError):self.reserve()

    def test_only_queue_ids_are_in_plan(self):
        self.s['selection']={'mode':'automatic','threads':{'never-recorded':{'title':'Do not inspect'}}}
        self.assertEqual([i['threadId'] for i in fast.plan(self.s,1220)],['task'])
        self.s['excluded']=['task']
        self.assertEqual(fast.plan(self.s,1220),[])

    def test_newer_window_checked_first_and_changed_timer_blocks_old_plan(self):
        item = next(iter(self.s['queue'].values()))
        self.s['queue']['new'] = dict(item, threadId='current', resetAt=1400)
        self.assertEqual([t['threadId'] for t in fast.plan(self.s, 1700)], ['current','task'])
        p = {**self.payload, **fast.plan(self.s, 1220)[1], 'timerId':'old'}
        self.s['automationId'] = 'new'
        self.assertFalse(fast.reserve_target(self.s, p, 1220)['accepted'])
        self.assertEqual(fast.defer(self.s, p, 1220)['held'], 0)
        self.assertEqual(item['status'], 'pending')

    def test_capture_latency_uses_actual_native_wake_not_predicted_time(self):
        self.s['automationId'] = 'owned'
        self.s['scheduleWakeAt'] = 1221
        record = {'kind':'heartbeat', 'target_thread_id':'controller', 'last_run_at':1225000}
        with patch.object(core.recovery_schedule, 'native_record', return_value=record):
            prepared = fast.dispatch_plan(self.s, 1230)
        p = {**self.payload, **prepared['targets'][0], 'timerId':'owned', 'observedAt':1231,
             'plannedAt':prepared['plannedAt'], 'wokeAt':prepared['wokeAt']}
        self.assertTrue(fast.reserve_target(self.s, p, 1232)['accepted'])
        item = next(iter(self.s['queue'].values()))
        self.assertEqual((item['recoveryWakeAt'],item['recoveryStartedAt']), (1225,1230))

    def test_finish_only_rearms_early_or_truly_exhausted_windows(self):
        with patch.object(core.recovery_schedule,'request',return_value={'dueAt':1220}) as request:
            self.assertEqual(fast.finish(self.s,'state.json',1100)['action'],'rearm')
            self.assertEqual(request.call_count,1)
        record={'kind':'heartbeat','target_thread_id':'controller','status':'PAUSED','next_run_at':None}
        self.s['automationId']='same'
        with patch.object(core.recovery_schedule,'native_record',return_value=record):
            self.assertEqual(fast.finish(self.s,'state.json',1220)['action'],'none')
            self.s['lastQuota'].update(allowed=False,blockingReset=9000,observedAt=1220)
            with patch.object(core.recovery_schedule,'request',return_value={'dueAt':9120}):
                self.assertEqual(fast.finish(self.s,'state.json',1220)['action'],'rearm')
            self.s['excluded']=['task']
            self.assertEqual(fast.finish(self.s,'state.json',1220)['action'],'none')

    def test_account_change_is_reported_and_disables_dispatch(self):
        self.payload['usage']['accountId']='different'
        self.assertEqual(self.reserve(),{'accepted':False,'reason':'account_changed'})
        self.assertFalse(self.s['enabled'])

    def test_superseded_capture_in_same_window_cannot_block_the_current_turn(self):
        older=deepcopy(next(iter(self.s['queue'].values())))
        older['turnId']='superseded-work'
        self.s['queue']['old-capture']=older
        self.assertTrue(self.reserve()['accepted'])
        self.assertEqual(older['status'],'excluded')

    def test_recovery_cannot_capture_a_new_active_turn_while_checking_an_old_candidate(self):
        poll=self.payload['snapshot']['polls'][0]
        poll['thread']['status']={'type':'active'}
        poll['latestTurn'].update(id='new-unrecorded-turn',status='inProgress')
        self.payload['usage']['rateLimitsByLimitId']['codex']['primary']['usedPercent']=99
        self.assertFalse(self.reserve()['accepted'])
        self.assertEqual(len(self.s['queue']),1)
        self.assertEqual(next(iter(self.s['queue'].values()))['status'],'excluded')


if __name__=='__main__':unittest.main()
