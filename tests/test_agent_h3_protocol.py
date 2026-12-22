"""Standalone H3 v1: independent scripted cloud responses; never contact a provider."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from agent_h3_fixtures import AUDIO, IMAGE, PROMPT, mock_caps, mock_job, mock_quote
from backend.app import agent_h3_protocol as h3
from backend.app import h3_prompt_agent as pe

CLIENT = 'ocv-h3-offline-1'


def plan(mode='lip', *, caps=None, **params):
    default = dict(mode=mode, width=936, height=1664, audio_samples=0 if mode == 'image' else 435840,
                   prompt=PROMPT, seed=42, duration=None if mode == 'lip' else 9.08)
    return h3.plan(h3.capabilities(mock_caps() if caps is None else caps), **{**default, **params})


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan()
        self.spec = h3.spec_for(self.plan, IMAGE, AUDIO)
        self.quote = mock_quote(self.spec)
        self.checked = h3.check_quote(self.quote, self.spec, self.plan)

    def test_no_implicit_audio_inference(self):
        old = mock_caps()
        old.pop('protocol')
        for change in (old, {'enabled': False}, {'node_ready': False}, {'accepting_jobs': False},
                       {'protocol': 'ocv-h3/0'}, {'engine': 'comfyui'}, {'recipe': '6+3'},
                       {'unit': 'CNY'}, {'test_mode': True}, {'audio_supported': False},
                       {'modes': ['reference_audio_v1', 'image']}, {'fps': 25}, {'frame_remainder': 6},
                       {'duration_policy': 'server'}, {'workflow_revision': ''}, {'resolutions': []}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                plan(caps=change if change is old else dict(mock_caps(), **change))
        self.assertEqual(plan('image', caps=dict(mock_caps(), audio_supported=False))['mode'], 'image')

    def test_modes_are_distinct_and_six_sections_are_reusable(self):
        with patch('backend.app.h3_prompt_agent.generate_gemini_text', side_effect=AssertionError):
            for mode in ('image', 'rhythm', 'lip'):
                p = plan(mode)
                self.assertEqual(p['prompt'], plan(mode, prompt=p['prompt'])['prompt'])
                self.assertEqual('<Audio 1>' in p['prompt'], mode != 'image')
                self.assertEqual('continuously lip-sync' in p['prompt'], mode == 'lip')
                self.assertEqual('mouth movement of the visible speaker' in p['prompt'], mode == 'lip')
                spec = h3.spec_for(p, IMAGE, AUDIO if mode != 'image' else '')
                self.assertEqual('reference_audio_asset_id' in spec, mode != 'image')
                self.assertIs(spec['reference_audio_lipsync'], mode == 'lip')
                self.assertEqual(h3.check_quote(mock_quote(spec), spec, p)['points'], '0.64')
            for mode, prompt in [('lip', '随意转身'), ('image', '<Audio 1>' + PROMPT),
                                 ('rhythm', '<Audio 2>' + PROMPT), ('rhythm', self.plan['prompt']),
                                 ('lip', plan('rhythm')['prompt'])]:
                with self.assertRaises(ValueError):
                    plan(mode, prompt=prompt)

    def test_rhythm_upgrades_old_directions_without_losing_scene_text_or_actions(self):
        raw = PROMPT.replace('A small yellow paper boat floats in a shallow stream.',
                             'An illustrated teacher. <Audio 1> is only a timing guide.').replace(
                                 'The camera stays still.', 'Keep the badge 讲师 fixed. Blink once on the beat.')
        old = pe._insert_in_section(pe._validate(raw, 10), 'detailed_description', pe._LEGACY_TIMING_DIRECTION)
        with patch.object(pe, 'generate_gemini_text', side_effect=AssertionError):
            updated = plan('rhythm', prompt=old)['prompt']
            self.assertEqual(updated, plan('rhythm', prompt=updated)['prompt'])
        for rule in (pe._AUDIO_TIMING_DIRECTION, pe._SUBTITLE_POLICY, 'Keep the badge 讲师 fixed.',
                     'Blink once on the beat.', '<Audio 1> is only a timing guide.'):
            self.assertEqual(updated.count(rule), 1)
        self.assertNotIn(pe._LEGACY_TIMING_DIRECTION, updated)
        self.assertNotIn('visible speaker', updated)
        self.assertIn('caption-free', updated)
        self.assertNotIn('caption-free', self.plan['prompt'])
        self.assertNotIn('caption-free', plan('image')['prompt'])
        with self.assertRaisesRegex(ValueError, '仅节奏'):
            plan('lip', prompt=old)
        with self.assertRaisesRegex(ValueError, '仅节奏'):
            plan('rhythm', prompt=PROMPT.replace('summary:', '<Audio 1> exact spoken script: 早安\nsummary:'))

    def test_rhythm_guards_are_not_substitutes_for_visual_action(self):
        for rule in (pe._LEGACY_TIMING_DIRECTION, pe._AUDIO_TIMING_DIRECTION):
            with self.subTest(rule=rule), self.assertRaises(pe.H3PromptIncomplete):
                plan('rhythm', prompt='detailed_description: [Shot 1] [00:00-00:10] ' + rule)

    def test_dimensions_seed_and_audio_ownership_constraints(self):
        for kwargs in (dict(seed=-1), dict(seed=True), dict(seed=2**32), dict(width=1665),
                       dict(height=999), dict(duration=0), dict(duration=float('nan')),
                       dict(mode='image', audio_samples=42), dict(mode='rhythm', duration=None),
                       dict(mode='rhythm', duration=5), dict(mode='lip', audio_samples=0),
                       dict(mode='lip', duration=9), dict(mode='lip', duration=10),
                       dict(audio_samples=672001), dict(mode='other')):
            with self.subTest(params=kwargs), self.assertRaises(ValueError):
                plan(**kwargs)
        for p, image, audio in ((self.plan, IMAGE, IMAGE), (self.plan, 'https://example.org', AUDIO),
                                (self.plan, IMAGE, ''), (plan('image'), IMAGE, AUDIO)):
            with self.assertRaises(ValueError):
                h3.spec_for(p, image, audio)

    def test_timing_and_billing_are_separate(self):
        self.assertEqual((self.plan['duration_seconds'], self.plan['num_frames'], self.plan['max_points']),
                         (9.08, 226, '0.64'))
        whole = plan(caps=mock_caps(whole=True))
        self.assertEqual((whole['duration_seconds'], whole['num_frames'], whole['max_points']),
                         (10, 243, '0.70'))
        longest = plan(audio_samples=14*48000)
        self.assertEqual((longest['num_frames'], longest['max_points']), (345, '1.06'))
        for whole_only in (False, True):
            with self.assertRaisesRegex(ValueError, 'duration=2'):
                plan(audio_samples=67200, caps=mock_caps(whole=whole_only))
        short = plan(audio_samples=67200, duration=2)
        self.assertEqual((short['num_frames'], short['max_points']), (56, '0.14'))

    def test_unpriced_preview_never_implies_free_service(self):
        p = plan(caps=mock_caps(priced=False))
        self.assertIsNone(p['max_points'])
        self.assertEqual(h3.check_quote(self.quote, self.spec, p)['points'], '0.64')
        with self.assertRaises(ValueError):
            h3.check_quote(mock_quote(self.spec, points='0'), self.spec, p)

    def test_quote_binds_spec_and_both_assets(self):
        alias = deepcopy(self.quote)
        alias['normalized_spec'] = alias.pop('spec')
        self.assertEqual(h3.check_quote(alias, self.spec, self.plan), self.checked)
        for key, bad in (('reference_audio_lipsync', 1), ('reference_audio_lipsync', False),
                         ('duration_seconds', 9.09), ('num_frames', 243), ('width', 720), ('height', 1280),
                         ('fps', 60), ('seed', 5), ('prompt', 'unauthorized prompt'), ('engine', 'comfyui'),
                         ('recipe', '6+3'), ('workflow_revision', 'v2'), ('protocol', None),
                         ('reference_audio_asset_id', IMAGE), ('reference_image_asset_id', AUDIO)):
            changed = deepcopy(self.quote)
            changed['spec'][key] = bad
            with self.subTest(field=key), self.assertRaises(ValueError):
                h3.check_quote(changed, self.spec, self.plan)
        p = plan('image')
        spec = h3.spec_for(p, IMAGE)
        q = mock_quote(spec)
        del q['spec']['reference_audio_lipsync']
        with self.assertRaises(ValueError):
            h3.check_quote(q, spec, p)

    def test_quote_cannot_drift_or_downgrade_units(self):
        for change in ({'credits': '0.65'}, {'credits_total': '0'}, {'credits': 'NaN'},
                       {'available_credits': '0.6399'}, {'available_credits': None},
                       {'expires_at': '2020-01-01T10:10:10+00:00'}, {'expires_at': float('nan')},
                       {'expires_at': '2099-11-12T13:14:15'}, {'expires_at': None},
                       {'quote_id': 'anything'}, {'unit': 'USD'}, {'test_mode': True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                h3.check_quote(dict(self.quote, **change), self.spec, self.plan)
        for field, value in (('additional_seconds_rate', '0.10'), ('version', 'v2'),
                             ('duration_seconds', 9), ('credits_per_yuan', '0.5'), ('rounding', 'floor'),
                             ('currency', 'USD'), ('first_10_seconds_rate', '0.070001')):
            changed = deepcopy(self.quote)
            for tariff in (changed['spec']['_billing'], changed['pricing']):
                tariff[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                h3.check_quote(changed, self.spec, self.plan)
        with self.assertRaises(ValueError):
            h3.check_quote(self.quote, self.spec, dict(self.plan, max_points='0.63'))

    def check(self, job):
        return h3.check_job(job, CLIENT, self.spec, job_id='h3job_' + 'd'*32,
                            plan=self.plan, quote=self.checked)

    def test_authoritative_result_requires_same_order_and_raw_output(self):
        original = mock_job(self.quote, CLIENT, status='succeeded')
        checked = self.check(original)
        self.assertEqual(checked['sha256'], 'f' * 64)
        self.assertEqual(h3.billing(checked), h3.billing(original))
        for parent, field, value in (('', 'job_id', 'h3job_' + 'e'*32), ('', 'client_job_id', 'other'),
                                     ('', 'quote_id', 'h3quote_' + 'e'*32), ('', 'result', None),
                                     ('', 'status', 'expired'), ('result', 'num_frames', 218),
                                     ('result', 'engine', 'comfyui'), ('result', 'reference_audio_lipsync', False),
                                     ('result', 'sha256', 'untrusted'), ('spec', 'seed', 20)):
            edited = deepcopy(original)
            (edited[parent] if parent else edited)[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.check(edited)

    def test_progress_and_billing_are_not_inferred_or_echoed(self):
        for state, financial in (('running','reserved'), ('queued','reserved'), ('cancelling','reserved'),
                                 ('cancelled','released'), ('failed','released'), ('succeeded','settled')):
            job = mock_job(self.quote, CLIENT, status=state)
            job.update(message='secret', result_url='secret')
            checked = self.check(job)
            self.assertIsNone(checked['progress'])
            self.assertNotIn('secret', str(checked))
            self.assertEqual(h3.billing(job)['status'], financial)
            job['settlement']['charged'] = '0.70'
            self.assertIsNone(h3.billing(job)['charged'])
            del job['settlement']
            self.assertEqual(h3.billing(job)['status'], 'unknown')
        job = mock_job(self.quote, CLIENT, status='running')
        self.assertEqual(self.check(dict(job, progress=.65))['progress'], 65)
        self.assertIsNone(self.check(dict(job, progress=250))['progress'])
