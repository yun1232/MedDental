"""Shared Python train/test entry: deterministic splits and atomic memory checkpoints."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

from batch_data import fingerprint, public_case, read_cases, split_cases
from model_client import ModelClient, load_env
from offline_memory import OfflineMemory
from vision_loop import run_episode
from evaluation import metrics, agreed
from experience_learning import harvest, admission
from memory_usage import experience_reference

ROOT = Path(__file__).resolve().parents[2]


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.chmod(0o600)
    temporary.replace(path)


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def backup(source, target):
    with sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True) as src:
        with sqlite3.connect(target) as dst:
            src.backup(dst)
            dst.execute('PRAGMA journal_mode=DELETE')


@contextlib.contextmanager
def lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'run.lock'
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ValueError(f'{path} is already owned; check the previous process before removing a stale lock') from None
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(str(os.getpid()))
        yield
    finally:
        path.unlink(missing_ok=True)


def prepare(args):
    rows, excluded, headers = read_cases(args.workbook, args.images, args.sheet)
    data_hash = fingerprint({'workbook': hashlib.sha256(args.workbook.read_bytes()).hexdigest(),
                             'images': {c['id']: [i['sha256'] for i in c['images']] for c in rows}})
    split = {'version': 4, 'dataset_hash': data_hash, 'seed': args.seed, 'test_ratio': args.test_ratio,
             'split': split_cases(rows, args.seed, args.test_ratio), 'excluded': excluded, 'headers': headers}
    training = [r for r in rows if r['id'] in split['split']['train']]
    learning = {'sources': split['split']['train'], 'validation': []}
    if args.validation_ratio and len(training) >= 2:
        try:
            inner = split_cases(training, args.seed + 1, args.validation_ratio)
            learning = {'sources': inner['train'], 'validation': inner['test']}
        except ValueError as exc:
            if 'All cases share images' not in str(exc):
                raise
    split['experience'] = learning
    path = args.output / 'split.json'
    if path.exists() and read(path) != split:
        raise ValueError('Dataset or split changed; choose a fresh output directory')
    save(path, split)
    implementation = fingerprint({p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in Path(__file__).parent.glob('*.py')})
    config = {'version': 9, 'pipeline': 'four-agent-compact-reasoning', 'primary_image': 'first-in-file-order', 'visual_guidance': 'stored-observation-region', 'dataset_hash': data_hash, 'input_mode': args.input_mode, 'model': args.model,
              'endpoint_hash': fingerprint(args.base_url), 'max_rounds': args.max_rounds,
              'confidence_threshold': args.confidence_threshold, 'top_k': args.top_k, 'recall_k': args.recall_k,
              'implementation': implementation, 'experience_rounds': args.experience_rounds,
              'validation_ratio': args.validation_ratio, 'min_gain_cases': args.min_gain_cases,
              'experience_model': args.experience_model or args.model,
              'experience_endpoint_hash': fingerprint(args.experience_base_url or args.base_url)}
    config['hash'] = fingerprint(config)
    path = args.output / args.input_mode / 'config.json'
    if path.exists() and read(path) != config:
        raise ValueError('Input mode or pipeline configuration changed; choose a fresh output directory')
    save(path, config)
    print(json.dumps({'valid_cases': len(rows), 'train': len(split['split']['train']),
                      'test': len(split['split']['test']), 'memory_sources': len(learning['sources']),
                      'experience_validation': len(learning['validation']), 'input_mode': args.input_mode, 'excluded': excluded}, ensure_ascii=False), flush=True)
    return {r['id']: r for r in rows}, split, config


def pointer_value(root, config):
    path = root / 'memory/current.json'
    value = read(path) if path.exists() else None
    if value and value['config_hash'] != config['hash']:
        raise ValueError('Training memory and evaluation config differ')
    return value


def publish(root, db, value, event_id, config):
    snapshot = root / 'memory' / (event_id.replace(':', '-') + '-' + uuid.uuid4().hex[:10] + '.sqlite3')
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    backup(db, snapshot)
    result_path = snapshot.with_suffix('.json')
    save(result_path, value)
    save(root / 'memory/current.json', {'snapshot': str(snapshot), 'case_id': value.get('case_id'),
                                     'event_id': event_id, 'result': str(result_path), 'config_hash': config['hash']})


def completed(receipt, root, event_id, config):
    current = pointer_value(root, config)
    if not receipt.exists() and current and current.get('event_id') == event_id:
        save(receipt, read(current['result']))
    if not receipt.exists():
        return None
    value = read(receipt)
    if value['config_hash'] != config['hash']:
        raise ValueError('Result belongs to another configuration')
    return value


def inference(visible, client, memory, work, args, event_id):
    return run_episode(visible, client, memory, work, args.max_rounds, args.confidence_threshold,
                       args.top_k, args.recall_k, persist_feedback=False, episode_id=event_id)


def train_case(cid, iteration, args, cases, split, config, client, experience_client=None):
    root = args.output / args.input_mode
    event_id = f'train:round-{iteration}:case-{cid}'
    base = root / 'train' if iteration == 0 else root / 'train' / f'round-{iteration}'
    receipt = base / f'case-{cid}.json'
    prior = completed(receipt, root, event_id, config)
    if prior is not None:
        return prior
    work = base / f'case-{cid}-{uuid.uuid4().hex[:10]}'
    work.mkdir(parents=True)
    memory = None
    started = time.monotonic()
    try:
        db = work / 'memory.sqlite3'
        current = pointer_value(root, config)
        if current:
            backup(current['snapshot'], db)
        memory = OfflineMemory(db, writable=True)
        visible = public_case(cases[cid], args.input_mode)
        save(work / 'input.json', visible)
        episode = inference(visible, client, memory, work, args, event_id)
        # Online verdicts only changed the transient overlay. Reference labels first enter
        # model context here, after complete source-case inference, never in validation/test.
        learning = harvest(visible, cases[cid]['labels'], episode, memory, experience_client or client, work, split['dataset_hash'], iteration)
        episode['confirmed_memory_assessments'] = learning['feedback']
        episode['memory_feedback_persisted'] = learning['status'] != 'no_grounded_evidence'
        memory.record_usage(episode)
        save(work / 'episode.json', episode)
        prediction = {k: episode['final'][k] for k in ('etiology', 'treatment')}
        value = {'case_id': cid, 'phase': 'train', 'iteration': iteration, 'input_mode': args.input_mode,
                 'status': episode['status'], 'rounds': episode['rounds'], 'prediction': prediction,
                 'labels': cases[cid]['labels'], 'metrics': metrics(prediction, cases[cid]['labels']),
                 'strict_agreement': agreed(episode, cases[cid]['labels']),
                 'uncertainties': episode['final']['uncertainties'], 'learning': learning,
                 'config_hash': config['hash'], 'work': str(work), 'seconds': round(time.monotonic()-started, 3)}
        value['memory_update'] = memory.remember({**visible, 'labels': cases[cid]['labels']}, episode,
                                                  split['dataset_hash'], allow_revision=iteration > 0)
        memory.close()
        memory = None
        publish(root, db, value, event_id, config)
        save(receipt, value)
        print(f'train/{args.input_mode} round={iteration} case={cid} status={episode["status"]} experience={learning["status"]}', flush=True)
        return value
    except Exception as exc:
        save(work / 'failure.json', {'case_id': cid, 'error': str(exc)})
        raise
    finally:
        if memory:
            memory.close()


def validate_experiences(iteration, args, cases, split, config, client):
    root = args.output / args.input_mode
    sources = split['experience']['sources']
    scope = fingerprint(sources[:args.limit] if getattr(args, 'limit', None) else sources)[:12]
    event_id = f'validation:round-{iteration}:scope-{scope}'
    receipt = root / 'validation' / f'round-{iteration}-{scope}.json'
    prior = completed(receipt, root, event_id, config)
    if prior is not None:
        return prior
    current = pointer_value(root, config)
    result = {'iteration': iteration, 'phase': 'experience_validation', 'config_hash': config['hash'],
              'source_scope': scope, 'receipt': str(receipt),
              'activated': [], 'candidate_refs': [], 'validation_case_ids': split['experience']['validation']}
    if not current or not split['experience']['validation']:
        result.update(passed=False, reason='no_disjoint_validation_cases')
        save(receipt, result)
        return result
    frozen = Path(current['snapshot'])
    frozen_hash = hashlib.sha256(frozen.read_bytes()).hexdigest()
    with contextlib.closing(OfflineMemory(frozen)) as baseline_memory:
        candidates = baseline_memory.experiences.candidates()
        validation_ids = set(split['experience']['validation'])
        validation_hashes = {i['sha256'] for cid in validation_ids for i in cases[cid]['images']}
        sources = set(split['experience']['sources'])
        stored_cases = [json.loads(r[0]) for r in baseline_memory.library.db.execute('SELECT payload FROM cases')]
        if any(c['source_case_id'] not in sources or validation_hashes.intersection(c['original_hashes']) for c in stored_cases):
            raise ValueError('Validation leakage: held-out source case/image is present in memory')
        if any(not set(e['lineage_case_ids']).issubset(sources) or validation_hashes.intersection(e['lineage_image_hashes']) for e in candidates):
            raise ValueError('Validation leakage: candidate derives from a held-out case/image')
    refs = [{'id': e['id'], 'version': e['version']} for e in candidates]
    result['candidate_refs'] = refs
    if not refs:
        result.update(passed=False, reason='no_audited_candidates')
        save(receipt, result)
        return result
    work = root / 'validation' / f'round-{iteration}-{uuid.uuid4().hex[:10]}'
    work.mkdir(parents=True)
    def evaluate(name, preview):
        output = {}
        for validation_cid in split['experience']['validation']:
            visible = public_case(cases[validation_cid], args.input_mode)
            directory = work / name / f'case-{validation_cid}'
            with contextlib.closing(OfflineMemory(frozen, candidate_refs=preview)) as memory:
                episode = inference(visible, client, memory, directory, args,
                                    event_id + ':' + name + ':' + validation_cid)
            save(directory / 'episode.json', episode)
            output[validation_cid] = episode
        return output

    try:
        labels = {cid: cases[cid]['labels'] for cid in split['experience']['validation']}
        before = evaluate('baseline', ())
        after = evaluate('candidate', refs)
        used = {(e['id'], e['version']) for ep in after.values() for s in ep['steps']
                for e in s['delivered_experiences']}
        gate = admission(before, after, labels, args.min_gain_cases)
        batch_gate = dict(gate)
        individual_checks, attributable = {}, []
        if gate['passed']:
            for index, ref in enumerate(refs):
                key = experience_reference(ref)
                if (ref['id'], ref['version']) not in used:
                    individual_checks[key] = {'passed': False, 'reason': 'not_provided_to_reasoning'}
                    continue
                without_refs = [r for r in refs if r != ref]
                without = before if not without_refs else evaluate(f'without-{index}', without_refs)
                # Inclusion must make a strict repair with no target/resolution regression.
                check = admission(without, after, labels, 1)
                individual_checks[key] = {**check, 'method': 'leave_one_out', 'provided': True}
                if check['passed']:
                    attributable.append(ref)
        activated = []
        subset_gate = {'passed': False, 'reason': 'no_individually_attributable_experiences'}
        if attributable:
            subset = after if attributable == refs else evaluate('attributable-subset', attributable)
            subset_gate = admission(before, subset, labels, args.min_gain_cases)
            subset_used = {(e['id'], e['version']) for ep in subset.values() for s in ep['steps']
                           for e in s['delivered_experiences']}
            if subset_gate['passed'] and all((r['id'], r['version']) in subset_used for r in attributable):
                activated = attributable
            elif subset_gate['passed']:
                subset_gate.update(passed=False, reason='attributable_subset_not_provided')
        if gate['passed'] and not activated:
            gate.update(passed=False, reason=subset_gate['reason'])
        if hashlib.sha256(frozen.read_bytes()).hexdigest() != frozen_hash:
            raise RuntimeError('Validation mutated its frozen source snapshot')
        gate.update(batch_gate=batch_gate, individual_checks=individual_checks, subset_gate=subset_gate)
        result.update(gate)
        result.update(activated=activated, source_snapshot_sha256=frozen_hash, work=str(work),
                      paired_results={cid: {'baseline': metrics(before[cid]['final'], labels[cid]),
                                           'candidate': metrics(after[cid]['final'], labels[cid])} for cid in labels})
        db = work / 'memory.sqlite3'
        backup(frozen, db)
        with contextlib.closing(OfflineMemory(db, writable=True)) as memory:
            with memory.library.transaction():
                for ref in refs:
                    memory.experiences.event(ref, 'candidate', event_id + ':' + ref['id'] + ':' + str(ref['version']) + ':tested', gate)
                if activated:
                    memory.experiences.promote(activated, event_id, gate)
        publish(root, db, result, event_id, config)
        save(receipt, result)
        return result
    except Exception as exc:
        save(work / 'failure.json', {'error': str(exc)})
        raise


def summary(results, phase, args, planned_count):
    n = len(results)
    return {'phase': phase, 'input_mode': args.input_mode, 'count': n, 'planned_count': planned_count,
            'partial': n < planned_count,
            'etiology_category_accuracy': sum(v['metrics']['etiology_category_match'] for v in results)/n if n else None,
            'etiology_structured_accuracy': sum(v['metrics']['etiology_structured_match'] for v in results)/n if n else None,
            'etiology_full_text_accuracy': sum(v['metrics']['etiology_full_text_match'] for v in results)/n if n else None,
            'treatment_exact_match': sum(v['metrics']['treatment']['normalized_exact_match'] for v in results)/n if n else None,
            'treatment_component_f1': sum(v['metrics']['treatment']['component_f1'] for v in results)/n if n else None,
            'unresolved_rate': sum(v['status'] != 'resolved' for v in results)/n if n else None,
            'mean_rounds': sum(v['rounds'] for v in results)/n if n else None,
            'note': 'Reference-label agreement only; not clinical correctness or treatment success.'}


def run_phase(phase, args, cases, split, config, client, experience_client=None):
    root = args.output / args.input_mode
    if phase == 'train':
        all_sources = split['experience']['sources']
        sources = all_sources[:args.limit] if args.limit else all_sources
        latest, rounds = {}, []
        for iteration in range(args.experience_rounds):
            targets = sources if iteration == 0 else [cid for cid in sources if not latest[cid]['strict_agreement']]
            if not targets:
                break
            for cid in targets:
                latest[cid] = train_case(cid, iteration, args, cases, split, config, client, experience_client)
            validation = validate_experiences(iteration, args, cases, split, config, client)
            rounds.append({'iteration': iteration, 'case_ids': targets, 'validation': validation})
        result = summary(list(latest.values()), phase, args, len(all_sources))
        result.update(experience_rounds=rounds, validation_count=len(split['experience']['validation']))
        save(root / 'train/summary.json', result)
        return result
    current = pointer_value(root, config)
    if not current:
        raise ValueError('Test requires the training memory: run train.py first with the same input mode')
    frozen = Path(current['snapshot'])
    frozen_hash = hashlib.sha256(frozen.read_bytes()).hexdigest()
    marker = {'snapshot': str(frozen), 'sha256': frozen_hash}
    stamp = root / 'test/frozen.json'
    if stamp.exists() and read(stamp) != marker:
        raise ValueError('Evaluation is already bound to another training snapshot')
    save(stamp, marker)
    ids = split['split']['test'][:args.limit] if args.limit else split['split']['test']
    results = []
    for cid in ids:
        receipt = root / 'test' / f'case-{cid}.json'
        if receipt.exists():
            value = read(receipt)
            if value['config_hash'] != config['hash']:
                raise ValueError('Result belongs to another configuration')
        else:
            work = root / 'test' / f'case-{cid}-{uuid.uuid4().hex[:10]}'
            work.mkdir(parents=True)
            visible = public_case(cases[cid], args.input_mode)
            save(work / 'input.json', visible)
            try:
                with contextlib.closing(OfflineMemory(frozen)) as memory:
                    episode = inference(visible, client, memory, work, args, 'test:' + cid)
                save(work / 'episode.json', episode)
                prediction = {k: episode['final'][k] for k in ('etiology', 'treatment')}
                value = {'case_id': cid, 'phase': phase, 'status': episode['status'], 'rounds': episode['rounds'],
                         'prediction': prediction, 'labels': cases[cid]['labels'],
                         'uncertainties': episode['final']['uncertainties'], 'metrics': metrics(prediction, cases[cid]['labels']),
                         'config_hash': config['hash'], 'work': str(work)}
                save(receipt, value)
            except Exception as exc:
                save(work / 'failure.json', {'case_id': cid, 'error': str(exc)})
                raise
        results.append(value)
        if hashlib.sha256(frozen.read_bytes()).hexdigest() != frozen_hash:
            raise RuntimeError('Frozen training memory changed during testing')
    result = summary(results, phase, args, len(split['split']['test']))
    result['frozen_memory_sha256'] = frozen_hash
    result['training_memory_partial'] = not (root / 'train/summary.json').exists() or read(root / 'train/summary.json')['partial']
    save(root / 'test/summary.json', result)
    return result


def main(phase, argv=None):
    env_parser = argparse.ArgumentParser(add_help=False)
    env_parser.add_argument('--env-file', type=Path, default=ROOT / '.env.oral')
    selected, _ = env_parser.parse_known_args(argv)
    load_env(selected.env_file)
    parser = argparse.ArgumentParser(description=f'{phase}: offline image/text visual-refinement pipeline', parents=[env_parser])
    parser.add_argument('--input-mode', choices=['history', 'clinical'], default='history')
    parser.add_argument('--workbook', type=Path, default=ROOT / 'data/label.xlsx')
    parser.add_argument('--images', type=Path, default=ROOT / 'data/pic')
    parser.add_argument('--sheet')
    parser.add_argument('--output', type=Path, default=ROOT / 'runs/vision')
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--test-ratio', type=float, default=0.2)
    parser.add_argument('--max-rounds', type=int, default=4)
    parser.add_argument('--confidence-threshold', type=float, default=0.75)
    parser.add_argument('--recall-k', type=int, default=10, help='Initial candidate count before model reranking')
    parser.add_argument('--top-k', type=int, default=3, help='Maximum positive-score cases passed to reasoning and region planning')
    parser.add_argument('--experience-rounds', type=int, default=2, help='Initial pass plus bounded failed-case revisits')
    parser.add_argument('--validation-ratio', type=float, default=0.2, help='Training-only experience validation holdout; 0 disables activation')
    parser.add_argument('--min-gain-cases', type=int, default=1, help='Strictly repaired validation cases required for activation')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--base-url', default=os.environ.get('ORAL_MODEL_BASE_URL', os.environ.get('ORAL_BATCH_BASE_URL', 'http://127.0.0.1:8000/v1')))
    parser.add_argument('--model', default=os.environ.get('ORAL_MODEL_NAME', os.environ.get('ORAL_BATCH_MODEL', 'Qwen3-VL-8B-Instruct')))
    parser.add_argument('--experience-model', default=os.environ.get('ORAL_EXPERIENCE_MODEL_NAME'))
    parser.add_argument('--experience-base-url', default=os.environ.get('ORAL_EXPERIENCE_MODEL_BASE_URL'))
    parser.add_argument('--timeout', type=int, default=120)
    args = parser.parse_args(argv)
    if not 1 <= args.experience_rounds <= 10 or not 0 <= args.validation_ratio < 1 or args.min_gain_cases < 1:
        parser.error('Invalid experience round, validation ratio or minimum gain')
    if not 1 <= args.max_rounds <= 12 or not 0 < args.confidence_threshold <= 1 or not (1 <= args.top_k <= min(3, args.recall_k) and args.recall_k <= 20) or args.timeout <= 0 or (args.limit is not None and args.limit < 1):
        parser.error('Invalid round, confidence, top-k, timeout or limit setting')
    args.output, args.workbook, args.images = args.output.resolve(), args.workbook.resolve(), args.images.resolve()
    try:
        with lock(args.output):
            cases, split, config = prepare(args)
            if args.dry_run:
                return 0
            client = ModelClient(args.base_url, args.model, os.environ.get('ORAL_MODEL_API_KEY', os.environ.get('ORAL_BATCH_API_KEY', '')), args.timeout)
            experience_client = client
            if phase == 'train' and (args.experience_model or args.experience_base_url):
                experience_client = ModelClient(args.experience_base_url or args.base_url, args.experience_model or args.model,
                    os.environ.get('ORAL_EXPERIENCE_API_KEY', os.environ.get('ORAL_MODEL_API_KEY', os.environ.get('ORAL_BATCH_API_KEY', ''))), args.timeout)
            run_phase(phase, args, cases, split, config, client, experience_client)
        return 0
    except (ValueError, RuntimeError, OSError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
