"""Batch adapter over the existing case library, retrieval and decay mechanisms."""
import hashlib
import json
from pathlib import Path
import sqlite3
from PIL import Image, ImageOps

from case_library import CaseLibrary, library_identity
from extensions import reference
from retrieval import unified
from schemas import PHENOTYPE
from store import settings_from_env
from experience_store import ExperienceStore
from memory_facts import patient_facts, experience_text, UNKNOWN


class OfflineMemory:
    def __init__(self, path, writable=False, domain='enamel-white-spot', candidate_refs=()):
        self.path, self.writable, self.domain = Path(path).resolve(), writable, domain
        self.settings = settings_from_env({'ORAL_MEMORY_EXPLORATION_RATE': '0.1',
                                           'ORAL_MEMORY_DECAY_FLOOR': '0.2', 'ORAL_MEMORY_DECAY_CEILING': '2'})
        if writable:
            self.library = CaseLibrary(self.path, domain, 'doctor', self.settings)
        else:
            if not self.path.is_file():
                raise ValueError('Train a memory snapshot before testing')
            self.library = CaseLibrary.__new__(CaseLibrary)
            self.library.domain, self.library.role = domain, 'patient'
            self.library.settings, self.library.patient_id = self.settings, library_identity(domain)
            self.library.db = sqlite3.connect(self.path.as_uri() + '?mode=ro&immutable=1', uri=True)
            self.library.db.row_factory = sqlite3.Row
            app = self.library.db.execute('PRAGMA application_id').fetchone()[0]
            version = self.library.db.execute('PRAGMA user_version').fetchone()[0]
            if app != 0x4D444331 or version != 2:
                self.library.close()
                raise ValueError('Not a MedDental case library')
        self.experiences = ExperienceStore(self.library, writable)
        self.candidate_refs = list(candidate_refs)
        self.receipts = {}
        self.begin_episode(None)

    def begin_episode(self, episode_id):
        """Transient reranking state is isolated even when a connection is reused."""
        self.episode_id = episode_id
        self.receipts = {}
        self.score_bases, self.score_overrides, self.assessments = {}, {}, {}

    def assess(self, episode_id, assessments, step):
        """Stage one consolidated verdict per memory; never mutate the snapshot here."""
        if episode_id != self.episode_id:
            raise ValueError('Memory assessment belongs to another episode')
        updates = []
        for item in assessments:
            cid = item['case_id']
            if cid not in self.score_bases:
                raise ValueError('Cannot assess a memory that was not retrieved')
            before = self.score_overrides.get(cid, self.score_bases[cid])
            if item['verdict'] == 'uncertain':
                continue
            delta = self.settings['decay_step'] * (1 if item['verdict'] == 'helpful' else -1)
            # Repeated judgments of the same case do not repeatedly reward/penalize it.
            after = max(self.settings['decay_floor'], min(self.settings['decay_ceiling'],
                                                         round(self.score_bases[cid] + delta, 10)))
            prior = self.assessments.get(cid)
            self.assessments[cid] = {**item, 'steps': [*(prior['steps'] if prior else []), step],
                                     'score_before': self.score_bases[cid], 'score_after': after}
            self.score_overrides[cid] = after
            updates.append({'case_id': cid, 'before': before, 'after': after, 'verdict': item['verdict']})
        return updates

    def commit_feedback(self, episode_id):
        """Training persists final clear verdicts once, after the inference loop ends."""
        if episode_id != self.episode_id:
            raise ValueError('Memory feedback belongs to another episode')
        if self.writable:
            with self.library.transaction():
                for item in self.assessments.values():
                    self.feedback(episode_id, item['case_id'], item['verdict'], item['reason'])
        return list(self.assessments.values())

    def close(self):
        self.library.close()

    def retrieve(self, case, observations=(), gaps=(), top_k=10):
        rows = self.library.db.execute('SELECT payload FROM cases WHERE domain=?', (self.domain,)).fetchall()
        originals = {i['sha256'] for i in case['images']}
        eligible = {}
        for row in rows:
            value = json.loads(row['payload'])
            if value.get('source_case_id') == case['id'] or originals & set(value.get('original_hashes', [])):
                continue
            eligible[value['case_id']] = value
        records = {category: [r for r in self.library.records(category) if r.get('case_id') in eligible]
                   for category in ('lesion', 'experience', 'care', 'doctor')}
        experience_rows = {}
        for row in self.experiences.rows():
            experience_rows.setdefault(row['source_case_id'], []).append(row)
        exposed = {cid: self.experiences.exposed(value.get('source_case_id'), case, self.candidate_refs,
                                               rows=experience_rows.get(value.get('source_case_id'), []))
                   for cid, value in eligible.items()}
        for record in records['lesion']:
            cid = record['case_id']
            self.score_bases.setdefault(cid, record['stats']['decay_score'])
            record['stats']['decay_score'] = self.score_overrides.get(cid, record['stats']['decay_score'])
            record['experience_text'] = experience_text(exposed[cid])
        phenotype = '；'.join([*(v for k, v in case['text'].items() if k != '既往史' and v not in UNKNOWN),
                              *observations, *gaps])
        query = {'patient_experience_query': '；'.join(v for v in case['text'].values() if v not in UNKNOWN),
                 'lesion_query': {'text': phenotype},
                 'problem_query': '；'.join([*(v for v in case['text'].values() if v not in UNKNOWN),
                                           *observations, *gaps]), 'top_k': top_k}
        packets = []
        for candidate in unified(records, query, self.settings):
            value = eligible[candidate['lesion']['case_id']]
            packets.append({'case_id': value['case_id'], 'version': value['version'],
                            'source_case_id': value.get('source_case_id'),
                            'source_image_hashes': value.get('original_hashes', []),
                            'experiences': exposed[value['case_id']],
                            'patient_facts': value.get('patient_facts', []),
                            'history': value['context'], 'observations': value['phenotype'],
                            'evidence': value.get('evidence', value['phenotype']),
                            'regions': value['regions'], 'prior_case_labels': value.get('labels', {}),
                            'source_ref': value['source_ref'],
                            'reference_rationale': value.get('reference_rationale'),
                            'observation_source': value.get('observation_source', 'unknown'),
                            'reasoning_summary': value.get('reasoning_summary'),
                            'outcome': value.get('outcome', '未知'),
                            'inference_status': value.get('inference_status', 'unknown'),
                            'retrieval_score': candidate['retrieval_score'],
                            'matching_score': candidate['matching_score'],
                            'problem_score': candidate['problem_score'],
                            'decay': candidate['lesion']['stats']['decay_score'], '_images': value['images']})
        return packets

    def delivered(self, packets, episode_id):
        """Only actual model-visible memories receive exposure/delivery receipts."""
        if not self.writable or not packets:
            return
        ids = {p['case_id'] for p in packets}
        records = [r for r in self.library.records('lesion') if r['case_id'] in ids]
        receipt = self.library._deliver({'records': records}, consultation_id=episode_id)
        for record in records:
            self.receipts[(episode_id, record['case_id'])] = (receipt['retrieval_id'], reference(record))

    def remember(self, case, episode, dataset_hash, allow_revision=False):
        if not self.writable:
            raise ValueError('Test memory is read-only')
        source_ref = 'dataset:' + dataset_hash + ':case:' + case['id']
        facts = patient_facts(case['text'], source_ref)
        case_id = 'train-' + case['id']
        old = self.library.db.execute('SELECT payload FROM cases WHERE id=?', (case_id,)).fetchone()
        if old and not allow_revision:
            raise ValueError('This training case has already been committed')
        version = json.loads(old['payload'])['version'] + 1 if old else 1
        images = []
        for image in case['images'][:1]:
            images.append({'image_id': 'memory-' + image['sha256'][:24], 'path': image['path'],
                           'sha256': image['sha256']})
        # Visual memory stores only the finding and its original-image region.
        # Pixel crop coordinates are projected back to the EXIF-normalized primary original.
        views = {v['id']: v for v in episode['views']}
        regions = []
        with Image.open(case['images'][0]['path']) as source:
            width, height = ImageOps.exif_transpose(source).size
        for observation in episode['final']['visual_evidence']:
            region_box = list(observation['box'])
            if observation['image_id'] != 'original-0':
                view = views[observation['image_id']]
                if view['kind'] == 'crop':
                    x1, y1, x2, y2 = view['pixel_box']
                    local = region_box or [0, 0, 1000, 1000]
                    region_box = [round(1000 * (x1 + local[0] * (x2-x1)/1000) / width, 6),
                                  round(1000 * (y1 + local[1] * (y2-y1)/1000) / height, 6),
                                  round(1000 * (x1 + local[2] * (x2-x1)/1000) / width, 6),
                                  round(1000 * (y1 + local[3] * (y2-y1)/1000) / height, 6)]
            region = {'finding': observation['finding'], 'image_id': images[0]['image_id'], 'box': region_box}
            if region not in regions:
                regions.append(region)
        # Visual descriptors derive only from the retained observations.
        phenotype = [r['finding'] for r in regions]
        if not phenotype:
            phenotype = ['未取得可靠视觉表征']
        value = {'case_id': case_id, 'version': version, 'domain': self.domain,
                 'source_case_id': case['id'], 'original_hashes': [i['sha256'] for i in case['images']],
                 'phenotype': list(dict.fromkeys(phenotype)), 'context': [case['text'].get('既往史', '未记录')],
                 'patient_facts': facts,
                 'evidence': episode['final']['observations'], 'labels': case['labels'],
                 'inference_status': episode['status'],
                 'reference_rationale': None,
                 'reasoning_summary': {'source': 'model_inference', 'etiology': episode['final']['etiology'],
                                       'treatment': episode['final']['treatment'],
                                       'evidence': episode['final']['evidence'],
                                       'limitations': episode['final']['limitations']},
                 'experience': '病因标签：' + case['labels']['病因'] + '；治疗标签：' + case['labels']['治疗方案'],
                 'pitfalls': [], 'outcome': '仅有参考标注，真实疗效未知',
                 'source_ref': source_ref,
                 'images': images, 'regions': regions, 'review_status': 'dataset_supervised',
                 'supervision': 'offline_labels', 'observation_source': 'model',
                 'features': {k: [] if k == 'tooth_positions' else 'unknown' for k in PHENOTYPE}}
        with self.library.transaction():
            self.library.db.execute('''INSERT INTO cases(id,version,domain,payload) VALUES(?,?,?,?)
                                    ON CONFLICT(id) DO UPDATE SET version=excluded.version,payload=excluded.payload''',
                                    (case_id, version, self.domain, json.dumps(value, ensure_ascii=False)))
            self.library.db.execute('INSERT INTO case_versions VALUES(?,?,?)',
                                    (case_id, version, json.dumps(value, ensure_ascii=False)))
            self.library.index_case(value)
            if old:
                # A refreshed case descriptor must not reset its single native utility score.
                from case_library import record_id
                rid = record_id(case_id, self.domain, 'lesion')
                stats = self.library.db.execute('SELECT * FROM memory_stats WHERE patient_id=? AND category=? AND record_id=? AND version=?',
                                                (self.library.patient_id, 'lesion', rid, version-1)).fetchone()
                if stats:
                    values = dict(stats)
                    values['version'] = version
                    columns = list(values)
                    self.library.db.execute('INSERT OR REPLACE INTO memory_stats (' + ','.join(columns) + ') VALUES (' + ','.join('?' for _ in columns) + ')',
                                            [values[k] for k in columns])
        return {'case_id': case_id, 'version': version}

    def record_usage(self, episode):
        """Persist source-case usage only after inference; evaluation never writes."""
        if not self.writable:
            raise ValueError('Test usage history is read-only')
        from memory_usage import usage_trace
        with self.library.transaction():
            self.library.db.execute('''CREATE TABLE IF NOT EXISTS memory_usage_events (
                event_id TEXT PRIMARY KEY, episode_id TEXT NOT NULL, stage TEXT NOT NULL,
                case_id TEXT NOT NULL, version INTEGER, experience_id TEXT,
                experience_version INTEGER, payload TEXT NOT NULL)''')
            for index, row in enumerate(usage_trace(episode)):
                event = hashlib.sha256(f"{episode['episode_id']}:{index}".encode()).hexdigest()
                payload = json.dumps(row, ensure_ascii=False, sort_keys=True)
                old = self.library.db.execute('SELECT payload FROM memory_usage_events WHERE event_id=?', (event,)).fetchone()
                if old and old['payload'] != payload:
                    raise ValueError('Memory usage event reused with different data')
                self.library.db.execute('INSERT OR IGNORE INTO memory_usage_events VALUES(?,?,?,?,?,?,?,?)',
                    (event, episode['episode_id'], row['stage'], row['case_id'], row.get('version'),
                     row.get('experience_id'), row.get('experience_version'), payload))

    def confirm_feedback(self, episode_id, rows):
        """The training-only grounded audit supersedes tentative online verdicts."""
        self.assessments, self.score_overrides = {}, {}
        self.assess(episode_id, rows, -1)
        return self.commit_feedback(episode_id)

    def feedback(self, episode_id, case_id, verdict, reason):
        if not self.writable or verdict == 'uncertain':
            return
        if verdict not in ('helpful', 'not_helpful') or (episode_id, case_id) not in self.receipts:
            raise ValueError('Feedback must name a delivered memory and a known verdict')
        receipt, ref = self.receipts[(episode_id, case_id)]
        event = hashlib.sha256((episode_id + ':' + case_id).encode()).hexdigest()
        return self.library.memory_feedback({'event_id': event, 'retrieval_id': receipt, 'reference': ref,
                                             'kind': verdict, 'reason': reason})
