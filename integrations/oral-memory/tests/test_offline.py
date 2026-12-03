"""Input-label boundaries, actual crop/mask loops, native memory and pure Python CLI."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from PIL import Image
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from batch_data import public_case, read_cases, split_cases, treatment_metrics
from offline_memory import OfflineMemory
from offline_run import backup, main, read
from vision_loop import run_episode
from agents import retrieval_result, region_result, reasoning_result, visual_result, visual_review_result, guidance_regions, experience_summary_result, audit_result

ROOT = Path(__file__).resolve().parents[3]


def verified_details(refs):
    """Explicit synthetic admission evidence for isolated storage/loop fixtures."""
    return {'passed': True, 'subset_gate': {'passed': True},
            'individual_checks': {r['id'] + '@' + str(r['version']): {'passed': True} for r in refs}}


class ScriptedClient:
    def __init__(self, actions=('crop', 'mask', 'finish')):
        self.actions, self.calls = actions, []

    def complete(self, stage, instruction, payload, images):
        self.calls.append((stage, deepcopy(payload), deepcopy(images)))
        if payload.get('mode') == 'experience_write':
            return {'kind': payload['kind'], 'lesson': '根据当前证据核对历史病例差异，避免直接迁移标签',
                    'conditions': ['可见白色区域且有相关既往史'], 'limitations': ['不能替代未提供的检查'],
                    'evidence_ids': [payload['evidence_catalog'][0]['id']],
                    'problem': '本例可见表征与病因判断之间需要核查',
                    'operation': '核查当前图像证据后形成预测；纠错建议尚待执行',
                    'result': '已完成本例预测；错误病例的纠正方法尚未验证',
                    'source_verification': 'observed' if payload['kind'] == 'success' else 'proposed',
                    'operation_ids': [payload['completed_operations'][0]['id']],
                    'failure_stage': 'none' if payload['kind'] == 'success' else 'reasoning'}
        if payload.get('mode') == 'experience_audit':
            return {'decision': 'approve', 'reason': '经验与来源一致，仍需独立验证',
                    'evidence_ids': payload['candidate']['evidence_ids'],
                    'feedback': [{'case_id': cid, 'verdict': 'not_helpful', 'reason': '未提供适用证据',
                                  'evidence_ids': [payload['evidence_catalog'][0]['id']]}
                                 for cid in payload['actual_memory_ids']]}
        count = (sum(stage_ == 'reasoning' and not p_.get('mode') for stage_, p_, _ in self.calls) - 1
                 if stage == 'reasoning' else payload.get('round', 1) - 1)
        kind = self.actions[min(count, len(self.actions) - 1)]
        if payload.get('mode') == 'visual_contribution':
            prior = {o['finding'] for o in payload['previous_summary']['observations']}
            rows = []
            for region in payload['region_results']:
                indices = []
                for i, o in enumerate(region['analysis']['observations']):
                    if o['finding'] not in prior:
                        indices.append(i)
                        prior.add(o['finding'])
                rows.append({'case_id': region['case_id'], 'has_new_information': bool(indices),
                             'observation_indices': indices, 'reason': '比较原图、区域和上一轮总结确认新增'})
            return {'assessments': rows}
        if payload.get('mode') == 'visual_summary':
            return {'observations': payload['allowed_observations'][-24:],
                    'evidence': ['已核查的可见视觉证据'], 'uncertainties': []}
        if stage == 'visual':
            image_id = images[-1]['id'] if images else 'original-0'
            detail = '细节0' if image_id == 'original-0' else '细节' + image_id
            return {'observations': [{'image_id': 'original-0', 'finding': '乳白色区域', 'box': []},
                                      {'image_id': image_id, 'finding': detail, 'box': [0, 0, 1000, 1000]}],
                    'evidence': ['图片中可见白色区域'], 'uncertainties': []}
        if stage == 'retrieval' and payload.get('task') == 'experience_summary':
            return {'cases': [{'case_id': p['case_id'],
                               'success_experiences': [{'experience_id': e['id'], 'summary': e['lesson'],
                                   'applicability': 'applicable' if payload['current_evidence'] else 'uncertain',
                                   'current_evidence_ids': [payload['current_evidence'][0]['id']] if payload['current_evidence'] else [],
                                   'current_limitations': ['未提供的条件仍未知']}
                                                       for e in p['experiences'] if e['kind'] == 'success'],
                               'failure_experiences': [{'experience_id': e['id'], 'summary': e['lesson'],
                                   'applicability': 'applicable' if payload['current_evidence'] else 'uncertain',
                                   'current_evidence_ids': [payload['current_evidence'][0]['id']] if payload['current_evidence'] else [],
                                   'current_limitations': ['未提供的条件仍未知']}
                                                       for e in p['experiences'] if e['kind'] == 'correction'],
                               'skipped_experiences': []}
                              for p in payload['candidates']]}
        if stage == 'retrieval':
            ids = [m['case_id'] for m in payload['candidates']]
            action = self.actions[min(count, len(self.actions) - 1)] if payload['task'] == 'visual' else 'none'
            if action == 'finish':
                action = 'none'
            plan = {'type': action, 'image_index': 0, 'box': [] if action == 'none' else [250, 250, 750, 750],
                    'reason': '对比历史图，核查当前原图表面细节', 'memory_ids': ids[:1] if action != 'none' else []}
            if payload['task'] == 'visual':
                available = payload.get('guidance_regions', [])
                plan['source_region_index'] = available[0]['region_index'] if action != 'none' and available else None
                return {'action': plan}
            return {'cases': [{'case_id': p['case_id'], 'score': 80, 'source_evidence': p['observations'][:1],
                              'similarities': ['有相近白色表征'], 'differences': ['病程未知'],
                              'applicability': '仅供区域核查参考',
                              'derivation': '有白色表征及既往标签；原始医生推导未知，模型推断需核查当前质地'}
                             for p in payload['candidates']],
                    'action': plan}
        if stage == 'reasoning':
            return {'etiology': '龋性白斑', 'treatment': '漂白',
                    'evidence': [{'statement': '有可见白色区域，病因仍需结合病史', 'source_ids': ['original-0']}],
                    'limitations': [], 'uncertainties': [] if kind == 'finish' else [{'question': '局部表面质地不清', 'kind': 'visual'}],
                    'confidence': 0.9 if kind == 'finish' else 0.5}
        if stage == 'review':
            pending = payload['reasoning']['uncertainties']
            return {'decision': 'visual' if pending else 'approve', 'conflicts': [],
                    'requests': ['核查局部表面质地'] if pending else [], 'reason': '已核查图像、视觉证据及病例适用性',
                    'memory_assessments': [{'case_id': cid, 'verdict': 'not_helpful',
                                            'reason': '本例参考未增加适用证据'}
                                           for cid in payload.get('assessment_case_ids',
                                                                  [p['case_id'] for p in payload['related_cases']])]}
        raise AssertionError('Unexpected stage: ' + stage)


class RegionClient(ScriptedClient):
    """Plan real regions before reasoning, with an explicit diagnostic stopping round."""
    def __init__(self, actions=('crop', 'mask', 'crop'), stop_round=1):
        super().__init__(actions)
        self.stop_round = stop_round

    def complete(self, stage, instruction, payload, images):
        value = super().complete(stage, instruction, payload, images)
        if stage == 'reasoning' and payload.get('mode') != 'experience_write':
            done = sum(stage_ == 'reasoning' and not p_.get('mode') for stage_, p_, _ in self.calls) >= self.stop_round
            value['uncertainties'] = [] if done else [{'question': '核查局部细节', 'kind': 'visual'}]
            value['confidence'] = .9 if done else .5
        return value


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        (self.path / 'pic').mkdir()
        book = Workbook()
        page = book.active
        page.append(['编号', '既往史', '病因（ICDAS分级）', '分布（部位）', '质地', '色调', '均一性', '边界', '治疗方案', None])
        for cid in range(1, 7):
            page.append([cid, '正畸结束后', '龋性白斑', '个别牙', '光滑', '乳白色', '均一', 'DO_NOT_SEND_BORDER', '漂白'])
            im = Image.new('RGB', (80, 60), (30 * cid, 70, 80))
            im.putpixel((40, 30), (255, 255, 255))
            im.save(self.path / 'pic' / f'{cid}.png')
        book.save(self.path / 'label.xlsx')
        self.rows, self.excluded, self.headers = read_cases(self.path / 'label.xlsx', self.path / 'pic')

    def test_exact_two_input_allowlists_and_two_hidden_labels(self):
        case = deepcopy(self.rows[0])
        case['labels'] = {'病因': 'ETIOLOGY_SECRET', '治疗方案': 'TREATMENT_SECRET'}
        for mode, keys in [('history', {'既往史'}), ('clinical', {'既往史', '分布', '质地', '色调', '均一性'})]:
            visible = public_case(case, mode)
            self.assertEqual(set(visible['text']), keys)
            self.assertNotIn('SECRET', json.dumps(visible))
            self.assertNotIn('DO_NOT_SEND_BORDER', json.dumps(visible))
            self.assertEqual(case['labels']['病因'], 'ETIOLOGY_SECRET')

    def test_split_is_stable_and_identical_images_stay_together(self):
        cases = deepcopy(self.rows)
        cases[1]['images'] = cases[0]['images']
        a = split_cases(cases, 42, .3)
        self.assertEqual(a, split_cases(list(reversed(cases)), 42, .3))
        self.assertEqual('1' in a['test'], '2' in a['test'])
        self.assertFalse(set(a['train']) & set(a['test']))

    def empty_memory(self):
        memory = OfflineMemory(self.path / ('empty-' + str(len(list(self.path.glob('empty-*')))) + '.sqlite3'), True)
        self.addCleanup(memory.close)
        return memory

    def test_every_reinspection_keeps_original_and_adds_real_crop_or_mask(self):
        case = public_case(self.rows[0], 'history')
        before = Path(case['images'][0]['path']).read_bytes()
        model = RegionClient(stop_round=2)
        episode = run_episode(case, model, self.seed_library(1), self.path / 'episode')
        self.assertEqual(episode['status'], 'resolved')
        self.assertEqual([v['kind'] for v in episode['views']], ['crop', 'mask'])
        extracts = [(p, images) for stage, p, images in model.calls
                    if stage == 'visual' and p.get('mode') != 'visual_summary']
        self.assertEqual(len(extracts[0][1]), 1)
        for payload, images in extracts[1:]:
            self.assertEqual(len(images), 2)
            self.assertEqual(images[0]['id'], 'original-0')
            self.assertEqual(payload['patient_text'], case['text'])
            self.assertEqual(set(payload['previous_summary']), {'observations', 'evidence', 'uncertainties'})
        with Image.open(episode['views'][0]['path']) as crop:
            self.assertEqual(crop.size, (40, 30))
        with Image.open(episode['views'][1]['path']) as mask:
            self.assertEqual(mask.size, (80, 60))
            self.assertEqual(mask.getpixel((40, 30)), (127, 127, 127))
            self.assertEqual(mask.getpixel((0, 0)), (30, 70, 80))
        self.assertEqual(Path(case['images'][0]['path']).read_bytes(), before)

    def test_labels_cannot_enter_the_loop_even_by_accidental_full_case_call(self):
        case = {**public_case(self.rows[0], 'history'), 'labels': self.rows[0]['labels']}
        with self.assertRaisesRegex(ValueError, 'labels are forbidden'):
            run_episode(case, ScriptedClient(), self.empty_memory(), self.path / 'forbidden')

    def test_hidden_label_cannot_be_smuggled_into_the_text_dictionary(self):
        case = public_case(self.rows[0], 'history')
        case['text']['病因'] = 'hidden cause'
        with self.assertRaisesRegex(ValueError, 'allowlist'):
            run_episode(case, ScriptedClient(), self.empty_memory(), self.path / 'bad-text')

    def test_no_new_evidence_stops_after_two_unproductive_rechecks(self):
        class SameEvidence(RegionClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'visual' and payload.get('mode') != 'visual_summary':
                    value['observations'] = [{'image_id': 'original-0', 'finding': '乳白色区域', 'box': []}]
                return value
        model = SameEvidence(stop_round=8)
        episode = run_episode(public_case(self.rows[0], 'history'), model, self.seed_library(1),
                              self.path / 'stale', max_rounds=8)
        self.assertEqual(episode['status'], 'no_new_evidence')
        self.assertEqual(len(episode['views']), 2)
        self.assertTrue(episode['final']['uncertainties'])
        self.assertTrue(all(not b['review']['assessments'][0]['has_new_information'] for b in episode['visual_reviews']))

    def test_model_failure_does_not_commit_training_labels_or_memory_pointer(self):
        class FailedModel:
            def complete(self, *args):
                raise RuntimeError('synthetic inference failure')
        args = ['--workbook', str(self.path / 'label.xlsx'), '--images', str(self.path / 'pic'),
                '--output', str(self.path / 'failed-run'), '--limit', '1']
        with patch('offline_run.ModelClient', return_value=FailedModel()):
            self.assertEqual(main('train', args), 1)
        self.assertFalse((self.path / 'failed-run/history/memory/current.json').exists())
        self.assertTrue(list((self.path / 'failed-run/history/train').glob('*/failure.json')))

    def test_repeated_region_stops_and_does_not_fake_certainty(self):
        episode = run_episode(public_case(self.rows[0], 'history'), RegionClient(('crop',), stop_round=8),
                              self.seed_library(1), self.path / 'repeat', max_rounds=8)
        self.assertEqual(episode['status'], 'repeated_view')
        self.assertEqual(len(episode['views']), 1)
        self.assertTrue(episode['final']['uncertainties'])

    def test_round_budget_does_not_generate_an_unused_view(self):
        episode = run_episode(public_case(self.rows[0], 'history'), ScriptedClient(), self.empty_memory(),
                              self.path / 'budget', max_rounds=1)
        self.assertEqual(episode['status'], 'round_budget')
        self.assertEqual(episode['views'], [])

    def test_invalid_box_or_invented_memory_is_rejected(self):
        value = ScriptedClient(('crop',)).complete('retrieval', '', {'round': 2, 'task': 'visual', 'candidates': []}, [])
        value['action']['box'] = [-1, 20, 40, 60]
        with self.assertRaises(ValueError):
            region_result(value, [], 1)
        value['action']['box'] = [0, 0, 20, 20]
        value['action']['memory_ids'] = ['invented']
        with self.assertRaises(ValueError):
            region_result(value, [], 1)

    def test_memory_learns_after_episode_excludes_self_and_updates_used_cases(self):
        memory = self.empty_memory()
        first = public_case(self.rows[0], 'history')
        episode = run_episode(first, ScriptedClient(('finish',)), memory, self.path / 'first')
        self.assertEqual(memory.library.db.execute('SELECT COUNT(*) FROM cases').fetchone()[0], 0)
        memory.remember({**first, 'labels': self.rows[0]['labels']}, episode, 'dataset')
        self.activate_experience(memory, first['id'], [i['sha256'] for i in first['images']])
        stored = memory.library.records('lesion')[0]
        self.assertEqual(stored['source'], 'model')
        self.assertEqual(stored['review_status'], 'unreviewed')
        self.assertEqual(memory.retrieve(first), [])
        next_case = public_case(self.rows[1], 'history')
        visual = memory.retrieve(next_case)
        self.assertEqual(len(visual), 1)
        self.assertEqual(memory.library.db.execute('SELECT COUNT(*) FROM delivery_packets').fetchone()[0], 0)
        self.assertIn('prior_case_labels', visual[0])
        diagnosis = memory.retrieve(next_case, ['乳白色区域'])
        self.assertEqual(diagnosis[0]['prior_case_labels'], self.rows[0]['labels'])
        second = run_episode(next_case, ScriptedClient(('finish',)), memory, self.path / 'second')
        self.assertEqual(second['memory_assessments'][0]['verdict'], 'not_helpful')
        memory.remember({**next_case, 'labels': self.rows[1]['labels']}, second, 'dataset')
        published = memory.library.published('train-2', 1)
        self.assertTrue(all(set(r) == {'finding', 'image_id', 'box'} for r in published['regions']))
        self.assertNotIn('visual_summary', published)
        self.assertNotIn('initial_visual', published)
        self.assertEqual(published['pitfalls'], [])
        self.assertEqual(published['reference_rationale'], None)
        self.assertEqual(published['reasoning_summary']['source'], 'model_inference')
        after = memory.retrieve(public_case(self.rows[2], 'history'))
        self.assertAlmostEqual(next(p['decay'] for p in after if p['case_id'] == 'train-1'), .9)
        duplicate = deepcopy(public_case(self.rows[2], 'history'))
        duplicate['images'] = first['images']
        self.assertNotIn('train-1', [p['case_id'] for p in memory.retrieve(duplicate)])

    def test_unknown_history_does_not_retrieve_an_unknown_history_case(self):
        memory = self.empty_memory()
        first = public_case(self.rows[0], 'history')
        first['text']['既往史'] = '未记录'
        episode = run_episode(first, ScriptedClient(('finish',)), memory, self.path / 'unknown')
        memory.remember({**first, 'labels': self.rows[0]['labels']}, episode, 'dataset')
        following = public_case(self.rows[1], 'history')
        following['text']['既往史'] = '未记录'
        self.assertEqual(memory.retrieve(following), [])

    def test_read_only_memory_does_not_mutate_even_exposure_counters(self):
        memory = self.empty_memory()
        first = public_case(self.rows[0], 'history')
        episode = run_episode(first, ScriptedClient(('finish',)), memory, self.path / 'seed')
        memory.remember({**first, 'labels': self.rows[0]['labels']}, episode, 'dataset')
        snapshot = self.path / 'frozen.sqlite3'
        backup(memory.path, snapshot)
        before = snapshot.read_bytes()
        frozen = OfflineMemory(snapshot)
        try:
            model = ScriptedClient()
            episode = run_episode(public_case(self.rows[1], 'history'), model, frozen, self.path / 'eval')
            self.assertEqual(len([c for c in model.calls if c[0] == 'review' and c[1].get('mode') != 'visual_contribution']), episode['rounds'])
            self.assertFalse([c for c in model.calls if c[0] == 'memory_review'])
            with self.assertRaises(ValueError):
                frozen.remember(first, episode, 'dataset')
            with self.assertRaises(sqlite3.OperationalError):
                frozen.library.db.execute('DELETE FROM cases')
        finally:
            frozen.close()
        self.assertEqual(snapshot.read_bytes(), before)

    def test_only_first_original_is_visible_but_all_siblings_exclude_self_retrieval(self):
        case = public_case(self.rows[0], 'clinical')
        case['images'].extend(public_case(self.rows[1], 'clinical')['images'])
        memory = self.seed_library(1)
        model = RegionClient()
        episode = run_episode(case, model, memory, self.path / 'multiple')
        self.assertEqual(episode['status'], 'resolved')
        for _, payload, images in model.calls:
            self.assertEqual(images[0]['id'], 'original-0')
            self.assertFalse(any(i['id'] == 'original-1' for i in images))
            self.assertEqual(payload['patient_text'], case['text'])
        with Image.open(episode['views'][0]['path']) as crop:
            self.assertEqual(crop.getpixel((0, 0)), (30, 70, 80))
        memory.remember({**case, 'labels': self.rows[0]['labels']}, episode, 'dataset')
        stored = memory.library.published('train-1', 1)
        self.assertEqual(len(stored['images']), 1)
        self.assertEqual(len(stored['original_hashes']), 2)
        sibling = public_case(self.rows[1], 'clinical')
        self.assertNotIn('train-1', [p['case_id'] for p in memory.retrieve(sibling, ['乳白色区域'])])

    def test_reasoning_only_audit_correction_reuses_visual_and_memory_without_crop(self):
        class CorrectLogic(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                result = super().complete(stage, instruction, payload, images)
                if stage == 'review' and payload['round'] == 1:
                    return {'decision': 'reasoning', 'conflicts': ['治疗依据未解释'],
                            'requests': ['补充治疗适用范围'], 'reason': '无需额外视觉证据', 'memory_assessments': []}
                return result
        model = CorrectLogic(('finish',))
        episode = run_episode(public_case(self.rows[0], 'history'), model, self.empty_memory(), self.path / 'logic')
        self.assertEqual(episode['status'], 'resolved')
        self.assertEqual(episode['rounds'], 2)
        self.assertEqual(episode['views'], [])
        self.assertEqual([c[0] for c in model.calls], ['visual', 'retrieval', 'reasoning', 'review', 'reasoning', 'review'])
        second_reason = [c for c in model.calls if c[0] == 'reasoning'][1][1]
        self.assertEqual(second_reason['review_feedback']['decision'], 'reasoning')
        self.assertEqual(second_reason['previous_reasoning'], episode['steps'][0]['result'])
        self.assertEqual(set(second_reason['review_feedback']), {'decision', 'conflicts', 'requests', 'reason'})
        self.assertEqual(len(episode['visual_passes']), 1)

    def test_review_conflict_requests_retrieval_and_actual_region_even_if_reasoner_is_certain(self):
        class Conflict(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'retrieval' and payload['task'] == 'visual' and payload['round'] > 1:
                    value['action'].update(type='crop', box=[250, 250, 750, 750],
                                           memory_ids=[payload['candidates'][0]['case_id']],
                                           source_region_index=payload['guidance_regions'][0]['region_index'])
                if stage == 'review' and not payload.get('mode') and payload['round'] == 1:
                    value.update(decision='visual', conflicts=['全局与局部质地描述冲突'],
                                 requests=['核查原图中部白色区域质地'], reason='证据冲突')
                return value
        model = Conflict(('finish',))
        episode = run_episode(public_case(self.rows[0], 'history'), model, self.seed_library(1), self.path / 'conflict')
        self.assertEqual(episode['status'], 'resolved')
        self.assertEqual(episode['rounds'], 2)
        self.assertEqual(len(episode['views']), 1)
        recheck = next(r for r in episode['retrievals'] if r['task'] == 'visual' and r['step'] == 1)
        self.assertIn('全局与局部质地描述冲突', recheck['questions'])
        self.assertEqual(episode['views'][0]['memory_ids'], ['train-100'])

    def test_reasoner_visual_uncertainty_cannot_be_suppressed_by_review_approval(self):
        class OverconfidentReview(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'review' and not payload.get('mode'):
                    value.update(decision='approve', conflicts=[], requests=[], reason='模型误通过')
                return value
        episode = run_episode(public_case(self.rows[0], 'history'), OverconfidentReview(('crop', 'finish')),
                              self.empty_memory(), self.path / 'override')
        self.assertEqual(episode['steps'][0]['route'], 'visual')
        self.assertEqual(episode['status'], 'no_visual_region')
        self.assertTrue(episode['final']['uncertainties'])

    def test_case_retrieval_retry_uses_gap_without_forcing_a_crop(self):
        class OtherCases(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                result = super().complete(stage, instruction, payload, images)
                if stage == 'review' and payload['round'] == 1:
                    return {'decision': 'retrieve', 'conflicts': ['参考病例病程不同'],
                            'requests': ['检索相近病程病例'], 'reason': '需重新核查历史病例适用性', 'memory_assessments': []}
                return result
        model = OtherCases(('finish',))
        memory = self.empty_memory()
        with patch.object(memory, 'retrieve', wraps=memory.retrieve) as retrieve:
            episode = run_episode(public_case(self.rows[0], 'history'), model, memory, self.path / 'recall')
        self.assertEqual(episode['views'], [])
        self.assertEqual(episode['status'], 'resolved')
        self.assertEqual(retrieve.call_count, 2)
        self.assertIn('检索相近病程病例', retrieve.call_args.kwargs['gaps'])
        self.assertNotIn('purpose', retrieve.call_args.kwargs)
        self.assertEqual(len(episode['visual_passes']), 1)

    def test_unified_visual_recall_works_with_unknown_history_and_preserves_source_labels(self):
        memory = self.empty_memory()
        first = public_case(self.rows[0], 'history')
        first['text']['既往史'] = '未记录'
        episode = run_episode(first, ScriptedClient(('finish',)), memory, self.path / 'unified-seed')
        memory.remember({**first, 'labels': self.rows[0]['labels']}, episode, 'dataset')
        self.activate_experience(memory, first['id'], [i['sha256'] for i in first['images']])
        following = public_case(self.rows[1], 'history')
        following['text']['既往史'] = '未记录'
        model = ScriptedClient(('finish',))
        episode = run_episode(following, model, memory, self.path / 'unified')
        related = episode['retrievals'][0]['related_cases'][0]
        self.assertEqual(related['case_id'], 'train-1')
        self.assertEqual(related['prior_case_labels'], self.rows[0]['labels'])
        self.assertIsNone(related['reference_rationale'])
        self.assertEqual(related['derivation_source'], 'model_inference')
        self.assertTrue(related['source_ref'].endswith('case:1'))
        self.assertEqual(episode['memory_assessments'][0]['case_id'], 'train-1')
        self.assertEqual(memory.retrieve(following, ['乳白色区域'])[0]['decay'], .9)

    def test_review_values_reasoning_and_regions_without_current_hidden_labels(self):
        memory = self.seed_library(1)
        model = RegionClient(stop_round=2)
        following = public_case(self.rows[1], 'history')
        episode = run_episode(following, model, memory, self.path / 'utility')
        diagnostics = [p for stage, p, _ in model.calls if stage == 'review' and not p.get('mode')]
        for payload in diagnostics:
            self.assertIn('reasoning', payload)
            self.assertEqual(payload['assessment_case_ids'], [])
            self.assertEqual(len(payload['visual_contributions']), 1)
        for _, payload, images in model.calls:
            self.assertNotIn('reference_labels', payload)
            self.assertEqual(payload['patient_text'], following['text'])
            self.assertEqual(images[0]['kind'], 'original')
        self.assertEqual(episode['memory_assessments'][0]['verdict'], 'helpful')
        self.assertEqual(memory.library.records('lesion')[0]['stats']['decay_score'], 1.1)

    def test_contracts_reject_cross_role_work_and_fabricated_sources(self):
        reasoning = ScriptedClient(('finish',)).complete('reasoning', '', {'round': 1}, [])
        reasoning['action'] = {'type': 'crop'}
        with self.assertRaises(ValueError):
            reasoning_result(reasoning, {'original-0'})
        reasoning.pop('action')
        reasoning['evidence'][0]['source_ids'] = ['invented-case']
        with self.assertRaises(ValueError):
            reasoning_result(reasoning, {'original-0'})
        visual = ScriptedClient().complete('visual', '', {'round': 1}, [])
        visual['etiology'] = '不属于视觉角色的结论'
        with self.assertRaises(ValueError):
            visual_result(visual, {'original-0'})
        candidate = {'case_id': 'source', 'observations': ['真实表征'], 'evidence': [], 'history': [],
                     'decay': 1, 'reference_rationale': None}
        derived = ScriptedClient().complete('retrieval', '', {'round': 1, 'task': 'context', 'candidates': [candidate]}, [])
        derived['cases'][0]['source_evidence'] = ['伪造证据']
        with self.assertRaises(ValueError):
            retrieval_result(derived, [candidate], 1, 'context')
        with self.assertRaises(ValueError):
            audit_result({'decision': 'approve', 'conflicts': ['有冲突'], 'requests': [], 'reason': '不应批准'})

    def seed_library(self, count, reasoning_experiences=False):
        memory = self.empty_memory()
        first = public_case(self.rows[0], 'history')
        episode = run_episode(first, ScriptedClient(('finish',)), memory, self.path / 'seed-template')
        for n in range(count):
            path = self.path / f'history-{n}.png'
            Image.new('RGB', (80, 60), (n, 80, 90)).save(path)
            case = {'id': str(100 + n), 'text': first['text'],
                    'images': [{'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}],
                    'labels': self.rows[0]['labels']}
            memory.remember(case, episode, 'dataset')
            if reasoning_experiences:
                self.activate_experience(memory, case['id'], [i['sha256'] for i in case['images']])
        return memory

    def activate_experience(self, memory, cid, hashes, kind='success'):
        payload = {'dataset_hash': 'dataset', 'source_case_id': cid, 'kind': kind,
                   'episode_id': 'seed-' + cid, 'iteration': 0, 'lesson': '结合当前证据核对病史，避免照搬历史结论',
                   'conditions': ['已获得当前视觉证据'], 'limitations': ['不能替代未提供检查'],
                   'evidence_ids': ['evidence-1'],
                   'evidence': [{'id': 'evidence-1', 'finding': '乳白色区域', 'image_id': 'original-0', 'box': []}],
                   'failure_stage': 'none', 'lineage_case_ids': [cid], 'lineage_image_hashes': hashes}
        payload['failure_stage'] = 'none' if kind == 'success' else 'reasoning'
        event = 'seed-' + cid + ':' + kind
        ref = memory.experiences.propose(payload, event)
        memory.experiences.decide(ref, True, event, {'reason': 'fixture source audit'})
        memory.experiences.promote([ref], 'activate-' + event, verified_details([ref]))

    def test_initial_ten_are_reranked_to_three_and_zero_score_is_excluded(self):
        memory = self.seed_library(12, reasoning_experiences=True)
        class Ranked(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'retrieval' and payload['task'] == 'context':
                    for n, item in enumerate(value['cases']):
                        item['score'] = n * 10
                return value
        model = Ranked(('finish',))
        episode = run_episode(public_case(self.rows[0], 'history'), model, memory, self.path / 'ten-three')
        first = episode['retrievals'][0]
        self.assertEqual(len(first['candidate_ids']), 10)
        self.assertEqual(first['selected_ids'], ['train-109', 'train-108', 'train-107'])
        reasoning = next(p for stage, p, _ in model.calls if stage == 'reasoning')
        self.assertEqual([p['case_id'] for p in reasoning['reference_experiences']], first['selected_ids'])
        self.assertEqual(len(episode['memory_assessments']), 3)
        persisted = {r['case_id']: r['stats']['decay_score'] for r in memory.library.records('lesion')}
        self.assertEqual(persisted['train-100'], 1)  # initial-only, not penalized
        self.assertEqual(persisted['train-109'], .9)
        packets = memory.retrieve(public_case(self.rows[0], 'history'), ['乳白色区域'])
        result = ScriptedClient().complete('retrieval', '', {'round': 1, 'task': 'context', 'candidates': packets}, [])
        for item in result['cases']:
            item['score'] = 0
        related, _ = retrieval_result(result, packets, 1)
        self.assertEqual(related, [])

    def test_negative_feedback_changes_next_full_library_selection_before_commit(self):
        memory = self.seed_library(12, reasoning_experiences=True)
        class Retry(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'review' and payload['round'] == 1:
                    value.update(decision='retrieve', requests=['重新选择适用病例'], reason='本轮病例无帮助')
                if stage == 'retrieval' and payload.get('round') == 2:
                    scores = {r['case_id']: r['stats']['decay_score'] for r in memory.library.records('lesion')}
                    assert scores['train-100'] == 1, 'feedback was persisted before inference ended'
                return value
        episode = run_episode(public_case(self.rows[0], 'history'), Retry(('finish',)), memory, self.path / 'replace')
        a, b = [r for r in episode['retrievals'] if r['task'] == 'context']
        self.assertEqual(a['selected_ids'], ['train-100', 'train-101', 'train-102'])
        self.assertEqual(b['selected_ids'], ['train-103', 'train-104', 'train-105'])
        self.assertIn('train-111', b['candidate_ids'])  # beyond the original shortlist
        self.assertEqual(len(episode['memory_assessments']), 6)
        scores = {r['case_id']: r['stats']['decay_score'] for r in memory.library.records('lesion')}
        self.assertEqual(scores['train-100'], .9)
        self.assertEqual(scores['train-109'], 1)

    def test_helpful_reasoning_without_crop_increases_real_score_once(self):
        memory = self.seed_library(1, reasoning_experiences=True)
        class Helpful(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'review':
                    for item in value['memory_assessments']:
                        item.update(verdict='helpful', reason='提供适用的推理依据')
                    if payload['round'] < 3:
                        value.update(decision='reasoning', requests=['核对推导'], reason='补充解释')
                return value
        model = Helpful(('finish',))
        episode = run_episode(public_case(self.rows[0], 'history'), model, memory, self.path / 'helpful')
        self.assertEqual(episode['views'], [])
        self.assertEqual(episode['rounds'], 3)
        self.assertEqual(memory.library.records('lesion')[0]['stats']['decay_score'], 1.1)
        self.assertEqual(memory.library.records('lesion')[0]['stats']['positive'], 1)
        self.assertEqual([s['score_updates'][0]['after'] for s in episode['steps']], [1.1, 1.1, 1.1])
        self.assertEqual(len(episode['memory_assessments']), 1)
        reasoning_inputs = [p for stage, p, _ in model.calls if stage == 'reasoning']
        self.assertIsNone(reasoning_inputs[0]['previous_reasoning'])
        for index, payload in enumerate(reasoning_inputs[1:], 1):
            self.assertEqual(payload['previous_reasoning'], episode['steps'][index-1]['result'])
            self.assertEqual(set(payload['previous_reasoning']),
                             {'etiology', 'treatment', 'evidence', 'limitations', 'uncertainties', 'confidence'})
            self.assertNotIn('round', payload)
            self.assertNotIn('remaining_rounds', payload)

    def test_latest_clear_verdict_replaces_prior_penalty_without_double_counting(self):
        memory = self.seed_library(1, reasoning_experiences=True)
        class Reconsidered(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'review':
                    if payload['round'] == 1:
                        value.update(decision='reasoning', requests=['核对病例贡献'], reason='待修正推导')
                    else:
                        for item in value['memory_assessments']:
                            item.update(verdict='helpful', reason='修正后提供了适用依据')
                return value
        episode = run_episode(public_case(self.rows[0], 'history'), Reconsidered(('finish',)), memory, self.path / 'reconsider')
        self.assertEqual([s['score_updates'][0]['after'] for s in episode['steps']], [.9, 1.1])
        stats = memory.library.records('lesion')[0]['stats']
        self.assertEqual(stats['decay_score'], 1.1)
        self.assertEqual((stats['positive'], stats['negative']), (1, 0))

    def test_uncertain_contribution_does_not_change_score_or_create_verdict(self):
        memory = self.seed_library(1, reasoning_experiences=True)
        class Neutral(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'review':
                    for item in value['memory_assessments']:
                        item.update(verdict='uncertain', reason='尚不能判断贡献')
                return value
        episode = run_episode(public_case(self.rows[0], 'history'), Neutral(('finish',)), memory, self.path / 'neutral')
        self.assertEqual(episode['memory_assessments'], [])
        self.assertEqual(memory.library.records('lesion')[0]['stats']['decay_score'], 1)
        self.assertEqual(memory.library.db.execute('SELECT COUNT(*) FROM memory_feedback').fetchone()[0], 0)

    def test_missing_clinical_fact_remains_unresolved_even_when_review_approves(self):
        class Clinical(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'reasoning':
                    value['uncertainties'] = [{'kind': 'clinical', 'question': '缺少必要检查'}]
                    value['confidence'] = .4
                if stage == 'review':
                    value.update(decision='approve', requests=[], reason='模型误通过')
                return value
        episode = run_episode(public_case(self.rows[0], 'history'), Clinical(('finish',)), self.empty_memory(), self.path / 'clinical-gap')
        self.assertEqual(episode['status'], 'unresolved')
        self.assertEqual(episode['views'], [])
        self.assertIn('缺少必要检查', episode['final']['uncertainties'])

    def test_frozen_scores_can_adapt_within_case_but_reset_for_next_case(self):
        memory = self.seed_library(12, reasoning_experiences=True)
        snapshot = self.path / 'feedback-frozen.sqlite3'
        backup(memory.path, snapshot)
        before = snapshot.read_bytes()
        frozen = OfflineMemory(snapshot)
        try:
            class Retry(ScriptedClient):
                def complete(self, stage, instruction, payload, images):
                    value = super().complete(stage, instruction, payload, images)
                    if stage == 'review' and payload['round'] == 1:
                        value.update(decision='retrieve', requests=['重新检索'], reason='病例无帮助')
                    return value
            first = run_episode(public_case(self.rows[0], 'history'), Retry(('finish',)), frozen, self.path / 'frozen-one')
            second = run_episode(public_case(self.rows[1], 'history'), ScriptedClient(('finish',)), frozen, self.path / 'frozen-two')
            self.assertNotEqual(first['retrievals'][0]['selected_ids'], [r for r in first['retrievals'] if r['task'] == 'context'][1]['selected_ids'])
            self.assertEqual(first['retrievals'][0]['selected_ids'], second['retrievals'][0]['selected_ids'])
            self.assertFalse(first['memory_feedback_persisted'])
            self.assertTrue(all(r['stats']['decay_score'] == 1 for r in frozen.library.records('lesion')))
        finally:
            frozen.close()
        self.assertEqual(snapshot.read_bytes(), before)

    def test_three_selected_cases_each_plan_one_region_and_extract_independently(self):
        memory = self.seed_library(12)
        model = RegionClient()
        episode = run_episode(public_case(self.rows[0], 'history'), model, memory, self.path / 'compare')
        plans = [(p, images) for stage, p, images in model.calls if stage == 'retrieval' and p['task'] == 'visual']
        self.assertEqual(len(plans), 3)
        selected = episode['retrievals'][0]['selected_ids']
        self.assertEqual(len(episode['views']), 3)
        for (payload, images), view in zip(plans, episode['views']):
            self.assertEqual(len(payload['candidates']), 1)
            cid = payload['candidates'][0]['case_id']
            self.assertEqual(view['memory_ids'], [cid])
            source = view['guidance_region']
            self.assertIn(source['region_index'], {r['region_index'] for r in payload['guidance_regions']})
            stored = payload['candidates'][0]['regions'][source['region_index']]
            self.assertEqual({k: source[k] for k in ('finding', 'image_id', 'box')}, stored)
            self.assertEqual(set(payload['candidates'][0]), {'case_id', 'version', 'regions'})
            self.assertEqual({i['case_id'] for i in images if i['kind'] == 'historical_reference'}, {cid})
            self.assertIn(cid, selected)
            with Image.open(view['path']) as crop:
                self.assertEqual(crop.getpixel((0, 0)), (30, 70, 80))
        extracts = [(p, images) for stage, p, images in model.calls if stage == 'visual' and not p.get('mode')]
        self.assertEqual([len(images) for _, images in extracts], [1, 2, 2, 2])
        for payload, _ in extracts[1:]:
            self.assertEqual(payload['previous_summary'], episode['baseline'])
        stages = [(stage, p.get('mode', p.get('task'))) for stage, p, _ in model.calls]
        self.assertLess(stages.index(('review', 'visual_contribution')), stages.index(('visual', 'visual_summary')))
        self.assertLess(stages.index(('visual', 'visual_summary')), stages.index(('reasoning', None)))
        scores = {r['case_id']: r['stats']['decay_score'] for r in memory.library.records('lesion')}
        self.assertTrue(all(scores[cid] == 1.1 for cid in selected))
        self.assertEqual(scores['train-111'], 1)

    def test_next_visual_round_uses_only_previous_summary_and_latest_region(self):
        model = RegionClient(stop_round=2)
        episode = run_episode(public_case(self.rows[0], 'history'), model, self.seed_library(3), self.path / 'compact')
        summaries = [p['result'] for p in episode['visual_passes'] if p['mode'] == 'summary']
        later = [(p, images) for stage, p, images in model.calls
                 if stage == 'visual' and not p.get('mode') and p['round'] == 2]
        self.assertEqual(len(later), 3)
        for payload, images in later:
            self.assertEqual(payload['previous_summary'], summaries[0])
            self.assertEqual(len(images), 2)
            self.assertNotIn('previous_visual', payload)
            self.assertEqual(set(payload['previous_summary']), {'observations', 'evidence', 'uncertainties'})
        last = [p for stage, p, _ in model.calls if stage == 'reasoning'][-1]
        self.assertEqual(last['visual_analysis'], summaries[-1])
        self.assertTrue(any(o['image_id'] == 'view-1' for o in episode['final']['visual_evidence']))

    def test_visual_summary_replaces_old_information_without_retraction_ledger(self):
        class Corrected(RegionClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if payload.get('mode') == 'visual_summary':
                    value['observations'] = [o for o in value['observations'] if o['finding'] != '细节0']
                return value
        episode = run_episode(public_case(self.rows[0], 'history'), Corrected(), self.seed_library(1), self.path / 'replace-summary')
        self.assertNotIn('细节0', episode['final']['observations'])
        self.assertIn('乳白色区域', episode['final']['observations'])
        self.assertEqual(set(episode['final']['visual_summary']), {'observations', 'evidence', 'uncertainties'})

    def test_visual_novelty_scores_each_case_and_survives_offline_label_audit(self):
        class Mixed(RegionClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if payload.get('mode') == 'visual_contribution':
                    for row, flag in zip(value['assessments'], [True, False, None]):
                        row['has_new_information'] = flag
                        row['observation_indices'] = row['observation_indices'] if flag else []
                return value
        from experience_learning import harvest
        memory = self.seed_library(3)
        visible = public_case(self.rows[0], 'history')
        model = Mixed()
        directory = self.path / 'mixed-scores'
        episode = run_episode(visible, model, memory, directory, persist_feedback=False)
        self.assertTrue(all(r['stats']['decay_score'] == 1 for r in memory.library.records('lesion')))
        harvest(visible, self.rows[0]['labels'], episode, memory, model, directory, 'dataset', 0)
        scores = {r['case_id']: r['stats']['decay_score'] for r in memory.library.records('lesion')}
        self.assertEqual(scores, {'train-100': 1.1, 'train-101': .9, 'train-102': 1})
        self.assertEqual(len(episode['visual_reviews'][0]['review']['assessments']), 3)

    def test_visual_memory_contains_only_findings_in_original_coordinates(self):
        class LocalBox(RegionClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'visual' and not payload.get('mode') and len(images) == 2:
                    value['observations'][-1]['box'] = [250, 0, 750, 1000]
                    value['evidence'] = ['EVIDENCE_NOT_FOR_VISUAL_MEMORY']
                if payload.get('mode') == 'visual_summary':
                    value['evidence'] = ['EVIDENCE_NOT_FOR_VISUAL_MEMORY']
                    value['uncertainties'] = ['UNCERTAINTY_NOT_FOR_VISUAL_MEMORY']
                return value
        memory = self.seed_library(1)
        visible = public_case(self.rows[0], 'history')
        episode = run_episode(visible, LocalBox(), memory, self.path / 'memory-region', max_rounds=1)
        memory.remember({**visible, 'labels': self.rows[0]['labels']}, episode, 'dataset')
        stored = memory.library.published('train-1', 1)
        local = next(r for r in stored['regions'] if r['finding'].startswith('细节view'))
        self.assertEqual(local['box'], [375, 250, 625, 750])
        self.assertEqual(local['image_id'], stored['images'][0]['image_id'])
        self.assertTrue(all(set(r) == {'finding', 'image_id', 'box'} for r in stored['regions']))
        encoded = json.dumps(stored)
        self.assertNotIn('NOT_FOR_VISUAL_MEMORY', encoded)
        self.assertTrue(all(k not in stored for k in ('visual_summary', 'initial_visual', 'final_visual')))

    def test_visual_contract_rejects_extra_fields_unbounded_summaries_and_invented_sources(self):
        base = {'observations': [{'finding': '白色区域', 'image_id': 'original-0', 'box': []}],
                'evidence': [], 'uncertainties': []}
        for key in ('summary', 'retractions', 'new_evidence', 'conflicts', 'quality_issues'):
            with self.assertRaises(ValueError):
                visual_result({**base, key: []}, {'original-0'})
        with self.assertRaises(ValueError):
            visual_result({**base, 'evidence': ['x' * 241]}, {'original-0'})
        with self.assertRaises(ValueError):
            visual_result(base, {'original-0'}, allowed_observations=[])
        regions = [{'case_id': 'case-a', 'analysis': base}]
        row = {'case_id': 'case-a', 'has_new_information': True, 'observation_indices': [99], 'reason': '假引用'}
        with self.assertRaises(ValueError):
            visual_review_result({'assessments': [row]}, regions)
        row.update(case_id='unselected', observation_indices=[0])
        with self.assertRaises(ValueError):
            visual_review_result({'assessments': [row]}, regions)

    def test_region_plan_must_cite_an_existing_located_memory_region(self):
        candidate = {'case_id': 'source', 'regions': [
            {'finding': '没有可靠定位', 'image_id': 'memory-image', 'box': []},
            {'finding': '颈部白色区域', 'image_id': 'memory-image', 'box': [100, 200, 300, 400]}]}
        value = {'action': {'type': 'crop', 'image_index': 0, 'box': [500, 300, 800, 700],
                            'reason': '依据记忆颈部区域在当前图定位', 'memory_ids': ['source'],
                            'source_region_index': 1}}
        self.assertEqual(region_result(value, [candidate], 1)['source_region_index'], 1)
        self.assertEqual([r['region_index'] for r in guidance_regions(candidate)], [1])
        for wrong in (None, 0, 2, True, '1'):
            with self.assertRaises(ValueError):
                region_result({'action': {**value['action'], 'source_region_index': wrong}}, [candidate], 1)
        missing = deepcopy(value)
        del missing['action']['source_region_index']
        with self.assertRaises(ValueError):
            region_result(missing, [candidate], 1)

    def test_case_without_stored_region_cannot_invent_a_guidance_region(self):
        memory = self.seed_library(1)
        original_retrieve = memory.retrieve
        def without_regions(*args, **kwargs):
            packets = original_retrieve(*args, **kwargs)
            for packet in packets:
                packet['regions'] = []
            return packets
        model = RegionClient()
        with patch.object(memory, 'retrieve', side_effect=without_regions):
            episode = run_episode(public_case(self.rows[0], 'history'), model, memory, self.path / 'missing-region')
        self.assertEqual(episode['views'], [])
        self.assertEqual(episode['visual_reviews'], [])
        self.assertFalse(any(stage == 'retrieval' and p['task'] == 'visual' for stage, p, _ in model.calls))

    def test_reasoning_receives_only_original_patient_visual_and_summarized_experiences(self):
        memory = self.seed_library(1, reasoning_experiences=True)
        self.activate_experience(memory, '100', [], kind='correction')
        class Summarized(RegionClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'retrieval' and payload.get('task') == 'experience_summary':
                    for row in value['cases']:
                        for item in [*row['success_experiences'], *row['failure_experiences']]:
                            item['summary'] = '检索模型压缩总结：' + item['summary']
                return value
        model = Summarized()
        episode = run_episode(public_case(self.rows[0], 'history'), model, memory, self.path / 'reason-input')
        self.assertEqual(len(episode['views']), 1)
        _, payload, images = next(c for c in model.calls if c[0] == 'reasoning')
        self.assertEqual(set(payload), {'patient_text', 'visual_analysis', 'reference_experiences', 'previous_reasoning', 'review_feedback'})
        self.assertEqual([i['id'] for i in images], ['original-0'])
        self.assertIsNone(payload['previous_reasoning'])
        self.assertIsNone(payload['review_feedback'])
        packet = payload['reference_experiences'][0]
        self.assertEqual(set(packet), {'case_id', 'success_experiences', 'failure_experiences'})
        self.assertEqual(len(packet['success_experiences']), 1)
        self.assertEqual(len(packet['failure_experiences']), 1)
        for item in [*packet['success_experiences'], *packet['failure_experiences']]:
            self.assertTrue(item['summary'].startswith('检索模型压缩总结：'))
            self.assertEqual(item['conditions'], ['已获得当前视觉证据'])
            self.assertEqual(item['limitations'], ['不能替代未提供检查'])
        summary_input = next(p for stage, p, _ in model.calls
                             if stage == 'retrieval' and p.get('task') == 'experience_summary')
        self.assertEqual(set(summary_input['candidates'][0]), {'case_id', 'experiences', 'case_applicability'})
        self.assertTrue(all('evidence' not in e for e in summary_input['candidates'][0]['experiences']))
        self.assertEqual(len(episode['steps'][0]['delivered_experiences']), 2)

    def test_absent_reasoning_experiences_stay_empty_without_summarizer_fabrication(self):
        memory = self.seed_library(3)
        model = RegionClient()
        episode = run_episode(public_case(self.rows[0], 'history'), model, memory, self.path / 'no-experience')
        payload = next(p for stage, p, _ in model.calls if stage == 'reasoning')
        self.assertEqual(len(payload['reference_experiences']), 3)
        self.assertTrue(all(not p['success_experiences'] and not p['failure_experiences']
                            for p in payload['reference_experiences']))
        self.assertFalse(any(stage == 'retrieval' and p.get('task') == 'experience_summary'
                             for stage, p, _ in model.calls))
        self.assertEqual(episode['steps'][0]['delivered_experiences'], [])
        self.assertEqual(episode['steps'][0]['delivered_memories'], [])

    def test_experience_summary_requires_real_case_kind_and_complete_source_coverage(self):
        source = {'case_id': 'case-a', 'experiences': [
            {'id': 'success-1', 'version': 2, 'kind': 'success', 'lesson': '原经验',
             'conditions': ['条件'], 'limitations': ['限制']}]}
        row = {'case_id': 'case-a', 'success_experiences': [{'experience_id': 'success-1', 'summary': '压缩经验',
            'applicability': 'applicable', 'current_evidence_ids': ['text:既往史'], 'current_limitations': []}],
               'failure_experiences': [], 'skipped_experiences': []}
        checked = experience_summary_result({'cases': [row]}, [source], {'text:既往史': {'id': 'text:既往史', 'finding': '病史'}})
        self.assertEqual(checked[0]['success_experiences'][0]['conditions'], ['条件'])
        for mutation in ('source', 'kind', 'missing', 'case'):
            bad = deepcopy(row)
            if mutation == 'source':
                bad['success_experiences'][0]['experience_id'] = 'invented'
            elif mutation == 'kind':
                bad['failure_experiences'] = bad['success_experiences']
                bad['success_experiences'] = []
            elif mutation == 'missing':
                bad['success_experiences'] = []
            else:
                bad['case_id'] = 'another-case'
            with self.assertRaises(ValueError):
                experience_summary_result({'cases': [bad]}, [source], {'text:既往史': {'id': 'text:既往史', 'finding': '病史'}})

    def test_low_confidence_approval_retries_with_explanation_instead_of_early_stop(self):
        class Low(ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'reasoning' and sum(s_ == 'reasoning' for s_, _, _ in self.calls) == 1:
                    value['confidence'] = .5
                return value
        model = Low(('finish',))
        episode = run_episode(public_case(self.rows[0], 'history'), model, self.empty_memory(), self.path / 'confidence')
        self.assertEqual(episode['rounds'], 2)
        self.assertEqual(episode['status'], 'resolved')
        self.assertEqual(episode['steps'][0]['model_review']['decision'], 'approve')
        self.assertEqual(episode['steps'][0]['review']['decision'], 'reasoning')
        self.assertTrue(episode['steps'][0]['confidence_guard'])
        retry = [p for stage, p, _ in model.calls if stage == 'reasoning'][1]
        self.assertTrue(retry['review_feedback']['requests'])
        self.assertEqual(retry['previous_reasoning'], episode['steps'][0]['result'])
        self.assertNotIn('round', retry)
        self.assertNotIn('remaining_rounds', retry)
        self.assertEqual(episode['views'], [])

    def test_review_cannot_penalize_initial_only_or_duplicate_memories(self):
        base = {'decision': 'approve', 'conflicts': [], 'requests': [], 'reason': '核查完成',
                'memory_assessments': [{'case_id': 'unselected', 'verdict': 'not_helpful', 'reason': '未选中'}]}
        with self.assertRaises(ValueError):
            audit_result(base, {'selected'})
        base['memory_assessments'][0]['case_id'] = 'selected'
        base['memory_assessments'].append(deepcopy(base['memory_assessments'][0]))
        with self.assertRaises(ValueError):
            audit_result(base, {'selected'})

    def test_real_python_train_test_cli_with_synthetic_multimodal_api(self):
        calls = []
        scripted = ScriptedClient(('finish',))
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                blocks = body['messages'][1]['content']
                payload = json.loads(blocks[0]['text'])
                stage = payload.pop('stage')
                images = [b for b in blocks if b['type'] == 'image_url']
                calls.append((stage, deepcopy(payload), images))
                image_meta = [json.loads(b['text']) for b in blocks[1:] if b['type'] == 'text']
                value = scripted.complete(stage, '', payload, image_meta)
                response = json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(value)}}]}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(response)))
                self.end_headers()
                self.wfile.write(response)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}/v1'
            for mode in ('history', 'clinical'):
                args = ['--input-mode', mode, '--workbook', str(self.path / 'label.xlsx'), '--images', str(self.path / 'pic'),
                        '--output', str(self.path / 'run'), '--base-url', url, '--model', 'synthetic', '--limit', '2']
                for entry in ('train.py', 'test.py'):
                    result = subprocess.run([sys.executable, str(ROOT / entry), *args], capture_output=True, text=True, cwd=ROOT, timeout=40)
                    self.assertEqual(result.returncode, 0, result.stderr)
                summary = read(self.path / 'run' / mode / 'test/summary.json')
                self.assertEqual(summary['count'], 1)  # six cases -> one test case at ratio .2
                self.assertEqual(summary['unresolved_rate'], 0)
                pointer = read(self.path / 'run' / mode / 'memory/current.json')
                before = Path(pointer['snapshot']).read_bytes()
                call_count = len(calls)
                result = subprocess.run([sys.executable, str(ROOT / 'train.py'), *args], capture_output=True, text=True, cwd=ROOT, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), call_count, 'Resume repeated completed model calls')
                self.assertEqual(Path(pointer['snapshot']).read_bytes(), before)
            for stage, payload, images in calls:
                if stage == 'reasoning' and not payload.get('mode'):
                    self.assertEqual(set(payload), {'patient_text', 'visual_analysis', 'reference_experiences', 'previous_reasoning', 'review_feedback'})
                    self.assertEqual(len(images), 1)
            self.assertTrue(all('DO_NOT_SEND_BORDER' not in json.dumps(payload) for _, payload, _ in calls))
            self.assertTrue(all(images for stage, _, images in calls if stage != 'memory_review'))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
