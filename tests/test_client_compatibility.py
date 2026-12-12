"""Desktop hook lifecycle, cached UI resources and durable Windows writes."""
import json
import concurrent.futures
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'server'), str(ROOT/'skills/quota-resume/scripts')]
import hook
import local_catalog
import recovery_schedule
import settings_mcp
import i18n
import state as core
from test_behavior import state, observation


class ClientCompatibility(unittest.TestCase):
    def test_first_concurrent_writers_keep_every_durable_update(self):
        self.save()
        barrier = threading.Barrier(8)
        def update(_):
            barrier.wait(timeout=3)
            with core.locked(self.path):
                saved = core.load(self.path)
                saved['testCounter'] = saved.get('testCounter', 0)+1
                core.atomic_write(self.path, saved)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as workers:
            list(workers.map(update, range(8)))
        self.assertEqual(core.load(self.path)['testCounter'], 8)

    def test_windows_system_proxy_is_passed_to_child_without_changing_parent(self):
        with patch.dict(os.environ, {'PATH': 'fixture'}, clear=True), patch.object(hook.os, 'name', 'nt'), \
                patch.object(hook.urllib.request, 'getproxies', return_value={'https': 'http://127.0.0.1:7897', 'no': 'localhost'}):
            child = hook.quota_environment()
            self.assertEqual(child['HTTPS_PROXY'], 'http://127.0.0.1:7897')
            self.assertEqual(child['NO_PROXY'], 'localhost')
            self.assertNotIn('HTTPS_PROXY', os.environ)

    def test_explicit_proxy_overrides_including_empty_values_are_preserved(self):
        with patch.dict(os.environ, {'https_proxy': '', 'NO_PROXY': 'private.local'}, clear=True), \
                patch.object(hook.os, 'name', 'nt'), \
                patch.object(hook.urllib.request, 'getproxies', return_value={'https': 'http://system:7897', 'no': 'localhost'}):
            self.assertEqual(hook.quota_environment(), dict(os.environ))

    def test_non_windows_proxy_environment_is_unchanged(self):
        with patch.object(hook.os, 'name', 'posix'), patch.object(hook.urllib.request, 'getproxies') as provider:
            self.assertEqual(hook.quota_environment(), dict(os.environ))
            provider.assert_not_called()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'state.json'
        self.s = state()

    def save(self):
        core.atomic_write(self.path, self.s)

    def event(self, name, **fields):
        return {'session_id': 'task', 'turn_id': 'work-turn',
                'hook_event_name': name, 'prompt': 'Finish the feature', **fields}

    def test_stop_never_creates_a_continuation_or_invalidates_captured_turn(self):
        core.observe(self.s, observation(), 1000)
        self.s['runtime']['task'] = {'active': True, 'seenAt': 1000, 'startedAt': 900,
                                   'turnId': 'work-turn', 'purpose': 'task'}
        self.save()
        result = hook.handle(self.path, self.event('Stop'), lambda: observation()['usage'], 1001)
        self.assertIsNone(result)
        saved = core.load(self.path)
        self.assertFalse(saved['runtime']['task']['active'])
        self.assertEqual(next(iter(saved['queue'].values()))['status'], 'pending')
        self.assertFalse(saved.get('armRequest'))
        # The same native failed turn still qualifies after genuine recovery.
        due = core.observe(saved, observation(1220, 0, 2000, 'idle', 'quota_interrupted'), 1220)['due']
        self.assertEqual([x['turnId'] for x in due], ['work-turn'])

    def test_first_low_quota_seen_at_stop_records_work_but_does_not_spawn_a_turn(self):
        self.save()
        hook.handle(self.path, self.event('UserPromptSubmit'), lambda: observation(used=20)['usage'], 900)
        result = hook.handle(self.path, self.event('Stop'), lambda: observation()['usage'], 1000)
        self.assertIsNone(result)
        saved = core.load(self.path)
        self.assertEqual(next(iter(saved['queue'].values()))['turnId'], 'work-turn')
        self.assertFalse(saved['runtime']['task']['active'])
        self.assertIsNone(saved.get('scheduledFor'))

    def test_unrelated_healthy_project_never_receives_another_turns_arm_prompt(self):
        core.observe(self.s, observation(), 1000)
        self.save()
        result = hook.handle(self.path, self.event('UserPromptSubmit', session_id='other', turn_id='other-turn'),
                             lambda: observation(used=20)['usage'], 1001)
        self.assertIsNone(result)
        self.assertFalse(core.load(self.path).get('armRequest'))

    def test_interrupt_persists_pause_without_waiting_for_quota(self):
        core.observe(self.s, observation(), 1000)
        self.s['runtime']['task'] = {'active': True, 'seenAt': 1000, 'startedAt': 900,
                                   'turnId': 'work-turn', 'purpose': 'task'}
        self.save()
        hook.handle(self.path, self.event('Interrupt'), lambda: self.fail('No network during Interrupt'), 1001)
        self.assertEqual(next(iter(core.load(self.path)['queue'].values()))['status'], 'user_paused')

    def test_structured_subagent_source_is_ignored_without_mutating_parent(self):
        self.save()
        original = self.path.read_bytes()
        self.assertIsNone(hook.handle(self.path, self.event('UserPromptSubmit', source={'subAgent': {'thread_spawn': {}}}),
                                      lambda: self.fail('Subagent cannot probe parent'), 1000))
        self.assertEqual(self.path.read_bytes(), original)

    def test_installer_scopes_health_and_verifies_all_runtime_scripts(self):
        install = (ROOT/'install.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('TASK_RESUME_PLUGIN_ID="$($sourceManifest.name)@$($market.name)"', install)
        section = install.split('$installedFile = Join-Path $installedCache', 1)[0].rsplit('foreach ($relative in @(', 1)[1]
        runtime = ROOT/'skills/quota-resume/scripts'
        for path in sorted(runtime.iterdir()):
            if path.suffix in {'.py', '.js'}:
                with self.subTest(path=path.name):
                    self.assertIn("'" + str(path.relative_to(ROOT)).replace('/', chr(92)) + "'", section)

    def test_all_known_cached_templates_remain_readable(self):
        for uri, filename in settings_mcp.UI_FILES.items():
            result = settings_mcp.dispatch_raw('resources/read', {'uri': uri}, self.path)['contents'][0]
            self.assertIn('<!doctype html>', result['text'].lower())
            self.assertEqual(result['_meta']['ui']['prefersBorder'], filename != 'settings.html')
        with self.assertRaisesRegex(ValueError, 'Resource not found'):
            settings_mcp.dispatch_raw('resources/read', {'uri': 'ui://task-resume/../../state.json'}, self.path)

    def test_pinned_entry_avoids_old_resource_cache_and_old_links_still_work(self):
        old_uri = 'ui://task-resume/settings.html'
        cache = {old_uri: '<button data-threshold="1">1%</button>'}
        entry = next(t for t in settings_mcp.tools() if t['name'] == 'settings.manage')
        uri = entry['_meta']['ui']['resourceUri']
        self.assertNotIn(uri, cache)
        self.assertEqual(uri, entry['_meta']['openai/outputTemplate'])
        for saved_uri in (uri, old_uri, 'ui://task-resume/settings-0123456789abcdef-zh-CN.html'):
            text = settings_mcp.dispatch_raw('resources/read', {'uri': saved_uri}, self.path)['contents'][0]['text']
            for value in range(1, 5):
                self.assertNotIn(f'data-threshold="{value}"', text)
            for value in range(5, 11):
                self.assertIn(f'data-threshold="{value}"', text)
        launcher = settings_mcp.dispatch_raw('resources/read', {'uri': settings_mcp.LAUNCHER_URI}, self.path)['contents'][0]['text']
        self.assertIn(json.dumps(uri), launcher)
        self.assertNotIn('__TASK_RESUME_EDITOR_URI_JSON__', launcher)

    def test_ui_identity_changes_with_content_and_stays_stable_for_same_build(self):
        fixture = self.path.parent/'ui-source'
        for relative in ('ui/settings.html', 'ui/launcher.html', 'ui/translations.json',
                         'assets/icon.svg', 'server/i18n.py'):
            target = fixture/relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT/relative).read_bytes())
        before = i18n.resource_revision(fixture)
        self.assertEqual(before, i18n.resource_revision(fixture))
        self.assertEqual(before, settings_mcp.UI_REVISION)
        ui = fixture/'ui/settings.html'
        ui.write_text(ui.read_text(encoding='utf-8')+'<!-- updated interface -->', encoding='utf-8')
        self.assertNotEqual(before, i18n.resource_revision(fixture))

    def test_temporary_windows_sharing_violation_preserves_atomic_ledger(self):
        self.save()
        replace = os.replace
        error = PermissionError('sharing violation')
        error.winerror = 32
        attempts = []
        def retry(source, target):
            attempts.append(1)
            if len(attempts) < 3:
                raise error
            replace(source, target)
        self.s['queue']['sent'] = {'status': 'sent', 'token': 'do-not-replay'}
        with patch.object(core.os, 'replace', side_effect=retry), patch.object(core.time, 'sleep'):
            self.save()
        self.assertEqual(core.load(self.path)['queue']['sent']['token'], 'do-not-replay')
        original = self.path.read_bytes()
        with patch.object(core.os, 'replace', side_effect=error), patch.object(core.time, 'sleep'):
            with self.assertRaises(PermissionError):
                core.atomic_write(self.path, {'invalid': 'replacement'})
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])

    def test_expired_catalog_budget_never_sends_another_request(self):
        reader = local_catalog.Reader()
        reader.deadline = 0
        with self.assertRaisesRegex(ValueError, '超时'):
            reader.call('thread/read', {'threadId': 'task'})

    def test_ambiguous_native_store_is_not_guessed(self):
        root = self.path.parent/'sqlite'
        root.mkdir()
        for name in ('codex.db', 'codex-dev.db'):
            (root/name).touch()
        with patch.dict(os.environ, {'CODEX_HOME': str(self.path.parent)}):
            with self.assertRaisesRegex(ValueError, 'ambiguous'):
                recovery_schedule.native_record('existing')

    def test_corrupt_saved_switch_or_scope_cannot_expand_authorization(self):
        for field, value in [('enabled', 'false'), ('selection', {'mode': 'all', 'threads': {}}),
                             ('excluded', 'task'), ('settings', {**self.s['settings'], 'delaySeconds': 0})]:
            with self.subTest(field=field):
                core.atomic_write(self.path, {**self.s, field: value})
                original = self.path.read_bytes()
                with self.assertRaises(ValueError):
                    core.load(self.path)
                self.assertEqual(self.path.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
