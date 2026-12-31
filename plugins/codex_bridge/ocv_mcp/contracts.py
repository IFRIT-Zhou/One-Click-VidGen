"""Bind only allowlisted operations to the running application's contracts."""
import copy
import re

from .catalog import OPERATIONS

# These are SDK tools, not native operation names. Tested against server.TOOLS.
MCP_TOOL_NAMES = frozenset(('ocv_guide', 'ocv_connection', 'ocv_start_app', 'ocv_open_settings', 'ocv_upload_preflight',
    'ocv_operations', 'ocv_describe', 'ocv_read', 'ocv_prepare', 'ocv_commit',
    'ocv_receipt', 'ocv_discard', 'ocv_result', 'ocv_preview_asset'))
SETTINGS_SERVICES = ('language', 'images', 'video', 'tts')
OPERATION_NAMES = frozenset(op.name for op in OPERATIONS)


class OperationError(ValueError):
    def __init__(self, operation, code, message, next_action, tool=None):
        self.detail = {'code': code, 'operation': operation, 'message': message,
                       'next_action': next_action}
        if tool:
            self.detail['tool'] = tool
        super().__init__(f'{code}: {message} {next_action}')


def check_operation_name(operation):
    if operation in MCP_TOOL_NAMES:
        raise OperationError(operation, 'STANDALONE_MCP_TOOL',
            f'{operation} 是独立 MCP 工具，不是 operation。',
            f'请直接调用 {operation}，参数以客户端的工具 inputSchema 为准；'
            '不要通过 ocv_describe、ocv_read 或 ocv_prepare 包装调用。', tool=operation)
    if operation not in OPERATION_NAMES:
        raise OperationError(operation, 'UNKNOWN_OPERATION', f'未知 operation：{operation}。',
            '请调用 ocv_operations 查找当前可用操作，再用 ocv_describe 获取契约；不要猜测名称。')


def is_credential_field(key):
    normalized = re.sub(r'[^a-z]', '', key.lower())
    return normalized in {'token', 'secret', 'authorization', 'cookie', 'cookies'} or normalized.endswith(
        ('apikey', 'apikeys', 'password', 'clientsecret', 'privatekey', 'accesstoken',
         'refreshtoken', 'sessiontoken', 'apitoken'))


def resolve(value, document, stack=()):
    if isinstance(value, list):
        return [resolve(v, document, stack) for v in value]
    if not isinstance(value, dict):
        return value
    if '$ref' in value:
        ref = value['$ref']
        if not ref.startswith('#/') or ref in stack or len(stack) > 24:
            raise ValueError('Unsupported recursive or external OpenAPI reference')
        target = document
        for part in ref[2:].split('/'):
            target = target[part.replace('~1', '/').replace('~0', '~')]
        return {**resolve(target, document, stack + (ref,)),
                **resolve({k: v for k, v in value.items() if k != '$ref'}, document, stack)}
    return {k: resolve(v, document, stack) for k, v in value.items()}


def object_schema(properties=None, required=None):
    return {'type': 'object', 'properties': properties or {},
            'required': required or [], 'additionalProperties': False}


REALITA_MEDIA = ('image_id', 'audio_id', 'confirm_rights', 'size_id', 'start_ms', 'duration_ms', 'auto_split')


def _realita_contract(op, properties, required):
    """Do not give an older studio an approval intended for a selected time range."""
    if '{key}' in op.path:
        key = properties.get('path', {}).get('properties', {}).get('key')
        if not key or key.get('type') != 'string' or 'path' not in required:
            return False
        key.update(pattern='^[a-f0-9]{32}$', description='任务的完整 id，不能只用页面显示的末 8 位。')
    if op.name == 'ocv_realita_upload':
        return 'local_path' in required
    if op.name not in ('ocv_realita_create', 'ocv_realita_preflight'):
        return True
    body = properties.get('body', {})
    fields = body.get('properties', {})
    create = op.name == 'ocv_realita_create'
    names = set(REALITA_MEDIA)
    if create:
        names.update(('exclusive_gpu', 'prompt', 'system_prompt', 'seed_locked', 'seed'))
    if 'body' not in required or not names <= fields.keys():
        return False
    if not {'image_id', 'audio_id'} <= set(body.get('required', [])):
        return False
    if (not isinstance(fields['size_id'].get('default'), str)
            or fields['start_ms'].get('default') != 0
            or fields['auto_split'].get('default') is not True):
        return False
    for field in ('confirm_rights', 'exclusive_gpu') if create else ('confirm_rights',):
        if fields[field].get('type') != 'boolean':
            return False
        fields[field]['const'] = True
        if field not in body.setdefault('required', []):
            body['required'].append(field)
    fields['size_id']['description'] = '从 options.sizes（高清 4+2）或 single_sizes（四步单采）取 id，也可用 custom_720x1280 等自定义成片尺寸。'
    fields['auto_split']['description'] = ('默认 true：超过 60 秒自动分段；false：高清按 options.max_continuous_ms，'
                                           '单采按 max_single_continuous_ms（缺省沿用高清），单位毫秒。')
    fields['duration_ms']['description'] = '毫秒；不填表示从 start_ms 到原声末尾。试镜 4 秒填 4000。'
    if create:
        fields['system_prompt']['description'] = '默认跟随原图。固定景别传 options.prompt_presets 中对应的完整文本，不是键名。自定义可留空，至少填写 prompt 或 system_prompt。'
    return True


