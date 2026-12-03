"""Four-role offline harvesting and source-independent validation admission.

Reference: RuiyiYang01/mage-alg (27ae03f), success/failure harvest and validation.
No source code is copied; no extra online agent, graph backend, or weight training.
"""
from pathlib import Path
from agents import DATA_RULE, fields, text, strings
from evaluation import agreed, quality

WRITE = DATA_RULE + '''你是推理智能体，处于本例推理已结束后的离线经验整理模式。此时reference_labels仅用于训练经验整理，不能倒推不存在的图像事实。依据已完成轨迹、视觉智能体的累计证据和实际病例引用，提炼一条可迁移的精炼经验，不输出隐含思维链。kind由系统指定。success说明哪些证据/操作有效；correction说明错误或未解决环节、应核查的证据及纠正方法。答案匹配标签不证明依据正确；未知病因推导或临床事实仍未知。必须填写problem（本例真实问题）、operation（有效或错误操作/拟议改法）、result（实际结果，拟议方法尚未执行时明确未验证）。source_verification为observed或proposed：observed必须有completed_operations支持，operation_ids引用其中ID；尚未执行的纠正方法必须proposed，不能把参考标签当成已验证操作。conditions明确适用条件，limitations必须说明局限。evidence_ids只能引用evidence_catalog，不能引用已撤回证据。不要把某病例标签概括成所有相似外观病例的答案。仅返回JSON：{"kind":"success|correction","lesson":"精炼经验与纠正方式","conditions":["适用条件"],"limitations":["限制"],"evidence_ids":["evidence-1"],"failure_stage":"none|visual|retrieval|reasoning|clinical|mixed","problem":"具体问题","operation":"具体操作或拟议改法","result":"实际结果或未验证说明","source_verification":"observed|proposed","operation_ids":["step:0"]}。success的failure_stage必须none；correction不能none。'''
AUDIT = DATA_RULE + '''你是审查智能体，处于训练病例结束后的离线经验审查模式。检查candidate的问题—操作—结果是否与completed_operations和证据一致，是否过度概括、是否把参考标签误当视觉事实。source_verification=observed必须对应真实执行记录；拟议纠错只能标proposed。成功经验必须结论匹配且证据支持；纠错经验必须指出实际错误/缺口并给出有条件的纠正方法。不得因知道答案而编造定位、病史或医生推导。approve仅代表来源审查通过，之后仍需其他病例的独立验证；否则reject，或用revise要求改写。evidence_ids引用candidate中的支持证据。另对actual_memory_ids每条恰好给出贡献feedback，复核在线临时评价：helpful/not_helpful必须引用本例evidence_catalog中具体证据，不因整体预测对错而奖惩所有记忆；不明确用uncertain。初筛但未实际采用的病例不能评价。仅返回：{"decision":"approve|revise|reject","reason":"依据或修改要求","evidence_ids":["evidence-1"],"feedback":[{"case_id":"实际采用病例ID","verdict":"helpful|not_helpful|uncertain","reason":"具体贡献依据","evidence_ids":["evidence-1"]}]}。'''


def evidence_catalog(visible, episode):
    catalog = {o['evidence_id']: {'id': o['evidence_id'], 'finding': o['finding'],
                                'image_id': o['image_id'], 'box': o['box']}
               for o in episode['final']['visual_evidence']}
    for name, value in visible['text'].items():
        if value not in ('未记录', '不明', '未知', '/', ''):
            catalog['text:' + name] = {'id': 'text:' + name, 'finding': value, 'field': name}
    return catalog


def used_memories(episode):
    return set(p for s in episode['steps'] for p in s['delivered_memories']) | {
        p for v in episode['views'] for p in v['memory_ids']}


