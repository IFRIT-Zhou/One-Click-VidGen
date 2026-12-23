"""Per-task image channel selection; credentials stay in the Cloud API."""
from typing import Literal

ImageMethod = Literal['running', 'apizn']
# Keep legacy pixel choices readable in inactive settings on RH and personal profiles.
# For active APIZN requests the narrower canvas map below is authoritative.
ImageSize = Literal[
    '1280x720', '720x1280', '864x1152', '1152x576',
    '1024x1024', '1536x1024', '1024x1536',
    '2048x1152', '1152x2048', '2560x1440', '1440x2560',
    '3072x1728', '3840x2160', '2048x2048', '2880x2880',
    '1536x2048', '1920x2560', '2304x3072',
]
APIZN_SIZES = {
    '16:9': '1280x720', '9:16': '720x1280', '1:1': '1024x1024', '3:2': '1536x1024',
    '2:3': '1024x1536', '3:4': '864x1152', '2:1': '1152x576',
}
DEFAULT_IMAGE_SIZE = APIZN_SIZES['16:9']
REGULAR_SIZES = tuple(APIZN_SIZES.values())
ICAN_RETIRED = 'ICAN 号池已停用，请手动选择稳定版、智纽或个人 API；未自动换渠道。'


def apizn_canvas(ratio=None, size=None, resolution=None):
    if resolution not in (None, '', '1k'):
        raise ValueError('智纽号池仅支持原生 1K；如需更高分辨率，请另选渠道。')
    if not ratio and size:
        ratio = next((r for r, s in APIZN_SIZES.items() if s == size), None)
    ratio = ratio or '16:9'
    expected = APIZN_SIZES.get(ratio)
    if not expected or size not in (None, expected):
        raise ValueError('智纽号池不支持此画幅与尺寸组合，请确认 1K 画布；未自动调整。')
    return ratio, expected


def image_provider(method: str = 'running') -> str:
    if method == 'ican':
        raise ValueError(ICAN_RETIRED)
    if method not in ('running', 'apizn'):
        raise ValueError('图片生成渠道必须是 running 或 apizn')
    return 'apizn' if method == 'apizn' else 'runninghub'


def configure_channel(config: dict, method: str = 'running', size: str | None = None) -> dict:
    provider = image_provider(method)
    result = {**config, 'method': method}
    if provider == 'apizn':
        ratio, size = apizn_canvas(config.get('ratio'), size, config.get('resolution'))
        base = config['cloud_base_url'].rstrip('/')
        result.update(
            resolution='1k', model='gpt-image-2.5', size=size, ratio=ratio,
            upload_url=base + '/image-pool/media/upload?provider=apizn',
            account_url=base + '/image-pool/account-status?provider=apizn',
            account_label='智纽 · GPT Image 2.5 · 1K',
        )
    return result


def generation_payload(payload: dict, config: dict) -> dict:
    if config.get('cloud_pool') != '1':
        return payload
    method = config.get('method', 'running')
    result = {**payload, 'method': method, 'provider': image_provider(method)}
    if method == 'apizn':
        _, size = apizn_canvas(config.get('ratio'), config.get('size'), config.get('resolution'))
        result.pop('aspectRatio', None)
        result.pop('resolution', None)
        result.update(model='gpt-image-2.5', size=size)
    return result
