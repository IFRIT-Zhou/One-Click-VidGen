"""OpenAI-compatible synchronous images, without asynchronous provider endpoints."""
import base64
import io
import json
import mimetypes
import re
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

import requests
from PIL import Image
from . import image_request_control as image_control


def render(macro, config, session, output):
    refs = [Path(p) for p in macro.get('reference_image_paths', []) if str(p).strip()]
    if refs and config.get('reference_images') is False:
        raise RuntimeError('所选同步图像接口未启用参考图能力')
    if len(refs) > 4 or any(not p.is_file() for p in refs):
        raise RuntimeError('参考图数量超过4张或文件缺失，未提交生成')
    payload = dict(config.get('request_parameters') or {})
    for reserved in ('image', 'image[]', 'api_key', 'headers', 'stream'):
        if reserved in payload:
            raise RuntimeError('额外参数包含不允许覆盖的图片、密钥或流式设置，未提交生成')
    payload.update(model=config['model'], prompt=macro['image_prompt'], n=1,
                   size=config.get('size') or 'auto')
    for key in ('quality', 'response_format'):
        if config.get(key):
            payload[key] = config[key]
    url = config['reference_endpoint' if refs else 'endpoint']
    if urlsplit(url).scheme not in ('http', 'https'):
        raise RuntimeError('同步图像接口缺少有效提交路径，未提交生成')
    headers = {'Authorization': 'Bearer ' + config['api_key']}
    try:
        with ExitStack() as stack:
            if refs:
                files = [('image[]' if len(refs) > 1 else 'image',
                          (p.name, stack.enter_context(p.open('rb')), mimetypes.guess_type(p.name)[0] or 'application/octet-stream'))
                         for p in refs]
                fields = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list, bool)) else str(v)
                          for k, v in payload.items()}
                response = image_control.request(lambda: session.post(
                    url, headers=headers, data=fields, files=files,
                    timeout=(30, config.get('timeout_seconds') or 600), allow_redirects=False))
            else:
                response = image_control.request(lambda: session.post(
                    url, headers=headers, json=payload,
                    timeout=(30, config.get('timeout_seconds') or 600), allow_redirects=False))
    except requests.RequestException as exc:
        raise RuntimeError('同步图像请求连接中断或超时，服务端可能已生成；请核查账单后手动重试，未自动重复提交') from exc
    context = f'生成接口 HTTP {response.status_code}'
    for key in ('x-request-id', 'request-id', 'x-trace-id'):
        value = response.headers.get(key)
        if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', value) and value != config['api_key']:
            context += f'，请求编号 {value}'
            break
    if not response.ok or 300 <= response.status_code < 400:
        hints = {400: '请求参数或模型不支持', 401: 'API Key 无效', 403: '账号权限不足',
                 404: '接口路径或模型不存在，请检查协议及路径', 429: '请求过快或额度不足'}
        raise RuntimeError(f'{context}：{hints.get(response.status_code, "服务商响应异常，请核查后重试")}；未自动重复提交')
    stage = '响应不是有效 JSON'
    try:
        result = response.json()
        stage = '响应未提供可用图片（需要 data[0].b64_json 或 url）'
        item = result['data'][0]
        if not isinstance(item, dict):
            raise ValueError('invalid image item')
        if item.get('b64_json'):
            stage = '返回的图片 Base64 无法解码'
            content = base64.b64decode(item['b64_json'], validate=True)
        elif item.get('url'):
            stage = '返回的图片链接无效'
            location = item['url']
            if not isinstance(location, str):
                raise ValueError('invalid url type')
            parsed = urlsplit(location)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError('无效图片 URL')
            # Never forward the API credential to an image storage host.
            stage = '从返回的链接下载图片失败'
            image_response = image_control.request(lambda: session.get(location, timeout=(30, 120)))
            if isinstance(image_response.status_code, int):
                context += f'，图片下载 HTTP {image_response.status_code}'
            image_response.raise_for_status()
            content = image_response.content
        else:
            raise ValueError('没有图片')
        stage = '图片数据无法解码或转换'
        with Image.open(io.BytesIO(content)) as image:
            image.load()
            buffer = io.BytesIO()
            image.convert('RGB').save(buffer, 'JPEG', quality=95)
        temporary = output.with_suffix(output.suffix + '.tmp')
        image_control.check()
        stage = '图片已收到，但本地保存失败，请检查磁盘空间和写入权限'
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(buffer.getvalue())
        temporary.replace(output)
    except (KeyError, IndexError, TypeError, ValueError, OSError, requests.RequestException, Image.DecompressionBombError) as exc:
        raise RuntimeError(f'{stage}（{context}；{type(exc).__name__}）；未自动重新生成') from None
    return output
