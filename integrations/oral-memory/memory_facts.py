"""Visible patient facts and problem-oriented experience text; never index targets."""
from batch_data import INPUT_FIELDS

UNKNOWN = {'', '/', '未记录', '不明', '未知', 'unknown'}


def patient_facts(patient_text, source_ref):
    if set(patient_text) not in [set(fields) for fields in INPUT_FIELDS.values()]:
        raise ValueError('Memory patient facts must match a visible input allowlist')
    if any(not isinstance(value, str) or len(value) > 12000 for value in patient_text.values()):
        raise ValueError('Memory patient facts must be bounded text')
    return [{'field': name, 'value': value, 'source': 'patient_text', 'source_ref': source_ref}
            for name, value in patient_text.items()]


def background_text(case):
    facts = case.get('patient_facts')
    if facts is None:  # Older snapshots contain only the history context.
        return ' '.join(v for v in case['context'] if v not in UNKNOWN)
    allowed = set(INPUT_FIELDS['clinical'])
    return ' '.join(f['value'] for f in facts
                    if f['field'] in allowed and f['source'] == 'patient_text' and f['value'] not in UNKNOWN)


def experience_text(experiences):
    # Source predictions, reference labels and result text are not recall channels.
    parts = []
    for item in experiences:
        parts.extend([item.get('problem', ''), item.get('operation', ''),
                      *item['conditions'], *item['limitations']])
    return ' '.join(p for p in parts if p not in UNKNOWN)