def draft_result(value, kind, catalog, operations):
    fields(value, 'kind lesson conditions limitations evidence_ids failure_stage problem operation result source_verification operation_ids', 'experience draft')
    if value['kind'] != kind:
        raise ValueError('Experience kind disagrees with completed-case outcome')
    text(value['lesson'], 'experience lesson')
    for name in ('problem', 'operation', 'result'):
        text(value[name], name)
        if len(value[name]) > 1200:
            raise ValueError('Experience problem/operation/result must be compact')
    strings(value['operation_ids'], 'operation IDs')
    if len(set(value['operation_ids'])) != len(value['operation_ids']) or not set(value['operation_ids']).issubset(operations):
        raise ValueError('Experience cites absent operations')
    if value['source_verification'] not in ('observed', 'proposed'):
        raise ValueError('Invalid experience source verification')
    if (value['source_verification'] == 'observed' and not value['operation_ids']) or (kind == 'success' and value['source_verification'] != 'observed'):
        raise ValueError('Observed/success experience needs an actual source operation')
    for key in ('conditions', 'limitations', 'evidence_ids'):
        strings(value[key], key)
        if not value[key]:
            raise ValueError('Experience needs conditions, limitations and grounded evidence')
    if not set(value['evidence_ids']).issubset(catalog) or len(set(value['evidence_ids'])) != len(value['evidence_ids']):
        raise ValueError('Experience cites absent/retracted evidence')
    stage = value['failure_stage']
    if stage not in ('none', 'visual', 'retrieval', 'reasoning', 'clinical', 'mixed') or (stage == 'none') != (kind == 'success'):
        raise ValueError('Invalid experience failure stage')
    return value


def review_result(value, draft, actual_ids, catalog):
    fields(value, 'decision reason evidence_ids feedback', 'offline experience review')
    if value['decision'] not in ('approve', 'revise', 'reject'):
        raise ValueError('Invalid experience review decision')
    text(value['reason'], 'experience review reason')
    strings(value['evidence_ids'], 'review evidence')
    if not set(value['evidence_ids']).issubset(draft['evidence_ids']):
        raise ValueError('Experience review cites unsupported evidence')
    if value['decision'] == 'approve' and not value['evidence_ids']:
        raise ValueError('Experience approval needs source evidence')
    rows = value['feedback']
    if not isinstance(rows, list) or len(rows) != len(actual_ids):
        raise ValueError('Offline feedback must cover exactly actually used memories')
    seen = set()
    for item in rows:
        fields(item, 'case_id verdict reason evidence_ids', 'grounded memory feedback')
        text(item['case_id'], 'feedback case ID')
        if item['case_id'] not in actual_ids or item['case_id'] in seen:
            raise ValueError('Offline review assesses unselected/repeated memory')
        seen.add(item['case_id'])
        if item['verdict'] not in ('helpful', 'not_helpful', 'uncertain'):
            raise ValueError('Invalid memory contribution verdict')
        text(item['reason'], 'feedback reason')
        strings(item['evidence_ids'], 'feedback evidence IDs')
        if not set(item['evidence_ids']).issubset(catalog) or (item['verdict'] != 'uncertain' and not item['evidence_ids']):
            raise ValueError('Clear contribution feedback needs real source evidence')
    return value


