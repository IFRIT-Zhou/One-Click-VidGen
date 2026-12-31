"""Exercise the font library across the project, preview and renderer boundaries."""
import io
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException, UploadFile
from PIL import ImageFont

from backend.app import subtitle_fonts as fonts, subtitle_layout as layout, subtitle_preview as preview
import module5_video_render as render


class ImportedFontRenderTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(fonts, 'FONT_DIR', self.root / 'workspace' / '.subtitle-fonts'))
        for module in (fonts, preview):
            stack.enter_context(patch.object(module, 'require_user', return_value={'id': 7}))
        self.data = ImageFont.load_default().font_bytes
        self.item = self.upload()
        self.request = {'font_owner': 7, 'subtitle_layouts': {'landscape': {'font': self.item['font']}}}

    def upload(self):
        return fonts.upload_font(None, UploadFile(io.BytesIO(self.data), filename='demo.ttf'))

    def test_job_uses_library_face_and_embeds_only_when_requested(self):
        srt = self.root / 'test.srt'
        srt.write_text('1\n00:00:00,000 --> 00:00:01,000\nHello\n', encoding='utf-8')
        env = layout.presentation_env(self.request, user_id=7)
        with patch.dict(os.environ, env):
            p = layout.from_env()
            command = render.build_subtitle_burn_command(
                self.root / 'raw.mp4', srt, self.root / 'test.mp4', use_nvenc=False, ffmpeg=Path('ffmpeg'))
        self.assertNotIn(str(self.root), env['OCV_PRESENTATION_JSON'])
        vf = command[command.index('-vf') + 1]
        self.assertIn('fontsdir=', vf)
        self.assertIn(layout.font_file(p).parent.name, vf)
        ass = (self.root / 'test.layout.ass').read_text(encoding='utf-8-sig')
        self.assertIn(',' + self.item['family'] + ',', ass)
        page = layout.apply_html('<head></head>', p)
        self.assertNotIn('data:font/', page)
        embedded = layout.apply_html(page, p, embed_font=True)
        self.assertEqual(embedded.count('@font-face'), 1)
        self.assertIn('data:font/', embedded)

    def test_request_cannot_choose_font_owner(self):
        with patch.dict(os.environ, layout.presentation_env(self.request, user_id=8)):
            with self.assertRaises(ValueError):
                layout.font_file(layout.from_env())

    def test_missing_font_preview_and_recovery(self):
        fonts.delete_font(None, self.item['font'])
        with self.assertRaises(HTTPException) as error:
            preview.preview(preview.PreviewRequest(**self.request), None)
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn('重新导入', error.exception.detail)
        self.assertEqual(self.upload()['font'], self.item['font'])
        self.assertTrue(layout.font_file(layout.normalize(self.request, user_id=7)).is_file())

    @unittest.skipUnless(os.getenv('OCV_RENDER_SMOKE') == '1', 'needs FFmpeg and portable Chromium')
    def test_both_preview_engines_render_the_custom_font(self):
        options = dict(video_render_variant='subtitles', text='Hello 123 字幕示例')
        for engine, label in [('ffmpeg', 'FFmpeg'), ('hyperframes', 'Chromium')]:
            with self.subTest(engine=engine), patch.dict(os.environ, VIDEO_RENDER_ENGINE=engine):
                custom = preview.preview(preview.PreviewRequest(**options, **self.request), None)
                default = preview.preview(preview.PreviewRequest(**options), None)
                self.assertIn(label, custom['engine'])
                self.assertIn(label, default['engine'])
                self.assertNotEqual(custom['image'], default['image'])
