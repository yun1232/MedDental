"""Four-agent inference with independent case-guided views and compact visual summaries."""
import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageOps
from batch_data import INPUT_FIELDS, fingerprint
from memory_usage import experience_reference
from memory_facts import UNKNOWN
from agents import (VISUAL, VISUAL_SUMMARY, VISUAL_AUDIT, RETRIEVAL, EXPERIENCE_SUMMARY, REASON, AUDIT,
                    observation_key, visual_review_result, guidance_regions, experience_summary_result,
                    visual_result, retrieval_result, region_result, reasoning_result, audit_result)


def make_view(originals, action, directory, step):
    index = action['image_index']
    with Image.open(originals[index]['path']) as image:
        x1, y1, x2, y2 = action['box']
        pixels = [int(x1 * image.width / 1000), int(y1 * image.height / 1000),
                  math.ceil(x2 * image.width / 1000), math.ceil(y2 * image.height / 1000)]
        if pixels[2] - pixels[0] < 2 or pixels[3] - pixels[1] < 2:
            raise ValueError('Selected region must cover at least 2x2 pixels')
        result = image.crop(pixels) if action['type'] == 'crop' else image.copy()
        if action['type'] == 'mask':
            ImageDraw.Draw(result).rectangle((pixels[0], pixels[1], pixels[2] - 1, pixels[3] - 1), fill=(127, 127, 127))
        path = Path(directory) / f'view-{step}-{action["type"]}.png'
        result.save(path, format='PNG')
    return {'id': 'view-' + str(step), 'kind': action['type'], 'path': str(path), 'image_index': index,
            'box': action['box'], 'pixel_box': pixels, 'reason': action['reason'],
            'memory_ids': action['memory_ids'], 'inference_step': step}


def findings(visual):
    return list(dict.fromkeys(item['finding'] for item in visual['observations']))


def next_route(reasoning, audit, visual, threshold=0.75):
    kinds = {u['kind'] for u in reasoning['uncertainties']}
    if audit['decision'] == 'visual' or 'visual' in kinds or visual['uncertainties']:
        return 'visual'
    if audit['decision'] == 'unresolved':
        return 'unresolved'
    if audit['decision'] == 'retrieve' or 'memory' in kinds:
        return 'retrieve'
    if 'clinical' in kinds:
        return 'unresolved'
    if audit['decision'] == 'reasoning' or 'reasoning' in kinds:
        return 'reasoning'
    if reasoning['confidence'] < threshold or not reasoning['etiology'].strip() or not reasoning['treatment'].strip():
        return 'reasoning'
    return 'finish'