def harvest(visible, labels, episode, memory, client, directory, dataset_hash, iteration):
    """Labels enter only here, after the entire source-case inference has finished."""
    if not memory.writable:
        raise ValueError('Only training source cases may generate experiences')
    catalog = evidence_catalog(visible, episode)
    if not catalog:
        return {'status': 'no_grounded_evidence', 'refs': [], 'feedback': []}
    kind = 'success' if agreed(episode, labels) else 'correction'
    actual = used_memories(episode)
    packets = {p['case_id']: p for r in episode['retrievals'] for p in r['related_cases'] if p['case_id'] in actual}
    lineage_ids = {visible['id']}
    lineage_hashes = {i['sha256'] for i in visible['images']}
    lineage_experiences = set()
    for packet in packets.values():
        if packet.get('source_case_id'):
            lineage_ids.add(packet['source_case_id'])
        lineage_hashes.update(packet.get('source_image_hashes', []))
        lineage_experiences.update((e['id'], e['version']) for e in packet.get('experiences', []))
    for row in memory.experiences.rows():
        if (row['id'], row['version']) in lineage_experiences:
            lineage_ids.update(row['lineage_case_ids'])
            lineage_hashes.update(row['lineage_image_hashes'])
    operations = {'step:' + str(s['step']): {'id': 'step:' + str(s['step']), 'type': 'reasoning',
                  'result': s['result'], 'review': {k: s['review'][k] for k in ('decision', 'reason')}}
                  for s in episode['steps']}
    operations.update({'view:' + v['id']: {'id': 'view:' + v['id'], 'type': v['kind'],
                       'guidance_region': v.get('guidance_region'),
                       'result': next(p['result'] for p in episode['visual_passes'] if p['input_view'] == v['id'])}
                       for v in episode['views']})
    payload = {'mode': 'experience_write', 'kind': kind, 'patient_text': visible['text'],
               'evidence_catalog': list(catalog.values()), 'visual_summary': episode['final']['visual_summary'],
               'completed_prediction': episode['final'], 'source_status': episode['status'],
               'reference_labels': labels, 'actual_reference_cases': list(packets.values()),
               'actual_memory_ids': sorted(actual), 'region_history': episode['views'],
               'completed_operations': list(operations.values())}
    images = [{'id': 'original-0', 'kind': 'original', 'path': str(Path(directory) / 'original-0.png')}]
    images += [{k: v for k, v in view.items() if k != 'memory_ids'} for view in episode['views']]
    attempts, refs = [], []
    final_review = None
    for attempt in range(2):
        draft = draft_result(client.complete('reasoning', WRITE, payload, images), kind, catalog, operations)
        stored = {**draft, 'source_case_id': visible['id'], 'dataset_hash': dataset_hash,
                  'iteration': iteration, 'episode_id': episode['episode_id'],
                  'lineage_case_ids': sorted(lineage_ids), 'lineage_image_hashes': sorted(lineage_hashes),
                  'evidence': [catalog[e] for e in draft['evidence_ids']]}
        ref = memory.experiences.propose(stored, episode['episode_id'] + f':attempt-{attempt}')
        review = review_result(client.complete('review', AUDIT,
            {**payload, 'mode': 'experience_audit', 'candidate': draft}, images), draft, actual, catalog)
        memory.experiences.decide(ref, review['decision'] == 'approve',
                                  episode['episode_id'] + f':attempt-{attempt}', review)
        attempts.append({'draft': draft, 'review': review, 'reference': ref})
        final_review = review
        if review['decision'] == 'approve':
            refs.append({'id': ref['id'], 'version': ref['version']})
            break
        if review['decision'] != 'revise':
            break
        payload = {**payload, 'previous_draft': draft, 'revision_request': review['reason']}
    # Visual novelty was judged against the previous summary and the actual regions.
    # A later label-informed experience audit must not replace that observation-based score.
    visual_ids = {r['case_id'] for batch in episode.get('visual_reviews', [])
                  for r in batch['review']['assessments']}
    confirmed = [r for r in final_review['feedback'] if r['case_id'] not in visual_ids]
    confirmed += [r for r in memory.assessments.values() if r['case_id'] in visual_ids]
    feedback = memory.confirm_feedback(episode['episode_id'], confirmed)
    return {'status': final_review['decision'], 'kind': kind, 'refs': refs, 'attempts': attempts, 'feedback': feedback}


def admission(baseline, candidate, labels, min_gain=1):
    """Paired gate: no per-case target/resolution regression and >=N strict repairs."""
    if not baseline or set(baseline) != set(candidate) or set(baseline) != set(labels):
        return {'passed': False, 'reason': 'incomplete_validation', 'repairs': [], 'regressions': []}
    repairs, regressions = [], []
    for cid in baseline:
        a, b = quality(baseline[cid], labels[cid]), quality(candidate[cid], labels[cid])
        if any(new < old for old, new in zip(a, b)):
            regressions.append(cid)
        if agreed(candidate[cid], labels[cid]) and not agreed(baseline[cid], labels[cid]):
            repairs.append(cid)
    passed = not regressions and len(repairs) >= min_gain
    return {'passed': passed, 'reason': 'improved_without_regression' if passed else 'no_verified_gain_or_regression',
            'repairs': repairs, 'regressions': regressions}
