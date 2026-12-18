import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


path = Path(__file__).resolve().parents[1] / 'deploy/h3-node/ocv_tela832.py'
spec = importlib.util.spec_from_file_location('ocv_tela832', path)
tela = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tela)


class Tela832Tests(unittest.TestCase):
    def test_always_two_pass_and_full_reference(self):
        for w, h, first, final in (
            (1664, 936, '832x480', '1664x960'),
            (936, 1664, '480x832', '960x1664'),
            (1536, 864, '768x448', '1536x896'),
            (1280, 720, '640x384', '1280x768'),
            (512, 512, '256x256', '512x512'),
            (640, 384, '320x192', '640x384'),
        ):
            with self.subTest(width=w, height=h):
                args = tela.render_command(Path('tmp'), w, h, 345, 123, None)
                self.assertEqual(args[args.index('--size') + 1], first)
                self.assertEqual(args.count('--ref'), 1)
                self.assertTrue(args[args.index('--ref') + 1].endswith('ref.png:' + final))
                self.assertIn(tela.UPSCALER + ':4+2:size=' + final, args)
                self.assertEqual(args[args.index('--spark-topk') + 1], '0.2')
                self.assertEqual(args[args.index('--frames') + 1], '345')

    def test_cancel_reaps_process(self):
        process = Mock()
        process.poll.return_value = None
        with patch.object(tela.subprocess, 'Popen') as popen:
            popen.return_value.__enter__.return_value = process
            with self.assertRaises(InterruptedError):
                tela.run_checked(['tela'], {}, Mock(side_effect=[None, InterruptedError]), 10)
            process.kill.assert_called_once()
            process.wait.assert_called_once()

    def test_narration_and_failure_no_retry(self):
        job = 'h3job_' + 'e' * 32
        with tempfile.TemporaryDirectory() as tmp, patch.object(tela, 'ROOT', Path(tmp)):
            image = Path(tmp) / 'input' / (job + '.png')
            image.parent.mkdir()
            image.touch()
            calls = []

            def run(cmd, env, interrupt, timeout):
                calls.append(cmd)
                if 'render' in cmd:
                    self.assertEqual(cmd.count('--ref'), 2)
                    self.assertIn(str(image.with_suffix('.wav')), cmd)
                    self.assertEqual(Path(cmd[cmd.index('--prompt')+1][1:]).read_text(), '@not-a-path')
                    raise RuntimeError('render failed')

            args = (job, '@not-a-path', 1664, 936, 56, 0, True, Mock())
            with patch.object(tela, 'run_checked', run):
                with self.assertRaises(FileNotFoundError):
                    tela.render(*args)
                self.assertFalse(calls)
                image.with_suffix('.wav').touch()
                with self.assertRaisesRegex(RuntimeError, 'render failed'):
                    tela.render(*args)
            self.assertEqual(len(calls), 2)
            self.assertEqual(list((Path(tmp)/'output/jobs').iterdir()), [])