def bind(document):
    bound, unavailable = {}, []
    for op in OPERATIONS:
        route = document.get('paths', {}).get(op.path, {})
        spec = route.get(op.method.lower())
        if spec is None:
            unavailable.append(op.name)
            continue
        properties, required = {}, []
        for location in ('path', 'query'):
            fields, needed = {}, []
            for raw in route.get('parameters', []) + spec.get('parameters', []):
                param = resolve(raw, document)
                if param.get('in') != location:
                    continue
                fields[param['name']] = param.get('schema', {})
                if param.get('required'):
                    needed.append(param['name'])
            if fields:
                properties[location] = object_schema(fields, needed)
                if needed:
                    required.append(location)
        body = resolve(spec.get('requestBody', {}), document)
        content = body.get('content', {})
        if op.transfer == 'upload':
            form = copy.deepcopy(content.get('multipart/form-data', {}).get('schema', {}))
            if op.name == 'ocv_agent_video_create' and 'reference_audio' in form.get('properties', {}):
                audio = form['properties'].pop('reference_audio')
                if ('reference_audio' in form.get('required', []) or
                        not any(s.get('format') == 'binary' for s in audio.get('anyOf', [audio]))):
                    unavailable.append(op.name)
                    continue
                properties['audio_path'] = {'type': 'string', 'minLength': 1,
                    'description': ('与 local_path 同级，限已授权绝对路径或本人 ocv://assets/、ocv://imports/ URI。'
                                    '本地 Tela 对口型 1–14 秒，省略 form.duration。'
                                    + ('集群 H3 仅在明确模式可用且允许上传时填写：lip 原声口型，rhythm 仅节奏。'
                                       if 'cloud_h3' in form['properties'].get('backend', {}).get('enum', []) else ''))}
            binary = [k for k, v in form.get('properties', {}).items() if v.get('format') == 'binary']
            if binary != ['file']:
                unavailable.append(op.name)
                continue
            form['properties'].pop('file')
            form['required'] = [k for k in form.get('required', []) if k != 'file']
            if form['properties']:
                form['additionalProperties'] = False
                properties['form'] = form
                if form['required']:
                    required.append('form')
            properties['local_path'] = {'type': 'string', 'minLength': 1,
                                        'description': 'OCV 所在电脑上、授权上传目录中的文件绝对路径；'
                                                       '或本人在 AI 助手里选择的 ocv://imports/ 引用、之前通过 MCP 下载得到的素材 uri（ocv://assets/<asset_id>，只限本人）。'}
            required.append('local_path')
        elif content:
            if 'application/json' not in content:
                unavailable.append(op.name)
                continue
            properties['body'] = copy.deepcopy(content['application/json'].get('schema', {}))
            # Prevent unnoticed misspelled fields at the top level. Nested maps
            # remain maps (e.g. indexed subtitle overrides).
            if properties['body'].get('type') == 'object' and 'properties' in properties['body']:
                properties['body']['additionalProperties'] = False
            if body.get('required'):
                required.append('body')
            props = properties['body'].get('properties', {})
            if op.name == 'ocv_bridge_draft_save':
                parameters = props.get('parameters', {})
                if not parameters.get('properties') or parameters.get('additionalProperties') is not False:
                    # A new adapter against an old server must not approve a
                    # write under the old opaque/free-form draft contract.
                    unavailable.append(op.name)
                    continue
            for key in list(props):
                if is_credential_field(key):
                    props.pop(key)
            if op.access != 'read' and 'expected_revision' in props:
                props['expected_revision'] = {'type': 'integer', 'minimum': 0}
                properties['body'].setdefault('required', []).append('expected_revision')
            if op.name == 'ocv_tts_resegment' and 'sync_text' in props:
                props['sync_text'] = {'type': 'boolean', 'const': True}
                properties['body'].setdefault('required', []).append('sync_text')
            if op.name == 'ocv_video_vibe_cloud_continue_review':
                needed_fields={'confirm_model','additional_model_calls','expected_model_calls','expected_model_limit','request_id'}
                if not needed_fields <= props.keys():
                    unavailable.append(op.name)
                    continue
                props['confirm_model']={'type':'boolean','const':True}
                needed=properties['body'].setdefault('required',[])
                needed.extend(key for key in sorted(needed_fields) if key not in needed)
            if op.name == 'ocv_video_vibe_cloud_continue_steps':
                needed_fields={'confirm_model','additional_model_calls','expected_model_calls','expected_model_limit',
                    'request_id','confirm_remaining_images','expected_image_requests','expected_image_limit'}
                if not needed_fields <= props.keys():
                    # Never silently degrade an explicit checkpoint/image
                    # permission contract against an older running backend.
                    unavailable.append(op.name)
                    continue
                props['confirm_model']={'type':'boolean','const':True}
                for name in ('expected_image_requests','expected_image_limit'):
                    props[name]={'allOf':[copy.deepcopy(props[name]),{'type':'integer','minimum':0}],
                        'description':'从本次 latest 的图片用量/原授权填写；即使禁止新增图也绑定原记录，不接受空值。'}
                needed=properties['body'].setdefault('required',[])
                needed.extend(key for key in sorted(needed_fields) if key not in needed)
            if op.name == 'ocv_video_vibe_cloud_create':
                # Consent must bind a concrete per-shot budget, not a mutable
                # UI default. A client talking to an incomplete old contract
                # must not approve a possibly billed request.
                if not {'confirm_cloud', 'max_image_requests'} <= props.keys():
                    unavailable.append(op.name)
                    continue
                budget_variants=props['max_image_requests'].get('anyOf',[props['max_image_requests']])
                if not any(v.get('type')=='integer' and v.get('minimum',1)<=0 for v in budget_variants):
                    unavailable.append(op.name)
                    continue
                props['confirm_cloud'] = {'type': 'boolean', 'const': True}
                template_mode = props.get('template_mode', {})
                layered = template_mode.get('type') == 'string' and 'layered' in template_mode.get('enum', [])
                if 'advanced_subject_separation' in props:
                    # Keep the live field/default, but expose the backend's
                    # cross-field rule before commit rather than at HTTP 422.
                    properties['body'].setdefault('allOf', []).append({
                        'if': {'properties': {'template_mode': {'const': 'layered'}}, 'required': ['template_mode']},
                        'else': {'properties': {'advanced_subject_separation': {'const': False}}},
                    })
                if layered:
                    # Intersect with the live limit; never manufacture image
                    # authority absent from this application's own contract.
                    native_budget = copy.deepcopy(props['max_image_requests'])
                    props['max_image_requests'] = {
                        'allOf': [native_budget, {'type': 'integer', 'enum': [0, 1]}],
                        'description': '必须显式填写：layered 原图分层为0或1（最多一次背景提取，沿用本项目图像模型）；semantic/shotcraft必须为0。不会静默改写预算。'}
                    properties['body'].setdefault('allOf', []).append({
                        'if': {'properties': {'template_mode': {'const': 'layered'}}, 'required': ['template_mode']},
                        'then': {'properties': {'max_image_requests': {'enum': [0, 1]}}},
                        'else': {'properties': {'max_image_requests': {'const': 0}}},
                    })
                else:
                    props['max_image_requests'] = {
                        'type': 'integer', 'const': 0,
                        'description': '当前服务未开放原图分层，代码动效必须显式填0；不自动抠图、不调用图像模型。'}
                if template_mode.get('type') == 'string' and 'shotcraft' in template_mode.get('enum', []):
                    # New MCP preparations select verified templates; the
                    # backend keeps its semantic default for older clients.
                    template_mode['default'] = 'shotcraft'
                    template_mode['description'] = (
                        '新计划默认 shotcraft：专用 API 选择已验证镜头模板，按原图风格编排并在本机渲染；'
                        'semantic 使用旧代码动效。' +
                        (('layered 为原图分层：默认稳定保留主体于底板；仅显式 advanced_subject_separation=true 才启用独立主体分离，可用本地 RMBG。背景编辑沿用项目图像模型；检查预览后再采用。'
                          if 'advanced_subject_separation' in props else
                          'layered 为旧版原图分层：本地 RMBG 提取主体、沿用项目图像模型提取背景；当前服务未提供主体策略开关。') if layered else '') +
                        '无需 GPT 会员；均只生成预览，不自动采用。')
                needed = properties['body'].setdefault('required', [])
                needed.extend(k for k in ('confirm_cloud', 'max_image_requests') if k not in needed)
        if op.name.startswith('ocv_realita_') and not _realita_contract(op, properties, required):
            unavailable.append(op.name)
            continue
        for placeholder in re.findall(r'{(\w+)}', op.path):
            if placeholder not in properties.get('path', {}).get('properties', {}):
                raise ValueError(f'Missing path contract: {op.name}/{placeholder}')
        bound[op.name] = (op, object_schema(properties, required))
    if 'ocv_realita_create' in bound and not all('ocv_realita_' + action in bound
            for action in ('options', 'inputs', 'preflight', 'status', 'file', 'cancel')):
        del bound['ocv_realita_create']
        unavailable.append('ocv_realita_create')
    return bound, unavailable
