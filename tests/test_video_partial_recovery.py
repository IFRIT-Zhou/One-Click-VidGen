import copy
import unittest
from unittest.mock import Mock, patch
from backend.app.video_agents import design_core_images
from backend.app.video_plan import plan_storyboard, planning_fingerprint
from backend.app.video_planning_recovery import sync_planning_edits


class PartialRecoveryTests(unittest.TestCase):
    def test_valid_neighbors_survive_invalid_middle_and_retry(self):
        rows = [{'id': i, 'visual_description': '画面', 'visual_design': {}} for i in ('a','b','c')]
        rows[1]['visual_design'] = {'candidates': {}}
        ask = Mock(return_value={'shots': rows})
        with self.assertRaises(ValueError) as caught:
            design_core_images({}, [], [{'id': i} for i in ('a','b','c')], [], ask=ask)
        self.assertEqual([r['id'] for r in caught.exception.accepted_rows], ['a','c'])
        self.assertEqual(ask.call_count, 2)

    def test_retry_network_failure_keeps_valid_rows(self):
        ask = Mock(side_effect=[{'shots': [{'id':'a','visual_description':'画面'},
            {'id':'b','visual_description':''}]}, RuntimeError('timeout')])
        with self.assertRaises(ValueError) as caught:
            design_core_images({}, [], [{'id':'a'},{'id':'b'}], [], ask=ask)
        self.assertEqual([r['id'] for r in caught.exception.accepted_rows], ['a'])

    def test_partial_core_is_checkpointed_and_resume_only_requests_missing(self):
        scenes = [dict(slide_id=f's{i}',text='文字',start=i*3,end=i*3+3) for i in range(3)]
        shots = [dict(id=key,kind='static',slide_ids=[f's{i}'],intent='目的') for i,key in enumerate(('a','b','c'))]
        state = dict(fingerprint=planning_fingerprint(scenes,'','','',[],{}),context={},shots=shots)
        failure = ValueError('镜头 b 归属冲突')
        failure.accepted_rows = [dict(id=i,visual_description='画面',visual_design={}) for i in ('a','c')]
        snapshots=[]
        with patch('backend.app.video_agents.design_core_images',side_effect=failure):
            with self.assertRaisesRegex(ValueError,'第 02 镜'):
                plan_storyboard(scenes,'','','',[],lambda _:None,resume_state=state,save_state=snapshots.append)
        self.assertEqual(snapshots[-1]['completed']['core'], ['a','c'])
        spy=Mock(side_effect=ValueError('stop'))
        with patch('backend.app.video_agents.design_core_images',spy):
            with self.assertRaises(ValueError):
                plan_storyboard(scenes,'','','',[],lambda _:None,resume_state=snapshots[-1])
        self.assertEqual([s['id'] for s in spy.call_args.args[2]], ['b'])

    def test_local_edit_preserves_neighbors_and_validates_edited_shot(self):
        shots=[dict(id=i,slide_ids=[i],image_prompt='old',kind='video') for i in ('a','b')]
        record=dict(shots=copy.deepcopy(shots), planning_state=dict(shots=shots,completed={p:['a'] for p in ('core','motion','image','video')}))
        record['shots'][1]['image_prompt']='new'
        with patch('backend.app.video_agents.audit_storyboard',return_value=[]) as audit:
            self.assertTrue(sync_planning_edits(record))
        self.assertEqual(audit.call_args.args[0][0]['id'],'b')
        self.assertEqual(record['planning_state']['completed']['core'],['a','b'])
        self.assertEqual(record['planning_state']['shots'][1]['image_prompt'],'new')

    def test_dispute_does_not_block_next_batch_and_resume_has_feedback(self):
        scenes = [dict(slide_id=k,text='原文',start=i*3,end=i*3+3) for i,k in enumerate('abcd')]
        shots = [dict(id=k,kind='static',slide_ids=[k],intent='目的') for k in 'abcd']
        state = dict(fingerprint=planning_fingerprint(scenes,'','','',[],{}),context={},shots=shots)
        error = ValueError('镜头 b 归属争议')
        error.disputes = {'b':str(error)}
        row = lambda k: dict(id=k, visual_description='山谷')
        error.accepted_rows = [row('a'),row('c')]
        saved=[]
        with patch('backend.app.video_agents.design_core_images',side_effect=[error,[row('d')]]), \
             patch('backend.app.video_agents.write_image_prompts',side_effect=lambda c,s,b,r,**kw:
                   [dict(id=x['id'],image_prompt='山谷') for x in b]):
            with self.assertRaisesRegex(ValueError,'第 02 镜'):
                plan_storyboard(scenes,'','','',[],lambda _:None,resume_state=state,save_state=saved.append)
        self.assertEqual(saved[-1]['completed']['image'], ['a','c','d'])
        spy=Mock(side_effect=ValueError('stop'))
        with patch('backend.app.video_agents.design_core_images',spy), self.assertRaises(ValueError):
            plan_storyboard(scenes,'','','',[],lambda _:None,resume_state=saved[-1])
        remaining=spy.call_args.args[2]
        self.assertEqual([s['id'] for s in remaining],['b'])
        self.assertEqual(remaining[0]['prior_planning_issue'],str(error))

if __name__=='__main__': unittest.main()
