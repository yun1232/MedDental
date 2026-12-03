"""Grounded harvesting, append-only memory, paired admission and resumable revisits."""
from copy import deepcopy
import contextlib
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_offline as fixture
from batch_data import public_case
from evaluation import metrics, agreed
from experience_learning import harvest, draft_result, review_result, admission
from offline_memory import OfflineMemory
from offline_run import backup, main, read, save, train_case, validate_experiences
from vision_loop import run_episode


class ExperienceTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OfflineTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.path, self.rows = self.f.path, self.f.rows

    def episode(self, memory=None, client=None, cid=0, name='episode', persist=False):
        memory = memory or self.f.empty_memory()
        client = client or fixture.ScriptedClient(('finish',))
        visible = public_case(self.rows[cid], 'history')
        directory = self.path / name
        ep = run_episode(visible, client, memory, directory, persist_feedback=persist, episode_id=name)
        return visible, ep, memory, client, directory

    def propose(self, memory, lesson='有条件的经验', source='100', lineage=None):
        payload = {'source_case_id': source, 'kind': 'success', 'dataset_hash': 'dataset',
                   'episode_id': lesson, 'iteration': 0, 'lesson': lesson,
                   'conditions': ['白色区域'], 'limitations': ['不能替代检查'],
                   'failure_stage': 'none', 'evidence_ids': ['evidence-1'],
                   'evidence': [{'id': 'evidence-1', 'finding': '乳白色区域', 'image_id': 'original-0', 'box': []}],
                   'lineage_case_ids': lineage or [source], 'lineage_image_hashes': []}
        ref = memory.experiences.propose(payload, lesson)
        memory.experiences.decide(ref, True, lesson, {'reason': 'source grounded'})
        return {'id': ref['id'], 'version': ref['version']}

    def validation_setup(self, memory):
        output = self.path / 'validation-run'
        root = output / 'history'
        snapshot = self.path / 'baseline.sqlite3'
        backup(memory.path, snapshot)
        config = {'hash': 'config'}
        save(root / 'memory/current.json', {'snapshot': str(snapshot), 'config_hash': 'config', 'result': '', 'event_id': 'source'})
        args = SimpleNamespace(output=output, input_mode='history', max_rounds=2, confidence_threshold=.75,
                               top_k=3, recall_k=10, min_gain_cases=1)
        cases = {r['id']: r for r in self.rows}
        split = {'experience': {'sources': ['100'], 'validation': ['1', '2']}}
        return args, cases, split, config, snapshot

    def test_category_negation_mixed_causes_and_missing_grades_are_not_certified(self):
        def match(a, b):
            return metrics({'etiology': a, 'treatment': 'A'}, {'病因': b, '治疗方案': 'A'})
        self.assertFalse(match('非龋性白斑', '龋性白斑')['etiology_category_match'])
        self.assertFalse(match('龋性白斑', '发育性/MIH+龋性白斑')['etiology_category_match'])
        self.assertTrue(match('发育性/MIH+龋性白斑', '龋性白斑+发育性/MIH')['etiology_category_match'])
        self.assertFalse(match('龋性白斑', '龋性白斑（ICDAS：2 / Nyvad：静止）')['etiology_structured_match'])
        self.assertTrue(match('龋性白斑 ICDAS: 2 Nyvad:静止', '龋性白斑（ICDAS：_2 / Nyvad： 静止）')['etiology_structured_match'])

    def test_success_is_harvested_only_after_inference_and_remains_pending(self):
        visible, ep, memory, client, directory = self.episode()
        before = len(client.calls)
        result = harvest(visible, self.rows[0]['labels'], ep, memory, client, directory, 'dataset', 0)
        self.assertEqual(result['kind'], 'success')
        self.assertEqual([s for s, _, _ in client.calls[before:]], ['reasoning', 'review'])
        self.assertEqual(memory.experiences.rows()[0]['status'], 'candidate')
        for stage, payload, _ in client.calls[:before]:
            self.assertNotIn('reference_labels', payload)
        self.assertIn('reference_labels', client.calls[before][1])
        memory.remember({**visible, 'labels': self.rows[0]['labels']}, ep, 'dataset')
        packets = memory.retrieve(public_case(self.rows[1], 'history'), ['乳白色区域'])
        self.assertEqual(packets[0]['experiences'], [])
        with memory.library.transaction():
            memory.experiences.promote(result['refs'], 'validation', fixture.verified_details(result['refs']))
        self.assertEqual(len(memory.retrieve(public_case(self.rows[1], 'history'), ['乳白色区域'])[0]['experiences']), 1)
        self.assertEqual(memory.retrieve(visible, ['乳白色区域']), [])

    def test_wrong_or_unresolved_case_produces_correction_not_success(self):
        visible, ep, memory, client, directory = self.episode()
        ep['final']['etiology'] = '氟斑牙'
        result = harvest(visible, self.rows[0]['labels'], ep, memory, client, directory, 'dataset', 0)
        self.assertEqual(result['kind'], 'correction')
        self.assertEqual(memory.experiences.rows()[0]['failure_stage'], 'reasoning')

    def test_unsupported_evidence_rejects_whole_harvest_before_feedback(self):
        class Hallucinated(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if payload.get('mode') == 'experience_write':
                    value['evidence_ids'] = ['invented']
                return value
        visible, ep, memory, client, directory = self.episode(client=Hallucinated(('finish',)))
        with self.assertRaisesRegex(ValueError, 'absent/retracted'):
            harvest(visible, self.rows[0]['labels'], ep, memory, client, directory, 'dataset', 0)
        self.assertEqual(memory.experiences.rows(), [])
        self.assertEqual(memory.library.db.execute('SELECT COUNT(*) FROM memory_feedback').fetchone()[0], 0)

    def test_offline_review_can_cancel_tentative_online_penalty(self):
        memory = self.f.seed_library(1, reasoning_experiences=True)
        class NeutralAudit(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if payload.get('mode') == 'experience_audit':
                    for row in value['feedback']:
                        row.update(verdict='uncertain', evidence_ids=[], reason='贡献不能确定')
                return value
        visible, ep, _, client, directory = self.episode(memory, NeutralAudit(('finish',)))
        self.assertEqual(memory.library.records('lesion')[0]['stats']['decay_score'], 1)
        self.assertEqual(ep['steps'][0]['score_updates'][0]['after'], .9)
        harvest(visible, self.rows[0]['labels'], ep, memory, client, directory, 'dataset', 0)
        self.assertEqual(memory.library.records('lesion')[0]['stats']['decay_score'], 1)

    def test_reject_retains_history_and_revise_creates_new_revision(self):
        class Revising(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if payload.get('mode') == 'experience_write' and 'revision_request' in payload:
                    value['lesson'] += '；明确限制适用范围'
                if payload.get('mode') == 'experience_audit' and 'revision_request' not in payload:
                    value.update(decision='revise', reason='需要收窄适用范围')
                return value
        visible, ep, memory, client, directory = self.episode(client=Revising(('finish',)))
        result = harvest(visible, self.rows[0]['labels'], ep, memory, client, directory, 'dataset', 0)
        self.assertEqual(result['status'], 'approve')
        self.assertEqual([(r['version'], r['status']) for r in memory.experiences.rows()], [(1, 'rejected'), (2, 'candidate')])

    def test_duplicate_content_does_not_grow_revisions(self):
        memory = self.f.seed_library(1)
        a = self.propose(memory)
        b = self.propose(memory)
        self.assertEqual(a, b)
        self.assertEqual(len(memory.experiences.rows()), 1)

    def test_derivative_lineage_blocks_self_even_when_source_case_id_is_different(self):
        memory = self.f.seed_library(1)
        ref = self.propose(memory, lineage=['100', '1'])
        with memory.library.transaction():
            memory.experiences.promote([ref], 'validate', fixture.verified_details([ref]))
        first = memory.retrieve(public_case(self.rows[0], 'history'), ['乳白色区域'])
        other = memory.retrieve(public_case(self.rows[1], 'history'), ['乳白色区域'])
        self.assertEqual(first[0]['experiences'], [])
        self.assertEqual(other[0]['experiences'][0]['id'], ref['id'])

    def test_read_only_store_refuses_writes_and_candidate_preview_is_explicit(self):
        memory = self.f.seed_library(1)
        ref = self.propose(memory)
        snapshot = self.path / 'readonly.sqlite3'
        backup(memory.path, snapshot)
        before = snapshot.read_bytes()
        with contextlib.closing(OfflineMemory(snapshot, candidate_refs=[ref])) as preview:
            item = preview.retrieve(public_case(self.rows[0], 'history'), ['乳白色区域'])[0]['experiences'][0]
            self.assertEqual(item['admission'], 'validation_preview')
            with self.assertRaises(ValueError):
                preview.experiences.promote([ref], 'illegal', {})
            with self.assertRaises(ValueError):
                harvest({}, {}, {}, preview, None, self.path, 'dataset', 0)
        with contextlib.closing(OfflineMemory(snapshot)) as frozen:
            self.assertEqual(frozen.retrieve(public_case(self.rows[0], 'history'), ['乳白色区域'])[0]['experiences'], [])
        self.assertEqual(snapshot.read_bytes(), before)

    def test_revision_keeps_native_score_and_both_case_versions(self):
        memory = self.f.seed_library(1)
        visible, ep, _, client, directory = self.episode(memory)
        memory.confirm_feedback(ep['episode_id'], [{'case_id': 'train-100', 'verdict': 'helpful', 'reason': '有依据'}])
        source = memory.library.published('train-100', 1)
        case = {'id': '100', 'text': {'既往史': '正畸结束后'}, 'images': source['images'], 'labels': source['labels']}
        source_ep = run_episode({k: v for k, v in case.items() if k != 'labels'}, fixture.ScriptedClient(('finish',)), memory, self.path / 'revisit', persist_feedback=False)
        revision = memory.remember(case, source_ep, 'dataset', allow_revision=True)
        self.assertEqual(revision['version'], 2)
        self.assertEqual(memory.library.records('lesion')[0]['stats']['decay_score'], 1.1)
        self.assertEqual(memory.library.published('train-100', 1)['version'], 1)

    def test_paired_gate_requires_improvement_and_rejects_regression(self):
        _, correct, *_ = self.episode()
        wrong = deepcopy(correct)
        wrong['final']['etiology'] = '氟斑牙'
        labels = {'x': self.rows[0]['labels'], 'y': self.rows[1]['labels']}
        self.assertTrue(admission({'x': wrong, 'y': correct}, {'x': correct, 'y': correct}, labels)['passed'])
        self.assertFalse(admission({'x': wrong, 'y': correct}, {'x': correct, 'y': wrong}, labels)['passed'])
        self.assertFalse(admission({'x': correct}, {'x': correct}, {'x': labels['x']})['passed'])

    def test_independent_validation_activates_used_candidates_and_is_resumable(self):
        memory = self.f.seed_library(1)
        ref = self.propose(memory, lesson='verified useful')
        args, cases, split, config, snapshot = self.validation_setup(memory)
        before = snapshot.read_bytes()
        class Healing(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'reasoning' and not any(p['success_experiences'] or p['failure_experiences'] for p in payload['reference_experiences']):
                    value['etiology'] = '氟斑牙'
                return value
        client = Healing(('finish',))
        result = validate_experiences(0, args, cases, split, config, client)
        self.assertTrue(result['passed'])
        self.assertEqual(result['activated'], [ref])
        self.assertEqual(snapshot.read_bytes(), before)
        pointer = read(args.output / 'history/memory/current.json')
        with contextlib.closing(OfflineMemory(pointer['snapshot'])) as frozen:
            self.assertEqual(frozen.experiences.rows()[0]['status'], 'active')
            self.assertEqual(frozen.library.db.execute('SELECT COUNT(*) FROM cases').fetchone()[0], 1)
        calls = len(client.calls)
        receipt = Path(result['receipt'])
        receipt.unlink()  # recovery from commit-before-receipt crash window
        self.assertEqual(validate_experiences(0, args, cases, split, config, client), result)
        self.assertEqual(len(client.calls), calls)
        for _, payload, _ in client.calls:
            self.assertNotIn('reference_labels', payload)
            self.assertNotIn('labels', payload)

    def test_bad_new_revision_does_not_replace_previous_active_experience(self):
        memory = self.f.seed_library(1)
        old = self.propose(memory, lesson='good')
        with memory.library.transaction():
            memory.experiences.promote([old], 'old-validation', fixture.verified_details([old]))
        new = self.propose(memory, lesson='bad')
        args, cases, split, config, _ = self.validation_setup(memory)
        class Poisoned(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'reasoning' and any(e['summary'] == 'bad' for p in payload['reference_experiences'] for e in [*p['success_experiences'], *p['failure_experiences']]):
                    value['etiology'] = '氟斑牙'
                return value
        result = validate_experiences(0, args, cases, split, config, Poisoned(('finish',)))
        self.assertFalse(result['passed'])
        self.assertTrue(result['regressions'])
        pointer = read(args.output / 'history/memory/current.json')
        with contextlib.closing(OfflineMemory(pointer['snapshot'])) as frozen:
            self.assertEqual([(r['version'], r['status']) for r in frozen.experiences.rows()], [(1, 'active'), (2, 'candidate')])
            self.assertEqual(frozen.retrieve(public_case(self.rows[0], 'history'), ['乳白色区域'])[0]['experiences'][0]['version'], old['version'])

    def test_candidate_with_validation_ancestry_is_rejected_before_model_call(self):
        memory = self.f.seed_library(1)
        self.propose(memory, lineage=['100', '1'])
        args, cases, split, config, _ = self.validation_setup(memory)
        client = fixture.ScriptedClient(('finish',))
        with self.assertRaisesRegex(ValueError, 'Validation leakage'):
            validate_experiences(0, args, cases, split, config, client)
        self.assertEqual(client.calls, [])

    def test_failed_cases_revisit_with_versions_and_resume_without_repeated_calls(self):
        class Wrong(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'reasoning' and not payload.get('mode'):
                    value['etiology'] = '氟斑牙'
                return value
        client = Wrong(('finish',))
        args = ['--workbook', str(self.path / 'label.xlsx'), '--images', str(self.path / 'pic'),
                '--output', str(self.path / 'round-run'), '--experience-rounds', '2', '--limit', '2']
        with patch('offline_run.ModelClient', return_value=client):
            self.assertEqual(main('train', args), 0)
            n = len(client.calls)
            self.assertEqual(main('train', args), 0)
            self.assertEqual(len(client.calls), n)
        root = self.path / 'round-run/history'
        summary = read(root / 'train/summary.json')
        self.assertEqual(len(summary['experience_rounds']), 2)
        pointer = read(root / 'memory/current.json')
        with contextlib.closing(OfflineMemory(pointer['snapshot'])) as frozen:
            values = [json.loads(r[0]) for r in frozen.library.db.execute('SELECT payload FROM cases')]
            self.assertEqual([v['version'] for v in values], [2, 2])
            self.assertTrue(all(e['kind'] == 'correction' for e in frozen.experiences.rows()))
            self.assertFalse(any(e['status'] == 'active' for e in frozen.experiences.rows()))
        heldout = set(read(self.path / 'round-run/split.json')['experience']['validation'])
        self.assertFalse(heldout.intersection(v['source_case_id'] for v in values))

    def test_offline_audit_failure_never_publishes_partial_candidate_or_scores(self):
        class BrokenAudit(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                if payload.get('mode') == 'experience_audit':
                    raise RuntimeError('synthetic offline audit failure')
                return super().complete(stage, instruction, payload, images)
        args = ['--workbook', str(self.path / 'label.xlsx'), '--images', str(self.path / 'pic'),
                '--output', str(self.path / 'broken-audit'), '--limit', '1']
        with patch('offline_run.ModelClient', return_value=BrokenAudit(('finish',))):
            self.assertEqual(main('train', args), 1)
        self.assertFalse((self.path / 'broken-audit/history/memory/current.json').exists())
        self.assertTrue(list((self.path / 'broken-audit/history/train').glob('*/failure.json')))

    def test_optional_teacher_only_receives_completed_source_cases(self):
        execution = fixture.ScriptedClient(('finish',))
        teacher = fixture.ScriptedClient(('finish',))
        args = ['--workbook', str(self.path / 'label.xlsx'), '--images', str(self.path / 'pic'),
                '--output', str(self.path / 'teacher-run'), '--limit', '1', '--experience-rounds', '1',
                '--experience-model', 'strong-offline-model']
        with patch('offline_run.ModelClient', side_effect=[execution, teacher]):
            self.assertEqual(main('train', args), 0)
        self.assertTrue(teacher.calls)
        self.assertTrue(all(p.get('mode') in ('experience_write', 'experience_audit') for _, p, _ in teacher.calls))
        self.assertFalse(any('reference_labels' in p for _, p, _ in execution.calls))
        self.assertTrue(all('reference_labels' in p for _, p, _ in teacher.calls))

    def test_extending_partial_source_run_revalidates_the_expanded_candidate_batch(self):
        client = fixture.ScriptedClient(('finish',))
        args = ['--workbook', str(self.path / 'label.xlsx'), '--images', str(self.path / 'pic'),
                '--output', str(self.path / 'extend-run'), '--experience-rounds', '1']
        with patch('offline_run.ModelClient', return_value=client):
            self.assertEqual(main('train', [*args, '--limit', '1']), 0)
            first = read(self.path / 'extend-run/history/train/summary.json')['experience_rounds'][0]['validation']
            self.assertEqual(main('train', [*args, '--limit', '2']), 0)
            second = read(self.path / 'extend-run/history/train/summary.json')['experience_rounds'][0]['validation']
        self.assertNotEqual(first['source_scope'], second['source_scope'])
        self.assertTrue(Path(first['receipt']).exists())
        self.assertTrue(Path(second['receipt']).exists())
        self.assertGreater(len(second['candidate_refs']), len(first['candidate_refs']))


if __name__ == '__main__':
    unittest.main()