def run_episode(case, client, memory, directory, max_rounds=4, threshold=0.75, top_k=3, recall_k=10,
                persist_feedback=True, episode_id=None):
    if set(case) != {'id', 'text', 'images'}:
        raise ValueError('Only the visible case may enter the inference loop; labels are forbidden')
    if not isinstance(case['text'], dict) or set(case['text']) not in [set(v) for v in INPUT_FIELDS.values()]:
        raise ValueError('Patient text must match the history or clinical field allowlist exactly')
    if not case['images'] or not 1 <= max_rounds <= 12:
        raise ValueError('Use an original image and one to twelve inference rounds')
    if not 1 <= top_k <= min(3, recall_k) or recall_k > 20:
        raise ValueError('Use 1 <= top_k <= 3 and top_k <= recall_k <= 20')
    episode_id = episode_id or case['id']
    memory.begin_episode(episode_id)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    # The remaining sibling images stay in case['images'] for split/self-retrieval exclusion.
    path = directory / 'original-0.png'
    with Image.open(case['images'][0]['path']) as source:
        normalized = ImageOps.exif_transpose(source).convert('RGB')
        if normalized.width * normalized.height > 20_000_000:
            raise ValueError('Image exceeds 20 megapixels')
        normalized.save(path, format='PNG')
    originals = [{'id': 'original-0', 'kind': 'original', 'path': str(path), 'image_index': 0}]
    steps, views, visual_passes, retrievals, visual_reviews = [], [], [], [], []
    seen, stale = set(), 0
    context, current_visual, result, audit = [], None, None, None
    visual_contributions = {}
    packet_images = {}
    summary_cache, experience_summaries = {}, []

    def current_images():
        return [*originals, *([{k: v for k, v in views[-1].items()
                               if k not in ('memory_ids', 'guidance_experiences')}] if views else [])]

    def inspect(step, questions, previous, view=None):
        # Each branch is independent: one original, one current region, one previous summary.
        images = [*originals, *([view] if view else [])]
        analysis = visual_result(client.complete('visual', VISUAL,
            {'patient_text': case['text'], 'previous_summary': previous,
             'focus_questions': questions, 'round': step + 1}, images), {i['id'] for i in images})
        visual_passes.append({'step': step, 'input_view': view['id'] if view else None,
                              'mode': 'extract', 'result': analysis})
        return analysis

    def retrieve(questions, step):
        packets = memory.retrieve(case, findings(current_visual), gaps=questions, top_k=recall_k)
        memory.delivered(packets, episode_id)
        packet_images.update({p['case_id']: p['_images'] for p in packets})
        payload = {'task': 'context', 'patient_text': case['text'], 'visual_analysis': current_visual,
                   'reasoning': result, 'review': audit, 'questions': questions,
                   'candidates': [{k: v for k, v in p.items() if k != '_images'} for p in packets],
                   'round': step + 1, 'selected_limit': top_k}
        response = client.complete('retrieval', RETRIEVAL, payload, current_images())
        related, action = retrieval_result(response, packets, 1, top_k=top_k)
        retrievals.append({'step': step, 'task': 'context', 'questions': questions,
                           'candidate_ids': [p['case_id'] for p in packets], 'related_cases': related,
                           'candidate_versions': {p['case_id']: p['version'] for p in packets},
                           'selected_ids': [p['case_id'] for p in related],
                           'reranking': response['cases'], 'action': action})
        return related

    def refine(related, questions, step):
        nonlocal current_visual, stale
        previous = current_visual
        regions, batch_views = [], []
        for packet in related:
            # One selected case owns exactly one plan. It never sees sibling branch outputs.
            stored_regions = guidance_regions(packet)
            if not stored_regions:
                retrievals.append({'step': step, 'task': 'visual', 'questions': questions,
                                   'candidate_ids': [packet['case_id']], 'selected_ids': [packet['case_id']],
                                   'related_cases': [packet],
                                   'action': {'type': 'none', 'image_index': 0, 'box': [],
                                              'reason': '该病例记忆没有已定位的视觉区域，不能生成指导区域',
                                              'memory_ids': [], 'source_region_index': None}})
                continue
            images = list(originals)
            for index, prior in enumerate(packet_images.get(packet['case_id'], [])):
                if Path(prior['path']).is_file():
                    path = directory / f'historical-{packet["case_id"]}-{index}.png'
                    with Image.open(prior['path']) as source:
                        ImageOps.exif_transpose(source).convert('RGB').save(path, format='PNG')
                    images.append({'id': f'historical-{packet["case_id"]}-{index}',
                                   'kind': 'historical_reference', 'case_id': packet['case_id'],
                                   'image_index': index, 'memory_image_id': prior['image_id'], 'path': str(path)})
            action = region_result(client.complete('retrieval', RETRIEVAL,
                {'task': 'visual', 'patient_text': case['text'], 'visual_analysis': previous,
                 'questions': questions, 'candidates': [{'case_id': packet['case_id'],
                                                        'version': packet['version'], 'regions': packet['regions']}],
                 'guidance_regions': stored_regions, 'round': step + 1}, images), [packet], 1)
            if action['type'] != 'none' and action['memory_ids'] != [packet['case_id']]:
                raise ValueError('Each region must be guided by exactly its selected case')
            retrievals.append({'step': step, 'task': 'visual', 'questions': questions,
                               'candidate_ids': [packet['case_id']], 'selected_ids': [packet['case_id']],
                               'related_cases': [packet], 'action': action})
            if action['type'] == 'none':
                continue
            view = make_view(originals, action, directory, len(views) + 1)
            signature = (packet['case_id'], view['kind'], tuple(view['pixel_box']))
            if signature in seen:
                Path(view['path']).unlink()
                continue
            seen.add(signature)
            view['guidance_region'] = {'case_id': packet['case_id'], 'version': packet['version'],
                                       'region_index': action['source_region_index'],
                                       **packet['regions'][action['source_region_index']]}
            view['inference_step'] = step
            view['guidance_experiences'] = [{'id': e['id'], 'version': e['version']}
                                            for e in packet.get('experiences', [])]
            views.append(view)
            batch_views.append(view)
            visual_view = {k: view[k] for k in ('id', 'kind', 'path', 'image_index', 'box', 'pixel_box')}
            analysis = inspect(step, questions, previous, visual_view)
            regions.append({'case_id': packet['case_id'], 'view_id': view['id'],
                            'guidance_region': view['guidance_region'], 'analysis': analysis})
        if not regions:
            return 'repeated_view' if related and any(x['task'] == 'visual' and x['action']['type'] != 'none'
                                                      for x in retrievals if x['step'] == step) else 'no_visual_region'
        review = visual_review_result(client.complete('review', VISUAL_AUDIT,
            {'mode': 'visual_contribution', 'patient_text': case['text'], 'previous_summary': previous,
             'region_results': regions, 'round': step + 1},
            [*originals, *[{k: v for k, v in view.items() if k not in ('memory_ids', 'guidance_experiences')}
                          for view in batch_views]]), regions)
        assessments = [{'case_id': r['case_id'],
                        'verdict': 'helpful' if r['has_new_information'] is True else
                                   'not_helpful' if r['has_new_information'] is False else 'uncertain',
                        'reason': r['reason']} for r in review['assessments']]
        updates = memory.assess(episode_id, assessments, step)
        visual_contributions.update({r['case_id']: r for r in review['assessments']})
        visual_reviews.append({'step': step, 'regions': regions, 'review': review, 'score_updates': updates})
        allowed = list(previous['observations'])
        by_case = {r['case_id']: r for r in regions}
        for row in review['assessments']:
            allowed.extend(by_case[row['case_id']]['analysis']['observations'][i]
                           for i in row['observation_indices'])
        allowed = list({observation_key(o): o for o in allowed}.values())
        current_visual = visual_result(client.complete('visual', VISUAL_SUMMARY,
            {'mode': 'visual_summary', 'patient_text': case['text'], 'previous_summary': previous,
             'region_results': regions, 'visual_review': review, 'allowed_observations': allowed,
             'round': step + 1}, originals),
             {o['image_id'] for o in allowed} | {'original-0'}, allowed_observations=allowed)
        visual_passes.append({'step': step, 'input_view': None, 'mode': 'summary', 'result': current_visual})
        stale = stale + 1 if not any(r['has_new_information'] is True for r in review['assessments']) else 0
        return None

    def summarize_experiences(related):
        # Whitelist source material: no historical observations, boxes, labels or raw predictions.
        candidates = [{'case_id': p['case_id'],
                       'case_applicability': {k: p[k] for k in ('similarities', 'differences', 'applicability')},
                       'experiences': [{k: e[k] for k in ('id', 'version', 'kind', 'lesson',
                                                         'conditions', 'limitations', 'failure_stage',
                                                         'problem', 'operation', 'result', 'source_verification')}
                                       for e in p.get('experiences', [])]} for p in related]
        if not any(p['experiences'] for p in candidates):
            return [{'case_id': p['case_id'], 'success_experiences': [], 'failure_experiences': []}
                    for p in candidates]
        evidence = {'text:' + k: {'id': 'text:' + k, 'finding': v, 'source': 'patient_text', 'field': k}
                    for k, v in case['text'].items() if v not in UNKNOWN}
        evidence.update({'visual:' + str(n): {'id': 'visual:' + str(n), **o, 'source': 'current_visual'}
                         for n, o in enumerate(current_visual['observations'])})
        payload = {'task': 'experience_summary', 'patient_text': case['text'],
                   'visual_analysis': current_visual, 'current_evidence': list(evidence.values()),
                   'questions': list(dict.fromkeys([*current_visual['uncertainties'],
                       *([u['question'] for u in result['uncertainties']] if result else [])])),
                   'candidates': candidates}
        key = fingerprint(payload)
        if key not in summary_cache:
            response = client.complete('retrieval', EXPERIENCE_SUMMARY, payload, originals)
            summaries = experience_summary_result(response, candidates, evidence)
            summary_cache[key] = summaries
            experience_summaries.append({'selected_ids': [p['case_id'] for p in related], 'result': summaries,
                'skipped': [{'case_id': r['case_id'], 'experiences': r['skipped_experiences']}
                            for r in response['cases']]})
        return summary_cache[key]

    baseline = inspect(0, [], None)
    current_visual = baseline
    context = retrieve([], 0)
    # Complete the three independent region passes and their review before diagnosis.
    if context:
        refine(context, baseline['uncertainties'], 0)
    stop, blockers = 'round_budget', []
    for step in range(max_rounds):
        images = current_images()
        experience_context = summarize_experiences(context)
        used_cases = {p['case_id'] for p in experience_context
                      if p['success_experiences'] or p['failure_experiences']}
        provided = [{'id': e['experience_id'], 'version': e['version'], 'case_id': p['case_id']}
                    for p in experience_context for e in [*p['success_experiences'], *p['failure_experiences']]]
        result = reasoning_result(client.complete('reasoning', REASON,
            {'patient_text': case['text'], 'visual_analysis': current_visual,
             'reference_experiences': experience_context, 'previous_reasoning': result,
             'review_feedback': {k: audit[k] for k in ('decision', 'conflicts', 'requests', 'reason')}
                                if audit else None}, originals),
             {o['image_id'] for o in current_visual['observations']} | {'original-0'} | used_cases |
             {experience_reference(e) for e in provided} |
             {'text:' + k for k, v in case['text'].items() if v not in UNKNOWN} |
             {'visual:' + str(n) for n in range(len(current_visual['observations']))})
        # Region contributions have already been scored from visual novelty; do not overwrite them.
        review_ids = used_cases - visual_contributions.keys()
        audit = audit_result(client.complete('review', AUDIT,
            {'patient_text': case['text'], 'visual_analysis': current_visual, 'related_cases': context,
             'reasoning': result, 'reference_experiences': experience_context,
             'round': step + 1, 'confidence_threshold': threshold,
             'assessment_case_ids': sorted(review_ids),
             'visual_contributions': list(visual_contributions.values())}, images), review_ids)
        model_review = audit
        score_updates = memory.assess(episode_id, audit['memory_assessments'], step)
        route = next_route(result, audit, current_visual, threshold)
        guard = None
        if route == 'reasoning' and audit['decision'] == 'approve':
            guard = '审查通过但置信度不足或预测为空：请解释原因并明确视觉、病例、推理或临床信息缺口，不能仅提高自报置信度。'
            audit = {**audit, 'decision': 'reasoning', 'requests': [guard], 'reason': guard}
        steps.append({'step': step, 'input_view': views[-1]['id'] if views else None,
                      'visual_pass': len(visual_passes) - 1, 'retrieval_pass': len(retrievals) - 1,
                      'delivered_memories': [p['case_id'] for p in context if p['case_id'] in used_cases],
                      'selected_memories': [p['case_id'] for p in context], 'score_updates': score_updates,
                      'delivered_experiences': provided,
                      'result': result, 'review': audit, 'model_review': model_review,
                      'confidence_guard': guard, 'route': route})
        if route == 'finish':
            stop = 'resolved'
            break
        if route == 'unresolved':
            blockers.append(audit['reason'])
            stop = 'unresolved'
            break
        if step + 1 == max_rounds:
            break
        questions = list(dict.fromkeys([*(u['question'] for u in result['uncertainties']),
                                       *audit['requests'], *audit['conflicts'], *current_visual['uncertainties']]))
        if route in ('visual', 'retrieve'):
            if route == 'visual' and stale >= 2:
                stop = 'no_new_evidence'
                break
            context = retrieve(questions, step + 1)
            if route == 'visual':
                failure = refine(context, questions, step + 1)
                if failure:
                    blockers.append('没有可执行的新区域：' + failure)
                    stop = failure
                    break
        # A reasoning-only correction reuses the compact summary and selected cases.
    evidence = [{**o, 'evidence_id': f'evidence-{n + 1}'} for n, o in enumerate(current_visual['observations'])]
    final = {**result, 'observations': findings(current_visual), 'visual_summary': current_visual,
             'visual_evidence': evidence, 'uncertainty_details': result['uncertainties'],
             'uncertainties': list(dict.fromkeys([*(u['question'] for u in result['uncertainties']),
                                                  *current_visual['uncertainties'], *blockers,
                                                  *(audit['conflicts'] if audit['decision'] != 'approve' else []),
                                                  *(audit['requests'] if audit['decision'] != 'approve' else [])]))}
    if stop != 'resolved' and not final['uncertainties']:
        final['uncertainties'] = ['未达到收敛条件：' + stop]
    assessments = memory.commit_feedback(episode_id) if persist_feedback else list(memory.assessments.values())
    return {'case_id': case['id'], 'episode_id': episode_id, 'status': stop, 'baseline': baseline,
            'primary_image_index': 0, 'steps': steps, 'visual_passes': visual_passes,
            'visual_reviews': visual_reviews, 'experience_summaries': experience_summaries,
            'retrievals': retrievals, 'views': views,
            'final': final, 'rounds': len(steps), 'memory_assessments': assessments,
            'memory_feedback_persisted': memory.writable and persist_feedback, 'recall_k': recall_k, 'top_k': top_k}
