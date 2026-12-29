"""Offline contract tests. Never launch a GPU, WSL or a cloud request."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app import realita_c as c


def trace(frames):
    chunks = (frames - 5) // 17 + 1
    t = (chunks - 1) * 5 + 2
    windows = {107: 1, 124: 2, 481: 6, 1450: 17}[frames]
    ticks = round(frames * 40 / 24)
    return '\n'.join([
        'schedule source=explicit --knots steps=6 shift=12/3 s0=first',
        'audio_refs count=1 mode=forced ref_t=1',
        *([] if windows == 1 else [f'window_step phase=joint step={i}/4 windows={windows}' for i in range(1,5)]),
        f'latent_upscaler src=576x768 dst=1056x1408 t={t} ms=100',
        f'native_handoff low_windows={windows} high_t={t} audio_t={ticks} history=continuous',
        'audio_refs count=1 mode=forced ref_t=1',
        f'stream_source locked_ticks={ticks} omit_extra_reference_rows=2',
        'stream_buffers pinned=1024 device=4096 prefetch=100',
        *(f'native_chunk {i}/{chunks}' for i in range(1, chunks + 1)),
        f'native_stream mode=fp8 chunks={chunks} denoise={chunks*2} commits={chunks-1} ms=1',
        'clip i=1/1 guide=none out=raw.mp4 hit=0'
    ])


class RealitaCTests(unittest.TestCase):
    def test_canvas_controls_both_passes_reference_progress_and_audit(self):
        expected = {
            'portrait_hd': (576, 768, 1056, 1408), 'portrait_lite': (384, 512, 768, 1024),
            'landscape_hd': (1024, 576, 1536, 864), 'landscape_lite': (512, 288, 1024, 576),
            'vertical_hd': (576, 1024, 864, 1536), 'vertical_lite': (288, 512, 576, 1024),
        }
        self.assertEqual(set(c.media.CANVASES), set(expected))
        for key, (bw, bh, w, h) in expected.items():
            with self.subTest(key=key):
                size = c.media.canvas(key)
                self.assertTrue(all(n > 0 and n % 32 == 0 for n in (bw, bh, w, h)))
                self.assertEqual(bw * h, bh * w)
                self.assertLess(bw, w)
                self.assertEqual(size.public()['ratio'], {'portrait': '3:4', 'landscape': '16:9',
                                                         'vertical': '9:16'}[key.split('_')[0]])
                cmd = c.command(*c.components(), 481, size=size)
                self.assertEqual(cmd[cmd.index('--ref')+1], f'ref.png:{w}x{h}')
                self.assertEqual(cmd[cmd.index('--size')+1], f'{bw}x{bh}')
                self.assertTrue(cmd[cmd.index('--latent-upscaler')+1].endswith(f':4+2:size={w}x{h}'))
                step = f'src={bw}x{bh} dst={w}x{h}'
                log = trace(481).replace('src=576x768 dst=1056x1408', step)
                c._audit(log, 481, size=size)
                with self.assertRaisesRegex(ValueError, '记录不完整'):
                    c._audit(log.replace(step, 'src=32x32 dst=32x32'), 481, size=size)
                self.assertIn(f'{w} × {h}', c._progress(f'latent_upscaler {step}', size=size)[0])

    def test_duration_and_ledger(self):
        for count in (107, 124, 481, 1450):
            log = trace(count)
            c._audit(log, count)
            for text in ('native_chunk 2/', 'mode=fp8', 'history=continuous', 'out=raw.mp4', 'prefetch=100'):
                with self.assertRaises(ValueError):
                    c._audit(log.replace(text, 'bad'), count)
        for count in (0, 22, 108, 1440, 1467):
            with self.assertRaises(ValueError):
                c.command(Path('a'), Path('b'), count)

    def test_engine_is_not_the_lip_sync_profile(self):
        engine, weight = c.components()
        self.assertNotEqual(engine, c.ROOT / 'runtime/tela/bin/tela.exe')
        cmd = c.command(engine, weight, 1450)
        for flag, arg in {'--checkpoint':str(weight), '--audio':'voice.wav','--size':'576x768',
                          '--frames':'1450','--window-frames':'107','--window-overlap':'22',
                          '--ref':'ref.png:1056x1408', '--prompt':'@prompt.txt'}.items():
            self.assertEqual(cmd[cmd.index(flag)+1], arg)
        self.assertEqual(cmd.count('--ref'), 1)
        self.assertIn(':0.65:fold', cmd[cmd.index('--lora')+1])
        self.assertIn('4+2:size=1056x1408', cmd[cmd.index('--latent-upscaler')+1])
        with self.assertRaises(ValueError):
            c.tela.layout(1056,1408,60)
        with patch.dict(os.environ, {'SystemRoot':'system', 'SECRET_TEST':'not inherited'}):
            env = c._env(engine, Path('work'))
        self.assertNotIn('SECRET_TEST', env)
        self.assertEqual(env['OCV_H3_LAB_STREAM'],'fp8')
        self.assertEqual(env['OCV_H3_LAB_PREFETCH'],'1')

    def test_lease_recall_reaps_before_return(self):
        proc = Mock()
        proc.poll.return_value = None
        gate = Mock()
        gate.check_live.side_effect = ValueError('recalled')
        with tempfile.TemporaryDirectory() as temp, patch.object(c.subprocess, 'Popen', return_value=proc), \
                patch.object(c, '_env', return_value={}):
            with self.assertRaisesRegex(ValueError, 'recalled'):
                c._render(*c.components(), Path(temp), 107, gate, lambda: False, Mock(), Mock())
            proc.kill.assert_called_once()
            proc.wait.assert_called_once()
        self.assertEqual(c._progress('native_chunk 2/7 denoise_ms=12')[0], '高清细化 · 第 2/7 块')

    def test_match_rejects_substitution_and_honours_cancel(self):
        import hashlib
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'model'
            path.write_bytes(b'1234')
            pair = (4, hashlib.sha256(b'1234').hexdigest())
            self.assertTrue(c._match(path, pair, True, None))
            path.write_bytes(b'1235')
            self.assertFalse(c._match(path, pair, True, None))
            with self.assertRaises(InterruptedError):
                c._match(path, pair, True, lambda: True)
