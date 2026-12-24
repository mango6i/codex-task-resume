import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'server'), str(ROOT/'skills/quota-resume/scripts')]
import local_catalog as catalog
import state as core
import preferences
import settings_mcp
import hook


def usage(account='a', used=100):
    return {'accountId': account, 'ordinaryUsageAllowed': True, 'rateLimitsByLimitId': {
        'codex': {'primary': {'usedPercent': used, 'windowDurationMins': 300, 'resetsAt': 2000000000}}}}


class FakeReader:
    calls = []
    account = 'a'
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def call(self, method, params):
        self.calls.append((method, params))
        if method == 'account/rateLimits/read':
            return usage(self.account)
        if method == 'thread/list':
            return {'data': [self.thread('task-a'), self.thread('controller')], 'nextCursor': None}
        if method == 'thread/read':
            return {'thread': self.thread(params['threadId'])}
        raise AssertionError('Unexpected mutation: '+method)
    def thread(self, identifier):
        return {'id': identifier, 'name': '<script>Local task</script>', 'source': 'vscode',
                'cwd': str(ROOT), 'updatedAt': 123, 'status': {'type': 'notLoaded'}}


class Catalog(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/'state.json'
        result = subprocess.run([sys.executable, str(ROOT/'skills/quota-resume/scripts/state.py'),
            '--state', str(self.path), '--now', '900', 'init', '--account', 'a', '--controller', 'controller', '--authorized'],
            capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(result.returncode, 0, result.stderr)
        FakeReader.calls = []
        FakeReader.account = 'a'
    def tearDown(self):
        self.temp.cleanup()

    def test_listing_is_read_only_and_independent_status_is_not_desktop_status(self):
        original = self.path.read_bytes()
        result = catalog.list_threads(self.path, reader_factory=FakeReader)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertTrue(result['threads'][0]['selectable'])
        self.assertEqual(result['threads'][0]['activity'], 'unverified')
        self.assertFalse(result['threads'][1]['selectable'])
        self.assertFalse(result['monitor']['scheduled'])
        self.assertTrue(result['monitor']['modelFreeRead'])
        self.assertEqual([m for m, _ in FakeReader.calls], ['account/rateLimits/read', 'thread/list'])

    def test_manual_selection_is_only_scope_and_never_captures_idle_targets(self):
        result = catalog.update_selection(self.path, 'selected', ['task-a'], FakeReader, now=1000)
        state = core.load(self.path)
        self.assertTrue(state['enabled'])
        self.assertEqual(result['pendingCount'], 0)
        self.assertFalse(result['sent'])
        self.assertFalse(result['scheduled'])
        self.assertEqual(state['queue'], {})
        self.assertTrue(all(m in {'account/rateLimits/read', 'thread/list'} for m, _ in FakeReader.calls))
        catalog.update_selection(self.path, 'selected', [], FakeReader, now=1001)
        self.assertEqual(core.load(self.path)['queue'], {})
        catalog.update_selection(self.path, 'selected', ['task-a'], FakeReader, now=1002)
        self.assertEqual(core.load(self.path)['queue'], {})

    def test_scope_revision_rejects_a_stale_save_before_read_and_under_lock(self):
        first = catalog.list_threads(self.path, reader_factory=FakeReader)['selection']['revision']
        second = catalog.update_selection(self.path, 'selected', ['task-a'], FakeReader, now=1000,
                                          expected_revision=first)['revision']
        self.assertNotEqual(first, second)
        FakeReader.calls.clear()
        with self.assertRaisesRegex(ValueError, '其他窗口'):
            catalog.update_selection(self.path, 'automatic', [], FakeReader, expected_revision=first)
        self.assertFalse(FakeReader.calls)
        target = self.path
        class ConcurrentReader(FakeReader):
            def __exit__(self, *args):
                catalog.update_selection(target, 'selected', [], FakeReader, now=1001)
        with self.assertRaisesRegex(ValueError, '其他窗口'):
            catalog.update_selection(target, 'automatic', ['task-a'], ConcurrentReader, now=1002,
                                     expected_revision=second)
        self.assertEqual(core.load(target)['selection']['threads'], {})
        result = settings_mcp.dispatch_raw('tools/call', {'name':'tasks.select',
            'arguments':{'mode':'automatic', 'threadIds':[], 'expectedRevision':None}}, target)
        self.assertTrue(result['isError'])

    def test_monitor_shows_only_candidate_metadata_and_verified_wake(self):
        s = core.load(self.path)
        now = time.time()
        base = dict(status='pending', capturePolicy=2, hostId='local', turnId='work',
                    resetAt=now+60, expiresAt=now+3600, token='private', reservedMessage='private')
        s.update(automationId='owned', scheduledFor=now+180,
                 selection={'mode':'automatic','threads':{'task-a':{'title':'Saved task'}}},
                 queue={'a':dict(base, threadId='task-a'),
                        'b':dict(base, threadId='missing', recoveryHold={'reason':'No Codex thread found private'}),
                        'c':dict(base, threadId='controller')})
        with patch.object(core.recovery_schedule, 'verify', return_value={'wakeAt':now+190}):
            result = catalog.monitor_state(s, {'remaining':93})
        self.assertEqual(result['scheduledFor'], now+190)
        self.assertEqual([result[k] for k in ('pendingCount','readyCount','heldCount')], [2,1,1])
        ready, held = result['candidates']
        self.assertEqual(ready['title'], 'Saved task')
        self.assertEqual(held['reason'], 'target_unavailable')
        self.assertNotIn('private', json.dumps(result))

    def test_dashboard_delivery_timing_omits_ambiguous_sends_and_missing_measurements(self):
        item = dict(status='sent', dueAt=1100, committedAt=1200, reservedMessage='private')
        state = {'queue':{'confirmed':item,'unknown':dict(item,status='uncertain',committedAt=1300)}}
        self.assertEqual(catalog.last_delivery(state), {'dueAt':1100, 'confirmedAt':1200})
        item.update(recoveryWakeAt=1110, recoveryStartedAt=1140)
        self.assertEqual(catalog.last_delivery(state), {'dueAt':1100, 'confirmedAt':1200,
                                                        'wokeAt':1110, 'startedAt':1140})
        item['recoveryWakeAt'] = 1000
        self.assertNotIn('wokeAt', catalog.last_delivery(state))

    def test_selected_scope_blocks_automatic_capture_and_preserves_completion_checks(self):
        catalog.update_selection(self.path, 'selected', ['task-a'], FakeReader, now=1000)
        state = core.load(self.path)
        obs = {'observedAt': 1001, 'usage': usage(), 'threads': [{'id': 'unselected', 'hostId': 'local',
            'kind': 'codex', 'archived': False, 'isSubagent': False, 'status': 'active',
            'turnId': 'work-turn', 'turnStartedAt': 950, 'purpose': 'task'}]}
        core.observe(state, obs, 1001)
        self.assertEqual(len(state['queue']), 0)
        obs['threads'][0]['id'] = 'task-a'
        core.observe(state, obs, 1001)
        self.assertEqual(len(state['queue']), 1)
        obs['threads'] = [{'id': 'task-a', 'hostId': 'local', 'kind': 'codex', 'archived': False,
            'isSubagent': False, 'status': 'notLoaded', 'assessment': 'completed'}]
        core.observe(state, obs, 1001)
        self.assertEqual(next(iter(state['queue'].values()))['status'], 'completed')
        state['lastProbeAt'] = 1001
        state['lastQuota'] = {**core.quota(usage(), 'codex'), 'observedAt': 1001}
        core.atomic_write(self.path, state)
        hook.handle(self.path, {'hook_event_name': 'UserPromptSubmit', 'session_id': 'unselected'},
                    usage_provider=lambda: usage(), now=1002)
        self.assertFalse(any(i['threadId'] == 'unselected' for i in core.load(self.path)['queue'].values()))

    def test_account_or_scope_failure_keeps_existing_selection_atomic(self):
        preferences.update(self.path, {'followCurrentAccount': False})
        original = self.path.read_bytes()
        FakeReader.account = 'b'
        with self.assertRaises(ValueError):
            catalog.update_selection(self.path, 'selected', ['task-a'], FakeReader)
        self.assertEqual(original, self.path.read_bytes())
        FakeReader.account = 'a'
        for targets in [['controller'], ['task-a', 'task-a']]:
            with self.assertRaises(ValueError):
                catalog.update_selection(self.path, 'selected', targets, FakeReader)
            self.assertEqual(original, self.path.read_bytes())
        raw = FakeReader().thread('remote')
        raw['cwd'] = '//server/share'
        self.assertFalse(catalog.normalize(raw, core.load(self.path))['selectable'])
        raw['cwd'] = str(ROOT)
        raw['source'] = 'subAgent'
        self.assertFalse(catalog.normalize(raw, core.load(self.path))['selectable'])

    def test_disabled_monitor_remains_disabled_when_targets_are_saved(self):
        preferences.update(self.path, {'monitoringEnabled': False})
        result = catalog.update_selection(self.path, 'automatic', ['task-a'], FakeReader)
        self.assertFalse(core.load(self.path)['enabled'])
        self.assertEqual(result['pendingCount'], 0)
        self.assertEqual(core.load(self.path)['selection']['threads']['task-a']['updatedAt'], 123)

    def test_unreadable_historical_choice_does_not_block_valid_selection(self):
        saved = core.load(self.path)
        historical = {'title': 'Removed historical chat', 'project': str(ROOT), 'updatedAt': 10}
        saved['selection'] = {'mode': 'automatic', 'threads': {'removed': historical}}
        core.atomic_write(self.path, saved)
        result = catalog.update_selection(self.path, 'selected', ['removed', 'task-a'], FakeReader, now=1000)
        self.assertEqual(result['threadIds'], ['removed', 'task-a'])
        self.assertEqual(result['unavailableThreadIds'], ['removed'])
        current = core.load(self.path)
        self.assertEqual(current['selection']['threads']['removed'], historical)
        self.assertEqual(current['queue'], {})
        self.assertIsNone(current.get('automationId'))
        self.assertNotIn('thread/read', [method for method, _ in FakeReader.calls])
        catalog.update_selection(self.path, 'selected', ['task-a'], FakeReader, now=1001)
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, '新选择'):
            catalog.update_selection(self.path, 'selected', ['task-a', 'removed'], FakeReader, now=1002)
        self.assertEqual(self.path.read_bytes(), original)

    def test_unloaded_targets_are_validated_from_bounded_catalog_pages(self):
        class PagedReader(FakeReader):
            def call(self, method, params):
                if method == 'thread/read':
                    raise AssertionError('An independent server must not load desktop chats')
                if method == 'thread/list':
                    self.calls.append((method, params))
                    if not params.get('cursor'):
                        return {'data': [self.thread('task-a')], 'nextCursor': 'page-2'}
                    return {'data': [self.thread('task-b')], 'nextCursor': None}
                return super().call(method, params)
        result = catalog.update_selection(self.path, 'selected', ['task-b', 'task-a'], PagedReader, now=1000)
        self.assertEqual(result['threadIds'], ['task-b', 'task-a'])
        self.assertEqual(result['unavailableThreadIds'], [])
        self.assertEqual(len([m for m, _ in FakeReader.calls if m == 'thread/list']), 2)

    def test_catalog_failure_or_repeated_cursor_keeps_selection_unchanged(self):
        class BrokenReader(FakeReader):
            failure = True
            def call(self, method, params):
                if method == 'thread/list':
                    if self.failure:
                        raise ValueError('catalog unavailable')
                    return {'data': [], 'nextCursor': 'same-page'}
                return super().call(method, params)
        original = self.path.read_bytes()
        for failure in [True, False]:
            BrokenReader.failure = failure
            with self.assertRaises(ValueError):
                catalog.update_selection(self.path, 'selected', ['task-a'], BrokenReader)
            self.assertEqual(self.path.read_bytes(), original)

    def test_saving_scope_rejects_account_change_after_catalog_read(self):
        class ChangedReader(FakeReader):
            reads = 0
            def call(self, method, params):
                if method == 'account/rateLimits/read':
                    self.reads += 1
                    return usage('a' if self.reads == 1 else 'b')
                return super().call(method, params)
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, '登录账号已改变'):
            catalog.update_selection(self.path, 'selected', ['task-a'], ChangedReader)
        self.assertEqual(self.path.read_bytes(), original)

    def test_monitor_distinguishes_waiting_threshold_pending_and_unverified_schedule(self):
        state = core.load(self.path)
        state['settings']['threshold'] = 1
        original = self.path.read_bytes()
        self.assertEqual(catalog.monitor_state(None, {'remaining': 92})['phase'], 'setup_required')
        for remaining, expected in [(92, 'waiting_threshold'), (1, 'waiting_threshold'), (0, 'low_quota')]:
            result = catalog.monitor_state(state, {'remaining': remaining})
            self.assertEqual(result['phase'], expected)
            self.assertEqual(result['threshold'], 1)
            self.assertEqual(result['pendingCount'], 0)
            self.assertFalse(result['scheduled'])
        state['queue']['example'] = {'status': 'pending', 'capturePolicy': 2, 'threadId': 'task-a',
                                    'hostId': 'local', 'turnId': 'turn', 'expiresAt': 2000000000,
                                    'resetAt': 2000000000}
        self.assertEqual(catalog.monitor_state(state, {'remaining': 0})['phase'], 'pending_unscheduled')
        state['automationId'], state['scheduledFor'] = 'saved-record', 2000000120
        shown = catalog.monitor_state(state, {'remaining': 0})
        self.assertEqual(shown['phase'], 'pending_unscheduled')
        self.assertFalse(shown['scheduled'])
        state['enabled'] = False
        self.assertEqual(catalog.monitor_state(state, {'remaining': 0})['phase'], 'disabled')
        self.assertEqual(self.path.read_bytes(), original)

    def test_fixed_entrypoint_and_native_management_action_are_registered(self):
        tools = {tool['name']: tool for tool in settings_mcp.tools()}
        entry = tools['settings.manage']
        self.assertIn({'type': 'global'}, entry['_meta']['openai/ui']['entrypoints'])
        self.assertEqual(entry['_meta']['ui']['resourceUri'], settings_mcp.EDITOR_URI)
        action = settings_mcp.read_settings(self.path)['layout'][0]['items'][0]
        self.assertEqual(action['tool'], 'settings.editor')
        self.assertEqual(tools['settings.editor']['title'], '管理 Codex 任务续接')
        self.assertEqual(list(core.load(self.path)['queue']), [])
        resource = settings_mcp.dispatch('resources/read', {'uri': settings_mcp.EDITOR_URI}, self.path)['contents'][0]
        self.assertEqual(resource['_meta']['openai/widgetCSP']['redirect_domains'], ['https://github.com'])
        self.assertEqual(resource['_meta']['ui']['csp']['connectDomains'], [])


if __name__ == '__main__':
    unittest.main()
