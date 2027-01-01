"""Offline compatibility between OCV's task routes and the R4 language pool."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from backend.app import gemini_client as llm, language_routing as routing, video_agents


def response(status=200, data=None):
    result = requests.Response()
    result.status_code = status
    result.json = Mock(return_value=data if data is not None else {
        'choices': [{'message': {'content': 'OK'}, 'finish_reason': 'stop'}]})
    return result


class ModelPoolClientTests(unittest.TestCase):
    def test_request_specific_refusals_do_not_suggest_waiting_for_the_pool(self):
        for finish, expected in [('length', '长度限制'), ('content_filter', '审核')]:
            error = llm._pool_request_error(response(422, {
                'code': 'MODEL_REQUEST_REJECTED', 'details': {'finish_reason': finish}}))
            self.assertIn(expected, str(error))
            self.assertFalse(error.outcome_unknown)
            self.assertNotIn('服务暂忙', str(error))

    def setUp(self):
        self.cloud = Mock()
        self.cloud.image_pool_runtime.return_value = {
            'base_url': 'https://cloud.invalid', 'access_token': 'session-test'}
        self.cloud.model_pool_status.return_value = {'code': 0, 'data': {
            'provider': 'deepseek', 'resolved_model': 'deepseek-flash', 'model': 'auto'}}
        for context in (patch.object(routing, 'cloud_client_for', return_value=self.cloud),
                        patch.dict(os.environ, {'GEMINI_RETRY_COUNT': '5'}, clear=True),
                        patch.object(llm.requests, 'post', return_value=response())):
            context.start()
            self.addCleanup(context.stop)
        self.post = llm.requests.post

    def test_dynamic_agents_share_only_this_scopes_hint_and_send_auto(self):
        shot = dict(id='a', kind='video', duration=4, visual_description='纸船',
                    motion_plan={'version': 2}, reference_ids=[])
        with routing.project_language_scope(1, {'language_route': 'cloud'}):
            self.cloud.model_pool_status.assert_not_called()
            for agent, marker in [(video_agents.direct_motion, '逐阶段自查'),
                                  (video_agents.write_video_prompts, '本批全部为 version=2')]:
                ask = Mock(side_effect=RuntimeError('stop at prompt'))
                with self.assertRaisesRegex(RuntimeError, 'stop at prompt'):
                    agent({}, [shot], [], ask=ask)
                self.assertIn(marker, ask.call_args.args[0])
            self.cloud.model_pool_status.assert_called_once_with(timeout=(3, 5))
            llm.generate_gemini_text(system_prompt='system', user_prompt='user')
            self.assertEqual(self.post.call_args.kwargs['json']['model'], 'auto')
        self.assertFalse(routing.pool_planner_model())
        self.cloud.model_pool_status.return_value = {'data': {'models': ['deepseek-flash']}}
        with routing.project_language_scope(2, {'language_route': 'cloud'}):
            self.assertFalse(video_agents._deepseek_planner())

    def test_missing_or_inconsistent_markers_keep_existing_planner_without_switching_route(self):
        for status in (None, {}, {'data': {'provider': 'deepseek'}},
                       {'data': {'provider': 'rh', 'resolved_model': 'deepseek-flash'}},
                       {'code': 1, 'data': {'provider': 'deepseek', 'resolved_model': 'deepseek-flash'}},
                       RuntimeError('status endpoint unavailable')):
            self.cloud.model_pool_status.side_effect = [status]
            self.cloud.model_pool_status.reset_mock()
            with self.subTest(status=status), routing.project_language_scope(1, {'language_route': 'cloud'}):
                self.assertFalse(video_agents._deepseek_planner())
                self.assertFalse(video_agents._deepseek_planner())
                self.assertEqual(llm.language_model(), 'auto')
                self.cloud.model_pool_status.assert_called_once()

    def test_pool_protocol_distinct_requests_and_no_json_object_for_poster_arrays(self):
        with routing.project_language_scope(1, {'use_cloud_image_pool': True}):
            for root in ('array', 'object'):
                llm.generate_gemini_text(system_prompt='s', user_prompt='u',
                                         response_mime_type='application/json', json_root=root)
        first, second = self.post.call_args_list
        self.assertNotIn('response_format', first.kwargs['json'].get('extra_body', {}))
        self.assertEqual(second.kwargs['json']['extra_body']['response_format'], {'type': 'json_object'})
        for call in (first, second):
            headers = call.kwargs['headers']
            self.assertEqual(headers['X-OCV-Model-Error-Protocol'], '2')
            self.assertEqual(headers['Idempotency-Key'], headers['X-Request-ID'])
            self.assertFalse(call.kwargs['allow_redirects'])
        self.assertNotEqual(first.kwargs['headers']['Idempotency-Key'], second.kwargs['headers']['Idempotency-Key'])
        self.cloud.model_pool_status.assert_not_called()

    def test_personal_auto_stays_personal(self):
        with patch.dict(os.environ, {'LANGUAGE_PROVIDER': 'gemini', 'GEMINI_API_KEY': 'user-test',
                                     'GEMINI_API_BASE': 'https://personal.invalid/v1', 'GEMINI_MODEL': 'auto'}):
            with routing.project_language_scope(1, {'language_route': 'personal'}):
                self.assertFalse(video_agents._deepseek_planner())
                llm.generate_gemini_text(system_prompt='s', user_prompt='u')
                self.assertEqual(llm._gemini_retry_count(), 5)
        self.assertNotIn('Idempotency-Key', self.post.call_args.kwargs['headers'])
        self.cloud.model_pool_status.assert_not_called()

    def test_story_topic_split_and_fine_timeline_request_arrays_not_objects(self):
        from backend.app import pipeline, semantic_timeline
        scenes = [dict(slide_id=str(i), start=i, end=i + 1, text_content='纸船漂浮。') for i in range(2)]
        parts = [dict(start_index=i, end_index=i) for i in (1, 2)]
        fine = [dict(visual_summary='水上的纸船') for _ in scenes]
        self.post.side_effect = [response(200, {'choices': [{'message': {'content': json.dumps(rows)}}]})
                                 for rows in (parts, fine)]
        with routing.project_language_scope(1, {'language_route': 'cloud'}), tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(pipeline.split_scenes_by_topic_with_llm(scenes, 5), [[scenes[0]], [scenes[1]]])
            with patch.object(semantic_timeline, 'VISUAL_DIR', Path(tmp)):
                (Path(tmp) / 'scene_timeline.json').write_text(json.dumps(scenes), encoding='utf-8')
                result = json.loads(semantic_timeline.generate_fine_grained_timeline().read_text(encoding='utf-8'))
            self.assertEqual(result[0]['visual_summary'], '水上的纸船')
        self.assertEqual(self.post.call_count, 2)
        for call in self.post.call_args_list:
            payload = call.kwargs['json']
            self.assertNotIn('response_format', payload.get('extra_body', {}))
            self.assertNotIn('response_format', payload)
            self.assertNotIn('JSON 对象', payload['messages'][0]['content'])

    def test_agent0_surfaces_wait_without_personal_key_advice(self):
        from story_agents import create_story_context, AgentPlanningFatalError
        self.post.return_value = response(429, {'code': 'MODEL_UPSTREAM_RATE_LIMITED',
            'details': {'retryable': True, 'retry_after_seconds': 73}})
        with routing.project_language_scope(1, {'language_route': 'cloud'}):
            with self.assertRaisesRegex(AgentPlanningFatalError, '73 秒') as error:
                create_story_context('夜色中，一只小船驶向灯塔。', require_ai_success=True)
        self.assertNotIn('API Key', str(error.exception))
        self.assertEqual(error.exception.__cause__.retry_after_seconds, 73)
        self.post.assert_called_once()

    def test_poster_worker_neither_retries_nor_splits_transport_errors(self):
        import module4_video_render as visual
        groups = [[dict(slide_id=str(i), start=i, end=i+1, text_content='纸船')] for i in range(2)]
        invalid = response()
        invalid.json.side_effect = ValueError('private')
        redirect = response(307)
        redirect.headers['Location'] = 'https://other.invalid'
        with patch.dict(os.environ, {'LANGUAGE_PROVIDER': 'runninghub', 'GEMINI_API_KEY': 'session-test',
                'GEMINI_API_BASE': 'https://cloud.invalid/model-pool/v1', 'GEMINI_MODEL': 'auto',
                'GEMINI_FALLBACK_MODELS': 'personal', 'REQUIRE_AI_AGENT_SUCCESS': '1'}):
            length = {'code': 'MODEL_REQUEST_REJECTED', 'details': {'finish_reason': 'length'}}
            for outcome in (requests.Timeout('private'), response(502, {'message': 'private'}),
                            response(422, {}), response(422, {**length, 'code': 'MODEL_OUTCOME_UNKNOWN'}),
                            response(422, {**length, 'details': {'finish_reason': 'content_filter'}}),
                            response(422, {**length, 'details': {'finish_reason': 'length', 'outcome_unknown': True}}),
                            response(422, {**length, 'details': {'finish_reason': 'length', 'outcome_unknown': None}}),
                            response(429, length), response(402, length), response(503, length),
                            response(409, {'code': 'MODEL_OUTCOME_UNKNOWN'}), invalid, redirect,
                            response(200, {'choices': []}), response(200, {'choices': [{'message': {}}]})):
                self.post.reset_mock()
                self.post.side_effect = [outcome]
                with self.subTest(outcome=outcome), self.assertRaises(llm.ModelPoolRequestError) as caught:
                    visual._plan_mapping_groups_resilient(groups, 's', '批次', {})
                self.assertNotIn('private', str(caught.exception))
                self.post.assert_called_once()

    def test_agent2_length_refusal_replans_only_smaller_fixed_groups(self):
        import module4_video_render as visual
        scenes = [dict(slide_id=f"s{i}", start=i * 4, end=i * 4 + 4, text_content="纸船")
                  for i in range(24)]
        groups = [scenes[i:i + 2] for i in range(0, len(scenes), 2)]
        ids = [[s['slide_id'] for s in g] for g in groups]
        calls = []

        def answer(url, **kwargs):
            messages = kwargs['json']['messages']
            self.assertIn('保留上下文', messages[0]['content'])
            requested = json.loads(messages[-1]['content'])['required_groups']
            calls.append(requested)
            cap = 3 if requested[0] in ids[:6] else 2
            if len(requested) > cap:
                return response(422, {'code': 'MODEL_REQUEST_REJECTED', 'details': {'finish_reason': 'length'}})
            rows = [{'includes_slides': item, 'image_prompt': '水面漂浮的纸船'} for item in requested]
            return response(200, {'choices': [{'message': {'content': json.dumps(rows)}}]})

        self.post.side_effect = answer
        with routing.project_language_scope(1, {'language_route': 'cloud'}), \
             patch.dict(os.environ, {'VISUAL_PROMPT_BATCH_SCENES': '12', 'REQUIRE_AI_AGENT_SUCCESS': '1'}), \
             patch.object(visual, '_visual_groups', return_value=groups), \
             patch.object(visual, 'story_context_for_prompt', return_value={'theme': '保留上下文'}), \
             patch.object(visual, '_repeated_visual_anchor_runs', return_value=[]):
            result = visual.build_macro_mapping(scenes)
        self.assertEqual(calls, [ids[:6], ids[:3], ids[3:6], ids[6:9], ids[6:7], ids[7:9], ids[9:11], ids[11:]])
        self.assertEqual([x['includes_slides'] for x in result], ids)

    def test_agent2_refused_single_group_stops_even_when_local_fallback_allowed(self):
        import module4_video_render as visual
        self.post.return_value = response(422, {
            'code': 'MODEL_REQUEST_REJECTED', 'details': {'finish_reason': 'length'}})
        scenes = [dict(slide_id='s1', start=0, end=4, text_content='纸船')]
        with routing.project_language_scope(1, {'language_route': 'cloud'}), \
             self.assertRaisesRegex(llm.ModelPoolOutputLimit, '单个镜头组'):
            visual._plan_mapping_groups_resilient([scenes], 's', '批次', {})
        self.post.assert_called_once()

    def test_h3_unknown_is_not_retried_as_malformed_conversion(self):
        from backend.app.h3_prompt_agent import convert_for_h3
        error = response(409, {'code': 'MODEL_OUTCOME_UNKNOWN', 'details': {'outcome_unknown': True}})
        error.headers['Retry-After'] = '41'
        self.post.return_value = error
        with routing.project_language_scope(1, {'language_route': 'cloud'}):
            with self.assertRaisesRegex(llm.ModelPoolRequestError, '不要重复提交') as caught:
                convert_for_h3({'video_prompt': 'A paper boat floats on water.'}, 5)
        self.assertTrue(caught.exception.outcome_unknown)
        self.assertEqual(caught.exception.retry_after_seconds, 41)
        self.post.assert_called_once()
        self.cloud.model_pool_status.assert_not_called()

    def test_optional_split_agents_keep_legal_partitions_without_second_post(self):
        from backend.app.video_group_repair import repair_groups
        from backend.app.video_split_agent import plan_split_groups
        from test_video_duration_limits import group, scenes_for
        scenes = scenes_for([9, 8])
        shots = [group('parent', ['s0', 's1'])]
        context = {'final_narration_script': '两句', 'dynamic_max_shot_duration': 14}
        ask = Mock(side_effect=llm.ModelPoolRequestError())
        for plan in (lambda: repair_groups(context, scenes, shots, ask, enforce_opening=False),
                     lambda: plan_split_groups(context, scenes, shots, ask, 14)[0]):
            ask.reset_mock()
            result = plan()
            ask.assert_called_once()
            self.assertEqual([r['slide_ids'] for r in result], [['s0'], ['s1']])
