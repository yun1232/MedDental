"""Problem-oriented memory, grounded applicability, recovery and individual admission."""
from copy import deepcopy
import contextlib
import hashlib
import unittest

import test_offline as fixture
import test_experience as learning_fixture
from agents import experience_summary_result, retrieval_result
from batch_data import public_case
from experience_learning import draft_result, harvest
from memory_usage import experience_reference, usage_trace
from offline_memory import OfflineMemory
from offline_run import backup, read, validate_experiences
from vision_loop import run_episode


class MemoryV9Tests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OfflineTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.path, self.rows = self.f.path, self.f.rows

    def propose(self, memory, source='100', lesson='useful-rule', problem='局部纹理冲突'):
        value = {'source_case_id': source, 'kind': 'success', 'dataset_hash': 'dataset',
            'episode_id': lesson, 'iteration': 0, 'lesson': lesson,
            'problem': problem, 'operation': '核查局部纹理', 'result': 'SOURCE_RESULT_SECRET',
            'source_verification': 'observed', 'operation_ids': ['step:0'],
            'conditions': ['局部图像可见'], 'limitations': ['不能补出缺失检查'],
            'failure_stage': 'none', 'evidence_ids': ['evidence-1'],
            'evidence': [{'id': 'evidence-1', 'finding': '乳白色区域', 'image_id': 'original-0', 'box': []}],
            'lineage_case_ids': [source], 'lineage_image_hashes': []}
        ref = memory.experiences.propose(value, lesson)
        memory.experiences.decide(ref, True, lesson, {'reason': 'grounded fixture'})
        return {'id': ref['id'], 'version': ref['version']}

    def test_clinical_facts_keep_visible_fields_and_provenance_separate_from_vision(self):
        memory = self.f.empty_memory()
        visible = public_case(self.rows[0], 'clinical')
        ep = run_episode(visible, fixture.ScriptedClient(('finish',)), memory, self.path / 'clinical')
        memory.remember({**visible, 'labels': self.rows[0]['labels']}, ep, 'dataset')
        stored = memory.library.published('train-1', 1)
        facts = {f['field']: f for f in stored['patient_facts']}
        self.assertEqual(set(facts), set(visible['text']))
        self.assertEqual({k: v['value'] for k, v in facts.items()}, visible['text'])
        self.assertTrue(all(f['source'] == 'patient_text' and f['source_ref'] == stored['source_ref'] for f in facts.values()))
        self.assertEqual(set(stored['regions'][0]), {'finding', 'image_id', 'box'})
        indexed = memory.library.records('experience')[0]['search_text']
        self.assertIn(visible['text']['质地'], indexed)
        self.assertNotIn(self.rows[0]['labels']['治疗方案'], indexed)
        self.assertNotIn('DO_NOT_SEND_BORDER', indexed)
        packets = memory.retrieve(public_case(self.rows[1], 'clinical'), ['乳白色区域'])
        response = fixture.ScriptedClient(('finish',)).complete('retrieval', '',
            {'task': 'context', 'candidates': packets, 'round': 1}, [])
        response['cases'][0]['source_evidence'] = [visible['text']['质地']]
        self.assertEqual(len(retrieval_result(response, packets, 1)[0]), 1)

    def test_remember_refuses_hidden_targets_in_patient_facts(self):
        memory = self.f.empty_memory()
        visible = public_case(self.rows[0], 'history')
        ep = run_episode(visible, fixture.ScriptedClient(('finish',)), memory, self.path / 'bad-facts')
        visible['text']['病因'] = 'hidden'
        with self.assertRaisesRegex(ValueError, 'allowlist'):
            memory.remember({**visible, 'labels': self.rows[0]['labels']}, ep, 'dataset')
        self.assertEqual(memory.library.db.execute('SELECT COUNT(*) FROM cases').fetchone()[0], 0)

    def test_harvest_links_problem_operation_result_to_completed_operations(self):
        memory = self.f.empty_memory()
        visible = public_case(self.rows[0], 'history')
        client = fixture.ScriptedClient(('finish',))
        directory = self.path / 'harvest'
        ep = run_episode(visible, client, memory, directory, persist_feedback=False)
        result = harvest(visible, self.rows[0]['labels'], ep, memory, client, directory, 'dataset', 0)
        draft = result['attempts'][0]['draft']
        self.assertEqual(draft['source_verification'], 'observed')
        self.assertEqual(draft['operation_ids'], ['step:0'])
        self.assertTrue(all(draft[k] for k in ('problem', 'operation', 'result')))
        for mutation in ('missing_operation', 'proposed_success'):
            bad = deepcopy(draft)
            if mutation == 'missing_operation':
                bad['operation_ids'] = ['invented']
            else:
                bad['source_verification'] = 'proposed'
            with self.assertRaises(ValueError):
                draft_result(bad, 'success', {i: {} for i in draft['evidence_ids']}, {'step:0': {}})
        directory = self.path / 'correction'
        ep = run_episode(visible, client, memory, directory, persist_feedback=False, episode_id='correction')
        ep['final']['etiology'] = 'wrong'
        corrected = harvest(visible, self.rows[0]['labels'], ep, memory, client, directory, 'dataset', 1)
        self.assertEqual(corrected['attempts'][0]['draft']['source_verification'], 'proposed')

    def test_problem_recall_exposes_only_active_or_explicit_preview_experiences(self):
        memory = self.f.seed_library(1)
        ref = self.propose(memory)
        current = public_case(self.rows[0], 'history')
        current['text']['既往史'] = '未知'
        self.assertEqual(memory.retrieve(current, ['不同描述'], gaps=['局部纹理冲突']), [])
        memory.candidate_refs = [ref]
        preview = memory.retrieve(current, ['不同描述'], gaps=['局部纹理冲突'])
        self.assertEqual(preview[0]['experiences'][0]['id'], ref['id'])
        self.assertGreater(preview[0]['problem_score'], 0)
        memory.candidate_refs = []
        memory.experiences.promote([ref], 'fixture', fixture.verified_details([ref]))
        self.assertEqual(len(memory.retrieve(current, ['不同描述'], gaps=['局部纹理冲突'])), 1)
        self.assertEqual(memory.retrieve(current, ['SOURCE_RESULT_SECRET']), [])
        blocked = public_case(self.rows[0], 'history')
        blocked['id'] = '100'
        blocked['text']['既往史'] = '未知'
        self.assertEqual(memory.retrieve(blocked, ['不同描述'], gaps=['局部纹理冲突']), [])

    def test_legacy_experience_does_not_invent_source_operation(self):
        memory = self.f.seed_library(1, reasoning_experiences=True)
        item = memory.retrieve(public_case(self.rows[0], 'history'), ['乳白色区域'])[0]['experiences'][0]
        self.assertEqual(item['source_verification'], 'legacy_unknown')
        self.assertEqual(item['operation'], '')

    def test_irrelevant_experience_can_be_skipped_without_changing_reasoner_input_shape(self):
        memory = self.f.seed_library(1, reasoning_experiences=True)
        class Skip(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'retrieval' and payload.get('task') == 'experience_summary':
                    for row in value['cases']:
                        row['skipped_experiences'] = [{'experience_id': e['experience_id'], 'reason': '当前条件不满足'}
                            for e in row['success_experiences']]
                        row['success_experiences'] = []
                return value
        client = Skip(('finish',))
        ep = run_episode(public_case(self.rows[0], 'history'), client, memory, self.path / 'skip')
        reason = next(p for stage, p, _ in client.calls if stage == 'reasoning')
        self.assertEqual(set(reason), {'patient_text', 'visual_analysis', 'reference_experiences', 'previous_reasoning', 'review_feedback'})
        self.assertEqual(reason['reference_experiences'][0]['success_experiences'], [])
        self.assertEqual(ep['steps'][0]['delivered_experiences'], [])
        self.assertTrue(ep['experience_summaries'][0]['skipped'][0]['experiences'])

    def test_applicability_must_cite_current_evidence_and_preserves_source_conditions(self):
        source = {'case_id': 'case', 'experiences': [{'id': 'e', 'version': 1, 'kind': 'success',
                  'conditions': ['原条件'], 'limitations': ['原限制']}]}
        entry = {'experience_id': 'e', 'summary': '方法', 'applicability': 'applicable',
                 'current_evidence_ids': ['text:既往史'], 'current_limitations': ['当前限制']}
        row = {'case_id': 'case', 'success_experiences': [entry], 'failure_experiences': [], 'skipped_experiences': []}
        evidence = {'text:既往史': {'id': 'text:既往史', 'finding': '当前病史'}}
        result = experience_summary_result({'cases': [row]}, [source], evidence)[0]['success_experiences'][0]
        self.assertEqual(result['conditions'], ['原条件'])
        self.assertEqual(result['limitations'], ['原限制'])
        self.assertEqual(result['current_applicability']['evidence'][0]['finding'], '当前病史')
        for ids in ([], ['historical-evidence']):
            bad = deepcopy(row)
            bad['success_experiences'][0]['current_evidence_ids'] = ids
            with self.assertRaises(ValueError):
                experience_summary_result({'cases': [bad]}, [source], evidence)

    def test_legacy_zero_score_recovers_and_persisted_score_matches_overlay(self):
        memory = self.f.seed_library(1)
        record = memory.library.records('lesion')[0]
        memory.library._ensure_stats(record)
        with memory.library.transaction():
            memory.library.db.execute('UPDATE memory_stats SET decay_score=0')
        memory.begin_episode('recovery')
        packets = memory.retrieve(public_case(self.rows[0], 'history'), ['乳白色区域'])
        self.assertEqual(packets[0]['decay'], .2)
        response = fixture.ScriptedClient(('finish',)).complete('retrieval', '',
            {'task': 'context', 'candidates': packets, 'round': 1}, [])
        self.assertEqual(len(retrieval_result(response, packets, 1)[0]), 1)
        memory.delivered(packets, 'recovery')
        update = memory.assess('recovery', [{'case_id': 'train-100', 'verdict': 'helpful', 'reason': '实际帮助'}], 0)
        memory.commit_feedback('recovery')
        self.assertEqual(update[0]['after'], .3)
        self.assertEqual(memory.library.records('lesion')[0]['stats']['decay_score'], .3)
        with memory.library.transaction():
            memory.library.db.execute('UPDATE memory_stats SET decay_score=10')
        memory.begin_episode('ceiling')
        packets = memory.retrieve(public_case(self.rows[0], 'history'), ['乳白色区域'])
        memory.delivered(packets, 'ceiling')
        memory.assess('ceiling', [{'case_id': 'train-100', 'verdict': 'helpful', 'reason': '实际帮助'}], 0)
        memory.commit_feedback('ceiling')
        self.assertEqual(memory.library.records('lesion')[0]['stats']['decay_score'], 2)

    def test_exploration_recalls_one_less_exposed_relevant_case(self):
        memory = self.f.seed_library(12)
        current = public_case(self.rows[0], 'history')
        memory.begin_episode('explore')
        first = memory.retrieve(current, ['乳白色区域'])
        memory.delivered(first, 'explore')
        second = memory.retrieve(current, ['乳白色区域'])
        self.assertEqual(len(second), 10)
        self.assertEqual(len({p['case_id'] for p in second} - {p['case_id'] for p in first}), 1)

    def test_usage_tracks_delivery_citation_and_effect_separately_and_is_read_only_at_test(self):
        memory = self.f.seed_library(1, reasoning_experiences=True)
        class Citing(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'reasoning':
                    e = payload['reference_experiences'][0]['success_experiences'][0]
                    value['evidence'][0]['source_ids'] = [e['experience_id'] + '@' + str(e['version'])]
                if stage == 'review':
                    for item in value['memory_assessments']:
                        item['verdict'] = 'helpful'
                return value
        current = public_case(self.rows[0], 'history')
        ep = run_episode(current, Citing(('finish',)), memory, self.path / 'usage', persist_feedback=False)
        rows = usage_trace(ep)
        self.assertEqual({r['stage'] for r in rows}, {'recalled', 'selected', 'provided', 'cited', 'effective'})
        self.assertEqual(len([r for r in rows if r['stage'] == 'cited' and r['channel'] == 'experience']), 1)
        memory.record_usage(ep)
        count = memory.library.db.execute('SELECT COUNT(*) FROM memory_usage_events').fetchone()[0]
        memory.record_usage(ep)
        self.assertEqual(memory.library.db.execute('SELECT COUNT(*) FROM memory_usage_events').fetchone()[0], count)
        frozen = self.path / 'frozen.sqlite3'
        backup(memory.path, frozen)
        digest = hashlib.sha256(frozen.read_bytes()).hexdigest()
        with contextlib.closing(OfflineMemory(frozen)) as readonly:
            run_episode(current, Citing(('finish',)), readonly, self.path / 'test-usage')
            with self.assertRaises(ValueError):
                readonly.record_usage(ep)
        self.assertEqual(hashlib.sha256(frozen.read_bytes()).hexdigest(), digest)

    def test_batch_gain_does_not_activate_an_irrelevant_experience(self):
        helper = learning_fixture.ExperienceTests()
        helper.f, helper.path, helper.rows = self.f, self.path, self.rows
        memory = self.f.seed_library(2)
        good = self.propose(memory, source='100', lesson='useful-rule')
        irrelevant = self.propose(memory, source='101', lesson='irrelevant-rule')
        args, cases, split, config, snapshot = helper.validation_setup(memory)
        split['experience']['sources'] = ['100', '101']
        class OneUseful(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'reasoning':
                    rules = [e['summary'] for p in payload['reference_experiences'] for e in p['success_experiences']]
                    value['etiology'] = '龋性白斑' if 'useful-rule' in rules else '氟斑牙'
                return value
        result = validate_experiences(0, args, cases, split, config, OneUseful(('finish',)))
        self.assertTrue(result['passed'])
        self.assertEqual(result['activated'], [good])
        self.assertFalse(result['individual_checks'][experience_reference(irrelevant)]['passed'])
        self.assertTrue(result['subset_gate']['passed'])
        pointer = read(args.output / 'history/memory/current.json')
        with contextlib.closing(OfflineMemory(pointer['snapshot'])) as frozen:
            states = {e['id']: e['status'] for e in frozen.experiences.rows()}
            self.assertEqual(states[good['id']], 'active')
            self.assertEqual(states[irrelevant['id']], 'candidate')

    def test_storage_refuses_activation_with_only_a_batch_pass(self):
        memory = self.f.seed_library(1)
        ref = self.propose(memory)
        with self.assertRaisesRegex(ValueError, 'individual attribution'):
            memory.experiences.promote([ref], 'bad-activation', {'passed': True})
        self.assertEqual(memory.experiences.rows()[0]['status'], 'candidate')

    def test_reasoning_can_cite_current_applicability_evidence_without_new_input_fields(self):
        memory = self.f.seed_library(1, reasoning_experiences=True)
        class CurrentEvidence(fixture.ScriptedClient):
            def complete(self, stage, instruction, payload, images):
                value = super().complete(stage, instruction, payload, images)
                if stage == 'reasoning':
                    value['evidence'][0]['source_ids'] = ['text:既往史', 'visual:0']
                return value
        episode = run_episode(public_case(self.rows[0], 'history'), CurrentEvidence(('finish',)),
                              memory, self.path / 'current-source')
        self.assertEqual(episode['status'], 'resolved')


if __name__ == '__main__':
    unittest.main()
