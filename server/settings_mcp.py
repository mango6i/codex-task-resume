"""Local stdio MCP server exposing OpenAI structured plugin settings. No network or inference."""
import argparse
import json
import re
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT/'skills/quota-resume/scripts'))
import state as core
import preferences
import local_catalog
import i18n
import monitor
import account_binding

VERSION = '1.0.0'
SETTINGS_CAP = {'readTool': 'settings.read', 'updateTool': 'settings.update'}
UI_REVISION = i18n.resource_revision()
UI_LOCALE = i18n.language()
EDITOR_URI = f'ui://task-resume/settings-{UI_REVISION}-{UI_LOCALE}.html'
LAUNCHER_URI = f'ui://task-resume/launcher-{UI_REVISION}-{UI_LOCALE}.html'
UI_FILES = {EDITOR_URI: 'settings.html', LAUNCHER_URI: 'launcher.html',
            'ui://task-resume/settings.html': 'settings.html',
            'ui://task-resume/launcher.html': 'launcher.html'}
# The manifest version is fixed. Existing desktop entrypoints can keep a URI
# from a previous build, so known published resources remain readable.
for _suffix in ('20261016-bilingual', '20261016-compact-header', '20261018-announcements',
                '20261018-balanced-switches', '20261018-keyword', '20261018-catalog',
                '20261019-recovery'):
    UI_FILES[f'ui://task-resume/settings-studio-{_suffix}.html'] = 'settings.html'
    UI_FILES[f'ui://task-resume/settings-launcher-studio-{_suffix}.html'] = 'launcher.html'
PROPERTIES = {
    'threshold': {'type': 'number', 'title': '剩余额度低于（%）', 'minimum': 0.01, 'maximum': 99,
                  'description': '严格低于这个百分比时，记录正在运行的本机任务。默认 10%。'},
    'followCurrentAccount': {'type': 'boolean', 'title': '自动跟随登录账号',
                            'description': '切换账号后自动识别，无需重复绑定；已有额度中断候选可使用新账号的额度续接。'},
    'delayMinutes': {'type': 'number', 'title': '额度刷新后等待（分钟）', 'minimum': 1, 'maximum': 60,
                     'description': '默认 2 分钟。例如 19:13 刷新，目标约 19:15。'},
    'message': {'type': 'string', 'title': '自动发送内容', 'minLength': 1, 'maxLength': 12000,
                'description': '按保存的原文续接未完成的工作，保留换行并跳过已完成内容。'},
    'checkSeconds': {'type': 'integer', 'title': '检测最短间隔（秒）', 'minimum': 30, 'maximum': 3600,
                    'description': '插件服务连接期间定期查询，与任务事件共用节流；断开后停止。'},
    'monitoringEnabled': {'type': 'boolean', 'title': '开启自动续接',
                          'description': '需先初始化控制对话，并在本地客户端信任检测脚本。关闭后立即停止后续发送。'}
}


def read_settings(path):
    return {'schema': {'type': 'object', 'properties': PROPERTIES},
            'values': preferences.values(path),
            'layout': [
                {'kind': 'group', 'title': '统一管理', 'items': [
                    {'kind': 'tool', 'tool': 'settings.editor',
                     'description': '点击管理参数、勾选本地对话和查看排程。全局保存，不需要逐个对话发指令。'}]},
                {'kind': 'group', 'title': '触发条件', 'items': [
                    {'kind': 'property', 'property': 'threshold'},
                    {'kind': 'property', 'property': 'delayMinutes'}]},
                {'kind': 'group', 'title': '续接内容', 'items': [
                    {'kind': 'property', 'property': 'message'}]},
                {'kind': 'group', 'title': '运行控制', 'items': [
                    {'kind': 'property', 'property': 'checkSeconds'},
                    {'kind': 'property', 'property': 'followCurrentAccount'},
                    {'kind': 'property', 'property': 'monitoringEnabled'}]}]}


