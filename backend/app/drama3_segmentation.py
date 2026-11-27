"""Reuse OCV's semantic grouping, with an independent Drama 3 text budget.

UTF-8 bytes are a conservative input-size guard, NOT Drama 3 tokenizer counts.
Do not import IndexTTS model weights or its tokenizer to split Drama text.
"""
from .tts_segmentation import segment_indextts25_text

DRAMA3_MAX_TEXT_BYTES = 300


def segment_drama3_text(text, *, agent_enabled=None, **kwargs):
    return segment_indextts25_text(
        text, max_tokens=DRAMA3_MAX_TEXT_BYTES,
        token_count=lambda value: len(value.encode('utf-8')),
        agent_enabled=agent_enabled, unit_label='UTF-8 字节（非模型 token）',
        **kwargs,
    )
