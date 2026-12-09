"""Read native hook trust metadata only; never grant trust or inspect chats."""
from pathlib import Path
import threading
import time

_cache = {'status': 'not_checked', 'reviewCount': 0, 'checkedAt': 0}
_lock = threading.Lock()
_events = {'userPromptSubmit', 'preToolUse', 'postToolUse', 'stop', 'interrupt', 'sessionStart', 'sessionEnd'}


def classify(result):
    groups = result.get('data', [])
    hooks = [h for g in groups for h in g.get('hooks', [])
             if h.get('pluginId') == 'skillhub-quota-resume@skillhub-local']
    if any(g.get('errors') for g in groups) or not _events.issubset({h.get('eventName') for h in hooks}):
        return {'status': 'unavailable', 'reviewCount': 0}
    review = [h for h in hooks if h.get('trustStatus') not in {'trusted', 'managed'}]
    if review:
        return {'status': 'review_required', 'reviewCount': len(review)}
    if any(h.get('enabled') is not True for h in hooks):
        return {'status': 'disabled', 'reviewCount': 0}
    return {'status': 'trusted', 'reviewCount': 0}


def cached(now=None):
    now = time.time() if now is None else now
    if not 0 <= now-_cache['checkedAt'] <= 90:
        return {'status': 'not_checked', 'reviewCount': 0}
    return dict(_cache)


def refresh(reader_factory, now=None):
    global _cache
    now = time.time() if now is None else now
    with _lock:
        if 0 <= now-_cache['checkedAt'] < 60:
            return dict(_cache)
        try:
            connection = reader_factory()
            connection.total_timeout = 8
            with connection as reader:
                result = reader.call('hooks/list', {'cwds': [str(Path(__file__).resolve().parents[1])]})
            health = classify(result)
        except (ValueError, OSError, KeyError, TypeError):
            health = {'status': 'unavailable', 'reviewCount': 0}
        _cache = {**health, 'checkedAt': now}
        return dict(_cache)