def tools():
    return [
        {'name': 'settings.read', 'title': '读取额度恢复续接设置',
         'description': '读取设置表单及当前参数，不创建监控或发送消息。',
         'inputSchema': {'type': 'object', 'additionalProperties': False},
         'outputSchema': {'type': 'object', 'properties': {'schema': {'type': 'object'},
             'values': {'type': 'object'}, 'layout': {'type': 'array', 'items': {'type': 'object'}}},
             'required': ['schema', 'values']},
         'annotations': {'readOnlyHint': True, 'openWorldHint': False}},
        {'name': 'settings.update', 'title': '保存额度恢复续接设置',
         'description': '只修改用户提交的设置。仅显式开启监控开关时启用自动续接。',
         'inputSchema': {'type': 'object', 'properties': {'set': {'type': 'object',
             'properties': PROPERTIES, 'minProperties': 1, 'additionalProperties': False}},
             'required': ['set'], 'additionalProperties': False},
         'outputSchema': {'type': 'object', 'properties': {'values': {'type': 'object'}}, 'required': ['values']},
         'annotations': {'readOnlyHint': False, 'destructiveHint': False,
                         'idempotentHint': True, 'openWorldHint': False},
         '_meta': {'ui': {'visibility': ['app', 'model']}}},
        {'name': 'settings.editor', 'title': '管理 Codex 任务续接',
         'description': '打开客户端内的设置表单；从原生插件设置按钮打开时，由客户端以官方弹窗承载。打开不会修改参数或启用监控。',
         'inputSchema': {'type': 'object', 'additionalProperties': False},
         'outputSchema': {'type': 'object', 'properties': {'values': {'type': 'object'},
             'configured': {'type': 'boolean'}, 'version': {'type': 'string'}},
             'required': ['values', 'configured', 'version']},
         'annotations': {'readOnlyHint': True, 'openWorldHint': False},
         '_meta': {'ui': {'resourceUri': EDITOR_URI, 'visibility': ['app', 'model']},
                   'openai/outputTemplate': EDITOR_URI,
                   'openai/widgetAccessible': True}},
        {'name': 'settings.manage', 'title': 'Codex 任务续接 · 管理',
         'description': '固定管理入口。统一修改参数、只读列出本地对话并手动勾选续接目标。打开不发送消息。',
         'inputSchema': {'type': 'object', 'additionalProperties': False},
         'annotations': {'readOnlyHint': True, 'openWorldHint': False},
         '_meta': {'ui': {'resourceUri': EDITOR_URI, 'visibility': ['app']},
                   'openai/outputTemplate': EDITOR_URI,
                   'openai/ui': {'entrypoints': [{'type': 'global'}, {'type': 'settings'}]}}},
        {'name': 'quota.read', 'title': '读取五小时额度',
         'description': '只读读取实际五小时额度和刷新时间，不发送消息、不调用模型。',
         'inputSchema': {'type': 'object', 'additionalProperties': False},
         'annotations': {'readOnlyHint': True, 'openWorldHint': False},
         '_meta': {'ui': {'visibility': ['app', 'model']}}},
        {'name': 'account.rebind', 'title': '绑定当前登录账号',
         'description': '仅由绑定按钮关联当前账号。按其刷新时间更新已记录候选，保留参数、选择和用户监控开关，备份旧状态，不发送消息。',
         'inputSchema': {'type': 'object', 'properties': {'confirmed': {'type': 'boolean', 'const': True}},
                         'required': ['confirmed'], 'additionalProperties': False},
         'annotations': {'readOnlyHint': False, 'idempotentHint': True, 'destructiveHint': False,
                         'openWorldHint': False},
         '_meta': {'ui': {'visibility': ['app']}}},
        {'name': 'tasks.list', 'title': '读取本地对话与排程',
         'description': '只读列出本机根对话、全局选择和实际排程，不调用模型。独立读取连接不能证明桌面任务已停止。',
         'inputSchema': {'type': 'object', 'properties': {'cursor': {'type': 'string'}}, 'additionalProperties': False},
         'annotations': {'readOnlyHint': True, 'openWorldHint': False},
         '_meta': {'ui': {'visibility': ['app', 'model']}}},
        {'name': 'tasks.select', 'title': '保存全局续接目标',
         'description': '仅保存用户明确勾选的本地对话和范围。低额度时记录目标；不启用监控、不发送消息、不伪造排程成功。',
         'inputSchema': {'type': 'object', 'properties': {'mode': {'type': 'string', 'enum': ['automatic', 'selected']},
             'threadIds': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 200, 'uniqueItems': True},
             'expectedRevision': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'}},
             'required': ['mode', 'threadIds'], 'additionalProperties': False},
         'annotations': {'readOnlyHint': False, 'idempotentHint': True, 'destructiveHint': False, 'openWorldHint': False},
         '_meta': {'ui': {'visibility': ['app', 'model']}}},
        {'name': 'settings.open', 'title': '打开设置弹窗入口',
         'description': '显示客户端内的“打开设置弹窗”按钮。用户点击后请求 ChatGPT 原生弹窗，不启动外部窗口、不修改设置。',
         'inputSchema': {'type': 'object', 'additionalProperties': False},
         'outputSchema': {'type': 'object', 'properties': {'version': {'type': 'string'},
                          'summary': {'type': 'object'}, 'configured': {'type': 'boolean'}},
                          'required': ['version', 'summary', 'configured']},
         'annotations': {'readOnlyHint': True, 'openWorldHint': False},
         '_meta': {'ui': {'resourceUri': LAUNCHER_URI, 'visibility': ['app', 'model']},
                   'openai/outputTemplate': LAUNCHER_URI, 'openai/widgetAccessible': True}}
    ]


