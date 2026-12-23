"""Offline statistics on aligned binary correctness records; never calls an LLM."""
from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import math
from pathlib import Path

import numpy as np


def exact_mcnemar(a_only: int, b_only: int) -> float:
    n = a_only + b_only
    if not n:
        return 1.0
    return min(1.0, 2 * sum(math.comb(n, k) for k in range(min(a_only, b_only) + 1)) / 2**n)


def holm_adjust(p_values: list[float]) -> list[float]:
    order = sorted(range(len(p_values)), key=p_values.__getitem__)
    adjusted = [0.0] * len(order)
    previous = 0.0
    for rank, index in enumerate(order):
        previous = max(previous, min(1.0, (len(order) - rank) * p_values[index]))
        adjusted[index] = previous
    return adjusted


def field(record: dict, key: str):
    value = record
    for part in key.split('.'):
        value = value[part]
    return value


def read_scores(spec: dict, base: Path) -> tuple[dict[int, int], dict]:
    path = (base / spec['path']).resolve()
    raw = path.read_bytes()
    if path.suffix == '.jsonl':
        rows = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
    else:
        rows = json.loads(raw)
        if spec.get('records_key'):
            rows = field(rows, spec['records_key'])
    if not isinstance(rows, list) or not rows:
        raise ValueError(f'{path}: expected a nonempty list of question records')
    id_key, score_key = spec.get('id_field', 'idx'), spec.get('score_field', 'correct')
    result = {}
    for row in rows:
        idx, score = field(row, id_key), field(row, score_key)
        if type(idx) is not int or idx < 0:
            raise ValueError(f'{path}: question IDs must be nonnegative integers')
        if idx in result:
            raise ValueError(f'{path}: duplicate question ID {idx}; resolve checkpoints first')
        if not isinstance(score, (int, float, bool)) or score not in (0, 1):
            raise ValueError(f'{path}: {score_key} must be binary correctness, not rewards/EX percentages')
        result[idx] = int(score)
    metadata = dict(path=str(path), sha256=hashlib.sha256(raw).hexdigest(),
                    id_field=id_key, score_field=score_key,
                    records_key=spec.get('records_key'), records=len(rows))
    return result, metadata


def load_comparison(config: dict, base: Path) -> tuple[np.ndarray, np.ndarray, list[int], dict]:
    if not config.get('evaluation_protocol'):
        raise ValueError('Each comparison must declare evaluation_protocol')
    if 'expected_ids' in config:
        ids = config['expected_ids']
        if not ids or any(type(i) is not int or i < 0 for i in ids) or len(set(ids)) != len(ids):
            raise ValueError('expected_ids must be a nonempty list of unique integer IDs')
        ids = sorted(ids)
    else:
        n = config.get('expected_n')
        if type(n) is not int or n <= 0:
            raise ValueError('Supply expected_n (IDs 0..N-1) or explicit expected_ids')
        ids = list(range(n))
    subset = config.get('subset_ids', ids)
    if not subset or len(set(subset)) != len(subset) or not set(subset) <= set(ids):
        raise ValueError('subset_ids must be nonempty, unique and contained in expected_ids')
    subset = sorted(subset)
    arrays, provenance = [], {}
    for side in ('a', 'b'):
        sources = config[side]
        if not sources:
            raise ValueError(f'{side}: no runs')
        runs, metadata, identities = [], [], set()
        for spec in sources:
            records, meta = read_scores(spec, base)
            if set(records) != set(ids):
                raise ValueError(f"{meta['path']}: coverage differs from expected IDs; missing={sorted(set(ids)-set(records))[:10]}, extra={sorted(set(records)-set(ids))[:10]}")
            identity = (meta['sha256'], meta['score_field'], meta['records_key'])
            if identity in identities:
                raise ValueError(f'{side}: identical scoring input repeated as multiple runs')
            identities.add(identity)
            runs.append([records[i] for i in subset])
            metadata.append(meta)
        arrays.append(np.asarray(runs, dtype=np.int8))
        provenance[side] = metadata
    design = config.get('run_design', 'independent')
    if design not in ('independent', 'paired'):
        raise ValueError('run_design must be independent or paired')
    if design == 'paired' and (len(arrays[0]) != len(arrays[1]) or not config.get('pairing_basis')):
        raise ValueError('Paired runs require equal run counts and an explicit pairing_basis')
    return arrays[0], arrays[1], subset, provenance


