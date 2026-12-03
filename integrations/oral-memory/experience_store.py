"""Append-only experience revisions/events in the SAME native case-library database.

Inspired by MAGE's success/failure harvesting and protected experience history.
Independent implementation; one native case score, no parallel memory database.
"""
import json
from batch_data import fingerprint


class ExperienceStore:
    def __init__(self, library, writable=False):
        self.library, self.writable = library, writable
        self.db = library.db
        if writable:
            with library.transaction():
                self.db.execute('''CREATE TABLE IF NOT EXISTS learning_experiences (
                    id TEXT NOT NULL, version INTEGER NOT NULL, source_case_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(id,version))''')
                self.db.execute('''CREATE TABLE IF NOT EXISTS learning_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
                    id TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL,
                    FOREIGN KEY(id,version) REFERENCES learning_experiences(id,version))''')
        self.available = bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_experiences'").fetchone())

    def require_write(self):
        if not self.writable:
            raise ValueError('Test experience memory is read-only')

    def rows(self):
        if not self.available:
            return []
        rows = self.db.execute('''SELECT e.*,s.status,s.payload AS event_payload FROM learning_experiences e
            JOIN learning_events s ON s.id=e.id AND s.version=e.version
            WHERE s.seq=(SELECT MAX(x.seq) FROM learning_events x WHERE x.id=e.id AND x.version=e.version)
            ORDER BY e.id,e.version''').fetchall()
        return [{**json.loads(r['payload']), 'id': r['id'], 'version': r['version'],
                 'status': r['status'], 'state_details': json.loads(r['event_payload'])} for r in rows]

    def event(self, ref, status, event_id, details):
        self.require_write()
        if status not in ('draft', 'candidate', 'rejected', 'active', 'superseded'):
            raise ValueError('Invalid experience state')
        old = self.db.execute('SELECT * FROM learning_events WHERE event_id=?', (event_id,)).fetchone()
        payload = json.dumps(details, ensure_ascii=False, sort_keys=True)
        if old:
            if (old['id'], old['version'], old['status'], old['payload']) != (ref['id'], ref['version'], status, payload):
                raise ValueError('Experience event ID reused with different data')
            return
        if not self.db.execute('SELECT 1 FROM learning_experiences WHERE id=? AND version=?', (ref['id'], ref['version'])).fetchone():
            raise ValueError('Unknown experience revision')
        self.db.execute('INSERT INTO learning_events(event_id,id,version,status,payload) VALUES(?,?,?,?,?)',
                        (event_id, ref['id'], ref['version'], status, payload))

    def propose(self, payload, event_id):
        self.require_write()
        identity = 'experience-' + fingerprint([payload['dataset_hash'], payload['source_case_id'], payload['kind']])[:24]
        # Event/provenance stays in the audit trail; identical content does not grow duplicate revisions.
        content_hash = fingerprint({k: v for k, v in payload.items() if k not in ('episode_id', 'iteration')})
        with self.library.transaction():
            old = self.db.execute('SELECT * FROM learning_experiences WHERE id=? AND content_hash=? ORDER BY version DESC LIMIT 1',
                                  (identity, content_hash)).fetchone()
            if old:
                return {'id': identity, 'version': old['version'], 'deduplicated': True}
            version = self.db.execute('SELECT COALESCE(MAX(version),0)+1 FROM learning_experiences WHERE id=?', (identity,)).fetchone()[0]
            self.db.execute('INSERT INTO learning_experiences VALUES(?,?,?,?,?)',
                            (identity, version, payload['source_case_id'], content_hash, json.dumps(payload, ensure_ascii=False)))
            ref = {'id': identity, 'version': version}
            self.event(ref, 'draft', event_id + ':draft', {'source': payload['episode_id']})
        return {**ref, 'deduplicated': False}

    def decide(self, ref, approved, event_id, details):
        with self.library.transaction():
            current = next(r for r in self.rows() if r['id'] == ref['id'] and r['version'] == ref['version'])
            if current['status'] != 'draft':
                return  # idempotent/deduplicated proposals never overwrite a published state
            self.event(ref, 'candidate' if approved else 'rejected', event_id + ':audit', details)

    def candidates(self):
        # Only the latest APPROVED pending revision of a logical experience is tested.
        result = {}
        for row in self.rows():
            if row['status'] == 'candidate':
                result[row['id']] = row
        return list(result.values())

    def exposed(self, source_case_id, current_case, candidate_refs=(), rows=None):
        hashes = {i['sha256'] for i in current_case['images']}
        candidate_refs = {(r['id'], r['version']) for r in candidate_refs}
        chosen = {}
        for row in self.rows() if rows is None else rows:
            allowed = row['status'] == 'active' or (row['status'] == 'candidate' and (row['id'], row['version']) in candidate_refs)
            if (not allowed or row['source_case_id'] != source_case_id
                    or current_case['id'] in row['lineage_case_ids']
                    or hashes.intersection(row['lineage_image_hashes'])):
                continue
            prior = chosen.get(row['id'])
            if prior is None or row['version'] > prior['version']:
                chosen[row['id']] = row
        # Private source/labels/audit payloads never become direct model inputs.
        return [{**{k: r[k] for k in ('id', 'version', 'kind', 'lesson', 'conditions', 'limitations',
                                      'evidence', 'failure_stage', 'source_case_id')},
                 **{k: r.get(k, '') for k in ('problem', 'operation', 'result')},
                 'source_verification': r.get('source_verification', 'legacy_unknown'),
                 'admission': 'validation_preview' if (r['id'], r['version']) in candidate_refs else 'validated_active'}
                for r in chosen.values()]

    def promote(self, refs, validation_id, details):
        self.require_write()
        from memory_usage import experience_reference
        if (not details.get('passed') or not details.get('subset_gate', {}).get('passed')
                or any(not details.get('individual_checks', {}).get(experience_reference(ref), {}).get('passed')
                       for ref in refs)):
            raise ValueError('Experience activation needs individual attribution and a passed subset gate')
        with self.library.transaction():
            for ref in refs:
                key = (ref['id'], ref['version'])
                state = next((r for r in self.rows() if (r['id'], r['version']) == key), None)
                if state is None or state['status'] != 'candidate':
                    raise ValueError('Only pending audited candidates may be activated')
                for old in self.rows():
                    if old['id'] == ref['id'] and old['status'] == 'active':
                        self.event(old, 'superseded', validation_id + ':' + old['id'] + ':' + str(old['version']) + ':superseded', details)
                self.event(ref, 'active', validation_id + ':' + ref['id'] + ':' + str(ref['version']), details)