def dispatch_raw(method, params, path):
    if method == 'initialize':
        return {'protocolVersion': '2025-11-25',
                'serverInfo': {'name': 'Codex 任务续接设置', 'version': VERSION},
                'capabilities': {'tools': {}, 'resources': {}, 'experimental': {'openai/settings': SETTINGS_CAP},
                                  'extensions': {'openai/settings': SETTINGS_CAP}}}
    # This server implements the initialization-based 2025 protocol. Reject a
    # modern discovery probe so clients fall back to initialize. Advertising
    # 2026 discovery without its result envelopes prevents native startup.
    if method == 'ping':
        return {}
    if method == 'tools/list':
        return {'tools': tools()}
    if method == 'resources/list':
        return {'resources': [{'uri': uri, 'name': filename,
                               'mimeType': 'text/html;profile=mcp-app'} for uri, filename in UI_FILES.items()]}
    if method == 'resources/read':
        uri = params.get('uri')
        filename = UI_FILES.get(uri) if isinstance(uri, str) else None
        # Old pinned entries may retain a previous build's resource URI. Serve
        # current content without accepting arbitrary paths or external URIs.
        if filename is None and isinstance(uri, str):
            previous = re.fullmatch(r'ui://task-resume/(settings|launcher)-[0-9a-f]{16}-(?:zh-CN|en)\.html', uri)
            if previous:
                filename = previous.group(1)+'.html'
        if filename is None:
            raise ValueError('Resource not found')
        return {'contents': [{'uri': uri, 'mimeType': 'text/html;profile=mcp-app',
            'text': i18n.render(filename, editor_uri=EDITOR_URI),
            '_meta': {'ui': {'prefersBorder': filename != 'settings.html',
                            'csp': {'connectDomains': [], 'resourceDomains': []}},
                      'openai/ui': {'availableDisplayModes': ['inline', 'fullscreen'],
                                    'preferredDisplayMode': 'inline'},
                      'openai/widgetDescription': 'Codex 任务续接的客户端内设置表单。',
                      'openai/widgetPrefersBorder': filename != 'settings.html',
                      'openai/widgetCSP': {'connect_domains': [], 'resource_domains': [],
                                           'redirect_domains': ['https://github.com']}}}]}
    if method == 'tools/call':
        name = params.get('name')
        args = params.get('arguments', {})
        try:
            if not isinstance(args, dict):
                raise ValueError('参数格式不正确')
            if name == 'settings.read' and not args:
                result = read_settings(path)
            elif name in {'settings.editor', 'settings.manage'} and not args:
                result = {'values': preferences.values(path), 'configured': path.exists(),
                          'version': VERSION}
            elif name == 'settings.open' and not args:
                current = preferences.values(path)
                result = {'version': VERSION, 'configured': path.exists(),
                          'summary': {k: current[k] for k in ['threshold', 'delayMinutes', 'monitoringEnabled']}}
            elif name == 'settings.update' and set(args) == {'set'}:
                result = {'values': preferences.update(path, args['set'])}
            elif name == 'quota.read' and not args:
                result = local_catalog.read_quota(path)
            elif name == 'account.rebind' and set(args) == {'confirmed'}:
                result = account_binding.rebind(path, args['confirmed'])
            elif name == 'tasks.list' and not set(args)-{'cursor'}:
                if 'cursor' in args and not isinstance(args['cursor'], str):
                    raise ValueError('分页参数无效')
                result = local_catalog.list_threads(path, args.get('cursor'))
            elif name == 'tasks.select' and set(args) in ({'mode', 'threadIds'}, {'mode', 'threadIds', 'expectedRevision'}):
                if 'expectedRevision' in args and not isinstance(args['expectedRevision'], str):
                    raise ValueError('续接范围已在其他窗口更改，请刷新后核对并重新保存。')
                result = local_catalog.update_selection(path, args['mode'], args['threadIds'],
                                                        expected_revision=args.get('expectedRevision'))
            else:
                raise ValueError('不支持的工具或参数')
            _, saved_state = preferences.effective(path)
            configured = bool(saved_state and saved_state.get('accountId') and saved_state.get('controllerId'))
            if 'configured' in result:
                result['configured'] = configured
            return {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}],
                    'structuredContent': result,
                    '_meta': {'skillhub/setup': {'configured': configured, 'hookTrust': 'not_checked'}}}
        except (ValueError, OSError, KeyError, TypeError) as error:
            return {'isError': True, 'content': [{'type': 'text', 'text': str(error)}]}
    if method in {'resources/list', 'resources/templates/list', 'prompts/list'}:
        key = {'resources/list': 'resources', 'resources/templates/list': 'resourceTemplates',
               'prompts/list': 'prompts'}[method]
        return {key: []}
    raise ValueError('Method not found')