def bootstrap_intervals(a: np.ndarray, b: np.ndarray, design: str,
                        samples: int, rng: np.random.Generator) -> dict:
    n = a.shape[1]
    question_delta = a.mean(axis=0) - b.mean(axis=0)
    fixed, crossed = np.empty(samples), np.empty(samples)
    for i in range(samples):
        questions = rng.integers(n, size=n)
        fixed[i] = question_delta[questions].mean() * 100
        ar = rng.integers(len(a), size=len(a))
        br = ar if design == 'paired' else rng.integers(len(b), size=len(b))
        crossed[i] = (a[np.ix_(ar, questions)].mean() - b[np.ix_(br, questions)].mean()) * 100
    return dict(question_only_ci95_pp=np.quantile(fixed, [0.025, 0.975]).tolist(),
                question_run_ci95_pp=np.quantile(crossed, [0.025, 0.975]).tolist())


def run_permutation(a: np.ndarray, b: np.ndarray, design: str,
                    samples: int, rng: np.random.Generator) -> dict:
    """Randomize WHOLE runs, preserving within-run question dependence."""
    observed = abs(float(a.mean() - b.mean()))
    if design == 'paired':
        differences = a.mean(axis=1) - b.mean(axis=1)
        total = 2 ** len(a)
        exact = total <= samples
        draws = itertools.product((-1, 1), repeat=len(a)) if exact else (
            rng.choice([-1, 1], size=len(a)) for _ in range(samples))
        values = (abs(float(np.mean(differences * signs))) for signs in draws)
        name = 'paired whole-run sign permutation'
    else:
        means = np.concatenate((a.mean(axis=1), b.mean(axis=1)))
        total = math.comb(len(means), len(a))
        exact = total <= samples
        draws = itertools.combinations(range(len(means)), len(a)) if exact else (
            rng.choice(len(means), size=len(a), replace=False) for _ in range(samples))
        def statistic(indices):
            mask = np.zeros(len(means), dtype=bool)
            mask[list(indices)] = True
            return abs(float(means[mask].mean() - means[~mask].mean()))
        values = (statistic(indices) for indices in draws)
        name = 'independent whole-run label permutation'
    extreme = sum(value >= observed - 1e-12 for value in values)
    draws_count = total if exact else samples
    p = extreme / draws_count if exact else (extreme + 1) / (draws_count + 1)
    return dict(p_value=p, test=name, permutation_exact=exact,
                permutation_draws=draws_count, permutation_space=total)


def analyze(a: np.ndarray, b: np.ndarray, design: str, samples: int,
            permutations: int, seed: int) -> dict:
    rng = np.random.default_rng(seed)
    result = dict(n_questions=a.shape[1], n_runs_a=len(a), n_runs_b=len(b),
                  ex_a_pp=float(a.mean()*100), ex_b_pp=float(b.mean()*100),
                  delta_ex_pp=float((a.mean()-b.mean())*100), run_design=design,
                  run_ex_a_pp=(a.mean(axis=1)*100).tolist(),
                  run_ex_b_pp=(b.mean(axis=1)*100).tolist())
    result.update(bootstrap_intervals(a, b, design, samples, rng))
    if len(a) == len(b) == 1:
        only_a = int(((a == 1) & (b == 0)).sum())
        only_b = int(((b == 1) & (a == 0)).sum())
        result.update(a_only_correct=only_a, b_only_correct=only_b,
                      both_correct=int(((a == 1) & (b == 1)).sum()),
                      both_wrong=int(((a == 0) & (b == 0)).sum()),
                      p_value=exact_mcnemar(only_a, only_b), test='two-sided exact McNemar')
    else:
        result.update(run_permutation(a, b, design, permutations, rng))
    result['ci95_pp'] = result['question_run_ci95_pp']
    return result


