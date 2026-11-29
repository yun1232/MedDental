"""Four-agent inference with cumulative evidence and episode-local memory feedback."""
import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageOps
from batch_data import INPUT_FIELDS
from agents import (VISUAL, RETRIEVAL, REASON, AUDIT,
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


def accumulate_visual(previous, analysis, step, images):
    """Retain verified observations unless explicitly retracted, with stable provenance."""
    previous = previous or {'observations': [], 'retracted_evidence': [], 'sources': []}
    removed = set(analysis['retractions'])
    active = [dict(o) for o in previous['observations'] if o['evidence_id'] not in removed]
    retired = [*previous['retracted_evidence'],
               *[{**o, 'retracted_step': step} for o in previous['observations'] if o['evidence_id'] in removed]]
    known = {(o['image_id'], o['finding'], tuple(o['box'])) for o in active}
    next_id = 1 + max((int(o['evidence_id'].split('-')[1]) for o in [*active, *retired]), default=0)
    for observation in analysis['observations']:
        key = (observation['image_id'], observation['finding'], tuple(observation['box']))
        if key not in known:
            active.append({**observation, 'evidence_id': f'evidence-{next_id}', 'first_step': step})
            next_id += 1
            known.add(key)
    sources = {i['id']: i for i in previous['sources']}
    sources.update({i['id']: {k: v for k, v in i.items() if k != 'path'} for i in images})
    return {**analysis, 'observations': active, 'retracted_evidence': retired, 'sources': list(sources.values())}


def next_route(reasoning, audit, visual, threshold=0.75):
    # Visual gaps remain the highest priority even if diagnostic review approves.
    kinds = {u['kind'] for u in reasoning['uncertainties']}
    if audit['decision'] == 'visual' or 'visual' in kinds or visual['conflicts'] or visual['uncertainties']:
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
    if not 1 <= len(case['images']) <= 3 or not 1 <= max_rounds <= 12:
        raise ValueError('Use one to three originals and one to twelve inference rounds')
    if not 1 <= top_k <= recall_k <= 20:
        raise ValueError('Use 1 <= top_k <= recall_k <= 20')
    episode_id = episode_id or case['id']
    memory.begin_episode(episode_id)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    originals = []
    for index, image in enumerate(case['images']):
        path = directory / f'original-{index}.png'
        with Image.open(image['path']) as source:
            normalized = ImageOps.exif_transpose(source).convert('RGB')
            if normalized.width * normalized.height > 20_000_000:
                raise ValueError('Image exceeds 20 megapixels')
            normalized.save(path, format='PNG')
        originals.append({'id': 'original-' + str(index), 'kind': 'original', 'path': str(path), 'image_index': index})
    steps, views, visual_passes, retrievals = [], [], [], []
    seen, known_findings, stale = set(), set(), 0
    context, current_visual, result, audit = [], None, None, None

    def current_images():
        return [*originals, *([{k: v for k, v in views[-1].items() if k != 'memory_ids'}] if views else [])]

    def inspect(step, questions):
        nonlocal current_visual, stale
        images = current_images()
        analysis = visual_result(client.complete('visual', VISUAL,
            {'patient_text': case['text'], 'previous_visual': current_visual,
             'focus_questions': questions, 'round': step + 1}, images), {i['id'] for i in images}, current_visual)
        new = set(findings(analysis)) - known_findings
        stale = stale + 1 if step and not new and not analysis['retractions'] else 0
        known_findings.update(findings(analysis))
        current_visual = accumulate_visual(current_visual, analysis, step, images)
        visual_passes.append({'step': step, 'input_view': views[-1]['id'] if views else None,
                              'delta': analysis, 'result': current_visual})
        return current_visual

    def retrieve(task, questions, step):
        # Re-query the entire eligible library using feedback-adjusted scores every time.
        packets = memory.retrieve(case, findings(current_visual), gaps=questions, top_k=recall_k)
        memory.delivered(packets, episode_id)
        visible = [{k: v for k, v in p.items() if k != '_images'} for p in packets]
        payload = {'task': 'context', 'patient_text': case['text'], 'visual_analysis': current_visual,
                   'reasoning': result, 'review': audit, 'questions': questions, 'candidates': visible,
                   'round': step + 1, 'selected_limit': top_k}
        response = client.complete('retrieval', RETRIEVAL, payload, current_images())
        related, action = retrieval_result(response, packets, len(originals), top_k=top_k)
        if task == 'visual':
            # Region planning sees only the reranked winners, and all their available originals.
            selected = {p['case_id'] for p in related}
            images = current_images()
            for packet in packets:
                if packet['case_id'] not in selected:
                    continue
                for index, prior in enumerate(packet['_images']):
                    if Path(prior['path']).is_file():
                        path = directory / f'historical-{packet["case_id"]}-{index}.png'
                        with Image.open(prior['path']) as source:
                            ImageOps.exif_transpose(source).convert('RGB').save(path, format='PNG')
                        images.append({'id': f'historical-{packet["case_id"]}-{index}',
                                       'kind': 'historical_reference', 'case_id': packet['case_id'],
                                       'image_index': index, 'path': str(path)})
            action = region_result(client.complete('retrieval', RETRIEVAL,
                {**payload, 'task': 'visual', 'candidates': related}, images), related, len(originals))
        retrievals.append({'step': step, 'task': task, 'questions': questions,
                           'candidate_ids': [p['case_id'] for p in packets], 'related_cases': related,
                           'selected_ids': [p['case_id'] for p in related], 'reranking': response['cases'],
                           'action': action})
        return related, action

    baseline = inspect(0, [])
    context, _ = retrieve('context', [], 0)
    stop, blockers = 'round_budget', []
    for step in range(max_rounds):
        images = current_images()
        result = reasoning_result(client.complete('reasoning', REASON,
            {'patient_text': case['text'], 'visual_analysis': current_visual, 'related_cases': context,
             'previous_reasoning': result, 'review_feedback': audit, 'round': step + 1,
             'remaining_rounds': max_rounds - step - 1}, images),
             {o['image_id'] for o in current_visual['observations']} | {i['id'] for i in images}
             | {p['case_id'] for p in context})
        guidance_cases = {}
        for view in views:
            for retrieval in retrievals:
                if retrieval['step'] == view['inference_step'] and retrieval['task'] == 'visual':
                    for packet in retrieval['related_cases']:
                        if packet['case_id'] in view['memory_ids']:
                            guidance_cases[packet['case_id']] = packet
        review_ids = {p['case_id'] for p in context} | guidance_cases.keys()
        audit = audit_result(client.complete('review', AUDIT,
            {'patient_text': case['text'], 'visual_analysis': current_visual, 'related_cases': context,
             'reasoning': result, 'round': step + 1, 'confidence_threshold': threshold,
             'region_guidance_cases': list(guidance_cases.values()),
             'previous_region_guidance': [{k: v for k, v in view.items() if k != 'path'} for view in views]}, images),
             review_ids)
        model_review = audit
        score_updates = memory.assess(episode_id, audit['memory_assessments'], step)
        route = next_route(result, audit, current_visual, threshold)
        guard = None
        if route == 'reasoning' and audit['decision'] == 'approve':
            guard = '审查通过但置信度不足或预测为空：请解释原因并明确视觉、病例、推理或临床信息缺口，不能仅提高自报置信度。'
            audit = {**audit, 'decision': 'reasoning', 'requests': [guard], 'reason': guard}
        steps.append({'step': step, 'input_view': views[-1]['id'] if views else None,
                      'visual_pass': len(visual_passes) - 1, 'retrieval_pass': len(retrievals) - 1,
                      'delivered_memories': [p['case_id'] for p in context], 'score_updates': score_updates,
                      'delivered_experiences': [{'id': e['id'], 'version': e['version']} for p in context for e in p.get('experiences', [])],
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
                                       *audit['requests'], *audit['conflicts'], *current_visual['conflicts'],
                                       *current_visual['uncertainties']]))
        if route == 'visual':
            if stale >= 2:
                stop = 'no_new_evidence'
                break
            context, action = retrieve('visual', questions, step + 1)
            if action['type'] == 'none':
                blockers.append(action['reason'])
                stop = 'unresolved'
                break
            view = make_view(originals, action, directory, step + 1)
            signature = (view['kind'], view['image_index'], tuple(view['pixel_box']))
            if signature in seen:
                Path(view['path']).unlink()
                stop = 'repeated_view'
                break
            seen.add(signature)
            view['guidance_experiences'] = [{'id': e['id'], 'version': e['version']} for packet in context
                                            if packet['case_id'] in view['memory_ids']
                                            for e in packet.get('experiences', [])]
            views.append(view)
            inspect(step + 1, questions)
            context, _ = retrieve('context', questions, step + 1)
        elif route == 'retrieve':
            context, _ = retrieve('context', questions, step + 1)
        # A reasoning-only correction reuses evidence and the selected cases.
    final = {**result, 'observations': findings(current_visual), 'visual_summary': current_visual['summary'],
             'visual_evidence': current_visual['observations'], 'uncertainty_details': result['uncertainties'],
             'uncertainties': list(dict.fromkeys([*(u['question'] for u in result['uncertainties']),
                                                  *current_visual['conflicts'], *current_visual['uncertainties'], *blockers,
                                                  *(audit['conflicts'] if audit['decision'] != 'approve' else []),
                                                  *(audit['requests'] if audit['decision'] != 'approve' else [])]))}
    if stop != 'resolved' and not final['uncertainties']:
        final['uncertainties'] = ['未达到收敛条件：' + stop]
    assessments = memory.commit_feedback(episode_id) if persist_feedback else list(memory.assessments.values())
    return {'case_id': case['id'], 'episode_id': episode_id, 'status': stop, 'baseline': baseline, 'steps': steps,
            'visual_passes': visual_passes, 'retrievals': retrievals, 'views': views,
            'final': final, 'rounds': len(steps), 'memory_assessments': assessments,
            'memory_feedback_persisted': memory.writable and persist_feedback, 'recall_k': recall_k, 'top_k': top_k}