def dispatch(method, params, path):
    result = dispatch_raw(method, params, path)
    lang = i18n.language()
    if method in {'initialize', 'tools/list'}:
        result = i18n.metadata(result, lang)
    if method == 'tools/call':
        result.setdefault('_meta', {})['task-resume/locale'] = lang
        if result.get('isError'):
            for item in result.get('content', []):
                if item.get('type') == 'text':
                    item['text'] = i18n.text(item['text'], lang)
        elif params.get('name') == 'settings.read':
            data = result['structuredContent']
            for key in ['schema', 'layout']:
                data[key] = i18n.metadata(data[key], lang)
            result['content'][0]['text'] = json.dumps(data, ensure_ascii=False)
    return result


def main(start_monitor=True):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path)
    args = parser.parse_args()
    path = (args.state or core.data_dir()/'state.json').resolve()
    worker = monitor.Worker(path) if start_monitor else None
    if worker:
        worker.start()
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                continue
            if 'id' not in request:
                continue
            result = dispatch(request.get('method'), request.get('params', {}), path)
            response = {'jsonrpc': '2.0', 'id': request['id'], 'result': result}
        except Exception as error:
            response = {'jsonrpc': '2.0', 'id': request.get('id') if isinstance(request, dict) else None,
                        'error': {'code': -32601 if str(error) == 'Method not found' else -32602,
                                  'message': str(error)}}
        print(json.dumps(response, ensure_ascii=False, allow_nan=False), flush=True)
    if worker:
        worker.close()


if __name__ == '__main__':
    sys.stdin.reconfigure(encoding='utf-8')
    sys.stdout.reconfigure(encoding='utf-8')
    main()