def run_manifest(manifest: Path, output_dir: Path, samples: int = 20000,
                 permutations: int = 50000, seed: int = 20261115) -> dict:
    if samples < 100 or permutations < 100 or seed < 0:
        raise ValueError('Use at least 100 resamples/permutations and a nonnegative seed')
    raw = manifest.read_bytes()
    document = json.loads(raw)
    comparisons = document['comparisons']
    names = [c['name'] for c in comparisons]
    if not names or len(set(names)) != len(names):
        raise ValueError('Comparison names must be nonempty and unique')
    results = []
    # Validate all inputs before any potentially expensive resampling.
    inputs = [load_comparison(c, manifest.resolve().parent) for c in comparisons]
    for index, (c, (a, b, ids, provenance)) in enumerate(zip(comparisons, inputs)):
        print(f"Analyzing {c['name']}: N={len(ids)}, runs={len(a)}/{len(b)}", flush=True)
        r = analyze(a, b, c.get('run_design', 'independent'), samples, permutations, seed+index)
        r.update(name=c['name'], evaluation_protocol=c['evaluation_protocol'],
                 pairing_basis=c.get('pairing_basis'), question_ids=ids,
                 sources=provenance, seed=seed+index)
        results.append(r)
    for result, adjusted in zip(results, holm_adjust([r['p_value'] for r in results])):
        result['p_holm'] = adjusted
    output = dict(manifest=str(manifest.resolve()), manifest_sha256=hashlib.sha256(raw).hexdigest(),
                  bootstrap_samples=samples, permutation_samples=permutations,
                  holm_family=names, results=results,
                  notes=['Delta = A - B, in percentage points; binary correctness only.',
                         'Percentile bootstrap resamples shared question IDs; crossed CI also resamples runs.',
                         'Multi-run p-values randomize whole runs, not independent question-run observations.',
                         'Input protocol and run independence/pairing are caller declarations, not verified from scores.',
                         'Few runs give coarse permutation p-values and uncertain variance estimates.',
                         'Missing records are rejected; failed predictions must have explicit correctness 0.'])
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir/'statistics.json').write_text(json.dumps(output, ensure_ascii=False, indent=2)+'\n')
    columns = ['name', 'n_questions', 'n_runs_a', 'n_runs_b', 'ex_a_pp', 'ex_b_pp',
               'delta_ex_pp', 'ci95_pp', 'p_value', 'p_holm', 'test']
    with (output_dir/'table05.csv').open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows({k: r[k] for k in columns} for r in results)
    lines = ['# Offline paired statistics', '', '| Comparison | N | Runs A/B | ΔEX (pp) | 95% CI (pp) | p | Holm p |',
             '|---|---:|---:|---:|---|---:|---:|']
    for r in results:
        lo, hi = r['ci95_pp']
        lines.append(f"| {r['name']} | {r['n_questions']} | {r['n_runs_a']}/{r['n_runs_b']} | {r['delta_ex_pp']:.3f} | [{lo:.3f}, {hi:.3f}] | {r['p_value']:.6g} | {r['p_holm']:.6g} |")
    lines += ['', *output['notes']]
    (output_dir/'report.md').write_text('\n'.join(lines)+'\n')
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--output_dir', type=Path, required=True)
    parser.add_argument('--bootstrap_samples', type=int, default=20000)
    parser.add_argument('--permutation_samples', type=int, default=50000)
    parser.add_argument('--seed', type=int, default=20261115)
    args = parser.parse_args()
    run_manifest(args.manifest, args.output_dir, args.bootstrap_samples, args.permutation_samples, args.seed)


if __name__ == '__main__':
    main()
