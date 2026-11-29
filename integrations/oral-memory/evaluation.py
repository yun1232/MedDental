"""Conservative label agreement for experience admission; not clinical correctness."""
import re
import unicodedata
from batch_data import treatment_metrics


def normalized(value):
    return re.sub(r'\s|_', '', unicodedata.normalize('NFKC', value)).lower()


def etiology(value):
    s = normalized(value)
    categories = set()
    for category, pattern in [('龋性', r'龋性'), ('氟斑', r'氟斑'),
                              ('developmental', r'发育性|mih|矿化不全'), ('四环素', r'四环素')]:
        for match in re.finditer(pattern, s):
            prefix = s[max(0, match.start()-5):match.start()]
            if not re.search(r'(非|不是|排除|不支持|未见)$', prefix):
                categories.add(category)
    grades = {}
    for name in ('icdas', 'tfi', 'mdde'):
        m = re.search(name + r'[:：]?(\d+)', s)
        if m:
            grades[name] = m[1]
    activity = {m[0] for m in re.finditer(r'活动|静止', s)
                if not re.search(r'(非|不是|排除|不支持|未见)$', s[max(0, m.start()-5):m.start()])}
    if activity:
        grades['nyvad'] = sorted(activity)
    return {'categories': sorted(categories), 'grades': grades, 'text': s}


def metrics(prediction, labels):
    actual, target = etiology(prediction['etiology']), etiology(labels['病因'])
    category_match = (bool(actual['categories']) and actual['categories'] == target['categories']
                      if target['categories'] else bool(actual['text']) and actual['text'] == target['text'])
    grade_match = all(actual['grades'].get(k) == v for k, v in target['grades'].items())
    return {'etiology_category_match': bool(category_match),
            'etiology_structured_match': bool(category_match and grade_match),
            'etiology_full_text_match': bool(actual['text']) and actual['text'] == target['text'],
            'treatment': treatment_metrics(prediction['treatment'], labels['治疗方案'])}


def agreed(episode, labels):
    m = metrics(episode['final'], labels)
    return episode['status'] == 'resolved' and m['etiology_structured_match'] and m['treatment']['normalized_exact_match']


def quality(episode, labels):
    m = metrics(episode['final'], labels)
    return [int(m['etiology_structured_match']), int(m['treatment']['normalized_exact_match']),
            int(episode['status'] == 'resolved')]
