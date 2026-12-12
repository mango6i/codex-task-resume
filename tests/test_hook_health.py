"""Do not report a connected quota worker as a ready task detector."""
import os
import unittest
from unittest.mock import patch
import hook_health
import local_catalog
from test_behavior import state, observation


def report(trust='trusted', enabled=True, plugin_id='skillhub-quota-resume@skillhub-local'):
    return {'data': [{'hooks': [{'pluginId': plugin_id,
        'eventName': event, 'enabled': enabled, 'trustStatus': trust} for event in hook_health._events],
        'errors': []}]}


class HookHealth(unittest.TestCase):
    def test_modified_scripts_require_review_even_when_enabled(self):
        self.assertEqual(hook_health.classify(report('modified')),
                         {'status': 'review_required', 'reviewCount': 7})
        with patch.object(hook_health, 'cached', return_value={'status': 'review_required', 'reviewCount': 7}):
            view = local_catalog.monitor_state(state(), {'remaining': 6})
        self.assertEqual(view['phase'], 'hooks_blocked')
        self.assertFalse(view['scheduled'])

    def test_trusted_disabled_missing_and_other_plugins(self):
        self.assertEqual(hook_health.classify(report())['status'], 'trusted')
        self.assertEqual(hook_health.classify(report(enabled=False))['status'], 'disabled')
        self.assertEqual(hook_health.classify({'data': []})['status'], 'unavailable')
        r = report()
        r['data'][0]['hooks'].pop()
        self.assertEqual(hook_health.classify(r)['status'], 'unavailable')

    def test_custom_marketplace_reports_only_the_installed_hooks(self):
        custom = 'skillhub-quota-resume@custom-local'
        owned = report('modified', plugin_id=custom)
        default = report()
        combined = {'data': owned['data'] + default['data']}
        with patch.dict(os.environ, {'TASK_RESUME_PLUGIN_ID': custom}):
            self.assertEqual(hook_health.classify(combined),
                             {'status': 'review_required', 'reviewCount': 7})
            self.assertEqual(hook_health.classify(default)['status'], 'unavailable')
            self.assertEqual(hook_health.classify(report(plugin_id=custom))['status'], 'trusted')

    def test_refresh_is_bounded_cached_and_uses_only_hook_metadata(self):
        calls = []
        class Reader:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def call(self, method, params):
                calls.append((method, params))
                return report('modified')
        with patch.object(hook_health, '_cache', {'status': 'not_checked', 'reviewCount': 0, 'checkedAt': 0}):
            first = hook_health.refresh(Reader, 1000)
            self.assertEqual(hook_health.refresh(Reader, 1001), first)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], 'hooks/list')
            self.assertEqual(hook_health.cached(1100)['status'], 'not_checked')
