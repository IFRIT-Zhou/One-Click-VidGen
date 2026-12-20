import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from backend.app.illustrated_transitions import normalize, xfade, KINDS
from module5_video_render import build_direct_filter_script, require_ffmpeg_binary

class IllustratedTransitionsTests(unittest.TestCase):
    def test_short_segment_only_limits_its_own_entrance(self):
        from module5_video_render import _entrances, build_brush_concat_script
        timeline = [{'start': 0}, {'start': 2}, {'start': 2.5}]
        self.assertEqual(_entrances(timeline, 5, 30, .8), [0, 14/30, .8, 0])
        script, _ = build_direct_filter_script(timeline, 5, fps=30, fade_duration=.8, transition='dissolve')
        self.assertIn('duration=0.466667:offset=2.000000', script)
        self.assertIn('duration=0.800000:offset=2.500000', script)
        _, _, plan = build_brush_concat_script(timeline, 5, fps=30, fade_seconds=.8, geometry='')
        self.assertAlmostEqual(dict(plan)['i001'], 1/30)
        self.assertAlmostEqual(dict(plan)['i002'], 1.7)

    def test_short_mask_sequence_finishes_on_destination(self):
        from PIL import Image
        from backend.app.illustrated_transitions import write_masks
        with tempfile.TemporaryDirectory() as d:
            for kind in ('pencil', 'brush', 'layered'):
                write_masks(kind, d, 96, 64, 3)
                with Image.open(Path(d)/'m002.png') as frame:
                    self.assertEqual(frame.getextrema(), (255,255))

    def test_default_none_preserves_durations(self):
        with patch.dict(os.environ,{'OCV_IMAGE_TRANSITION':'none'}):
            script,label=build_direct_filter_script([{'start':0},{'start':3}],6,fps=30,fade_duration=.8)
        self.assertEqual(label,'out')
        self.assertNotIn('xfade',script)
        self.assertIn('concat=n=2',script)
        self.assertIn('trim=duration=3.000000',script)

    def test_all_effects_compile_in_bundled_ffmpeg(self):
        ffmpeg=require_ffmpeg_binary()
        for kind in sorted(KINDS-{'none','brush','pencil','layered'}):  # masked kinds are tested below
            with self.subTest(kind=kind):
                # Small synthetic inputs, no app service, assets or paid API.
                effect=xfade(kind)
                result=subprocess.run([str(ffmpeg),'-v','error','-f','lavfi','-i','color=red:s=96x64:r=30:d=2',
                    '-f','lavfi','-i','color=blue:s=96x64:r=30:d=2',
                    '-filter_complex',f'[0:v][1:v]xfade={effect}:duration=0.8:offset=0.5[out]',
                    '-map','[out]','-t','2','-f','null','-'],capture_output=True,timeout=20,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))

    def test_brush_mask_endpoints_and_progress(self):
        from backend.app.illustrated_transitions import brush_mask
        self.assertEqual(brush_mask(160, 90, 0).getextrema(), (0, 0))
        self.assertEqual(brush_mask(160, 90, 1).getextrema(), (255, 255))
        covered = [sum(brush_mask(160, 90, p).getdata()) for p in (.2, .4, .6, .8)]
        self.assertEqual(covered, sorted(covered))
        self.assertGreater(covered[1], 0)
        self.assertEqual(brush_mask(90, 160, .97).getextrema()[1], 255)  # portrait map works too
        from backend.app.illustrated_transitions import pencil_mask
        self.assertEqual(pencil_mask(160, 90, 0).getextrema(), (0, 0))
        self.assertEqual(pencil_mask(160, 90, 1).getextrema(), (255, 255))
        steps = [sum(pencil_mask(160, 90, p).getdata()) for p in (.2, .4, .6, .8)]
        self.assertEqual(steps, sorted(steps))

    def test_brush_render_keeps_timing_and_blends(self):
        import module5_video_render as m5
        from PIL import Image
        ffmpeg = require_ffmpeg_binary()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            colors = ['#d23c3c', '#3c64d2', '#3cb45a']
            timeline = []
            for i, color in enumerate(colors):
                # The first poster scales to 1631x918 (SAR 1534896:1534771).
                # The other posters and encoded mask clips use square pixels.
                size = (1672, 941) if i == 0 else (480, 270)
                Image.new('RGB', size, color).save(root / f'p{i}.png', dpi=(96, 96))
                timeline.append({'start': i * 1.5, 'path': str(root / f'p{i}.png')})
            (root / 'audio').mkdir()
            subprocess.run([str(ffmpeg), '-v', 'error', '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-t', '4.5',
                            str(root / 'audio' / 'final_output.wav')], check=True)
            out = root / 'out.mp4'
            env = {'OCV_IMAGE_TRANSITION': 'brush', 'VIDEO_RENDER_GPU_ENCODING': '0', 'VIDEO_RENDER_CROSSFADE_SECONDS': '0.8'}
            with patch.dict(os.environ, env), patch.object(m5, 'AUDIO_DIR', root / 'audio'):
                m5.render_direct_raw_video(out, timeline=timeline, total_duration=4.5)
            from backend.app.pipeline import probe_media_duration
            self.assertAlmostEqual(probe_media_duration(out), 4.5, delta=0.1)
            def pixel(at):
                frame = root / f'f{at}.png'
                subprocess.run([str(ffmpeg), '-v', 'error', '-y', '-ss', str(at), '-i', str(out), '-frames:v', '1', str(frame)], check=True)
                return Image.open(frame).convert('RGB').getpixel((960, 540))
            self.assertGreater(pixel(1.2)[0], 150)   # first picture until its span ends
            self.assertGreater(pixel(2.6)[2], 150)   # second picture after the brush
            self.assertGreater(pixel(4.2)[1], 120)   # third picture at the end

    def test_layered_mask_matches_former_expression(self):
        from backend.app.illustrated_transitions import layered_mask
        mask = layered_mask(400, 300, .25)  # p*2 - index/12: tile 0 at 0.5, tile 5 at 0.0833
        self.assertAlmostEqual(mask.getpixel((10, 10)) / 255, .5, delta=.01)
        self.assertAlmostEqual(mask.getpixel((150, 150)) / 255, .5 - 5/12, delta=.01)
        self.assertEqual(layered_mask(400, 300, 1).getextrema(), (255, 255))

    def test_previews_render_quickly_for_every_kind(self):
        import time
        import module5_video_render as m5
        from PIL import Image
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            Image.new('RGB', (1672, 941), 'red').save(root / 'a.png', dpi=(96, 96))
            Image.new('RGB', (480, 270), 'blue').save(root / 'b.png', dpi=(96, 96))
            for kind in sorted(KINDS):
                with self.subTest(kind=kind):
                    started = time.time()
                    out = m5.render_transition_preview(root / 'a.png', root / 'b.png', kind, root / f'{kind}.mp4')
                    self.assertTrue(out.is_file())
                    self.assertLess(time.time() - started, 20)

    def test_preview_uses_export_fade_length(self):
        import module5_video_render as m5
        from PIL import Image
        from backend.app.pipeline import probe_media_duration
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            Image.new('RGB', (480, 270), 'red').save(root / 'a.png')
            Image.new('RGB', (480, 270), 'blue').save(root / 'b.png')
            with patch.dict(os.environ, {'VIDEO_RENDER_CROSSFADE_SECONDS': '1.5'}):
                self.assertEqual(m5.configured_fade_seconds(), 1.5)
                out = m5.render_transition_preview(root / 'a.png', root / 'b.png', 'dissolve', root / 'p.mp4')
            self.assertAlmostEqual(probe_media_duration(out), 0.7 + 1.5 + 1.1, delta=0.1)
            with patch.dict(os.environ, {'VIDEO_RENDER_CROSSFADE_SECONDS': 'bad'}):
                self.assertEqual(m5.configured_fade_seconds(), 0.8)

    def test_reject_unknown(self):
        with self.assertRaises(ValueError):normalize('untrusted')

if __name__=='__main__':unittest.main()
