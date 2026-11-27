import unittest
from unittest.mock import Mock, patch
from pathlib import Path
from backend.app.drama3_segmentation import segment_drama3_text, DRAMA3_MAX_TEXT_BYTES
from backend.app.drama3_local import synthesize


class DramaSegmentationTests(unittest.TestCase):
    def test_long_multilingual_text_preserved(self):
        for text in ('这是一个很长的句子' * 160, 'Hello world. ' * 160,
                     '第一段。\n\n第二段包含数字123，和English。' * 50):
            chunks, _, _ = segment_drama3_text(text, agent_enabled=False)
            self.assertEqual(''.join(chunks), text)
            self.assertTrue(all(c.strip() and len(c.encode('utf-8')) <= DRAMA3_MAX_TEXT_BYTES for c in chunks))

    def test_agent_used_and_bad_output_falls_back(self):
        text = '第一个案例。' * 40
        agent = Mock(return_value='[{"includes_sentences":[999]}]')
        chunks, source, _ = segment_drama3_text(text, agent_enabled=True, agent_call=agent)
        self.assertTrue(agent.called)
        self.assertIn('UTF-8', agent.call_args.kwargs['system_prompt'])
        self.assertEqual(source, 'python_fallback')
        self.assertEqual(''.join(chunks), text)
        self.assertTrue(all(len(c.encode('utf-8')) <= 300 for c in chunks))

    def test_oversized_direct_call_never_starts_model(self):
        with patch('backend.app.drama3_local.subprocess.run') as run:
            with self.assertRaises(ValueError):
                synthesize('字' * 101, Path('unused.wav'), Path('unused-ref.wav'), 'reference')
            run.assert_not_called()

    def test_reedit_preserves_logical_sentence_mapping(self):
        from backend.app.tts_editor import _build_regeneration_plan
        text = '这是很长的一句。' * 50
        chunks, positions, _ = _build_regeneration_plan({7: text, 9: '短句。'}, 'drama3')
        self.assertEqual(''.join(chunks[i] for i in positions[7]), text)
        self.assertEqual(''.join(chunks[i] for i in positions[9]), '短句。')
        self.assertTrue(all(len(c.encode('utf-8')) <= 300 for c in chunks))
