"""Separate recall, delivery, citation and reviewed contribution without new scores."""


def experience_reference(item):
    return item['id'] + '@' + str(item['version'])


def usage_trace(episode):
    rows, versions = [], {}
    for retrieval in episode['retrievals']:
        versions.update(retrieval.get('candidate_versions', {}))
        versions.update({p['case_id']: p['version'] for p in retrieval['related_cases']})
        if retrieval['task'] != 'context':
            continue
        for stage, key in [('recalled', 'candidate_ids'), ('selected', 'selected_ids')]:
            rows.extend({'stage': stage, 'case_id': cid, 'version': versions.get(cid),
                         'step': retrieval['step']} for cid in retrieval[key])
    for view in episode['views']:
        rows.extend({'stage': 'provided', 'case_id': cid, 'version': versions.get(cid),
                     'channel': 'region', 'view_id': view['id']} for cid in view['memory_ids'])
    for step in episode['steps']:
        citations = {sid for e in step['result']['evidence'] for sid in e['source_ids']}
        for item in step['delivered_experiences']:
            cid = item['case_id']
            row = {'case_id': cid, 'version': versions.get(cid), 'channel': 'experience',
                   'experience_id': item['id'], 'experience_version': item['version'], 'step': step['step']}
            rows.append({**row, 'stage': 'provided'})
            if experience_reference(item) in citations:
                rows.append({**row, 'stage': 'cited'})
        for cid in sorted(citations.intersection(versions)):
            rows.append({'stage': 'cited', 'case_id': cid, 'version': versions[cid],
                         'channel': 'case', 'step': step['step']})
    for item in episode.get('confirmed_memory_assessments', episode['memory_assessments']):
        rows.append({'stage': 'effective' if item['verdict'] == 'helpful' else 'assessed',
                     'case_id': item['case_id'], 'version': versions.get(item['case_id']),
                     'verdict': item['verdict'], 'reason': item['reason'], 'channel': 'review'})
    return rows
