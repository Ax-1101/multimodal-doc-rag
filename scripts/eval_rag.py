"""Cloud GPU RAG evaluation, ablation comparison, and reranker threshold calibration.

Runs directly against the configured live MySQL, Elasticsearch, and local vLLM services
without restarting the API server. Supports comparing:
  - bm25: pure BM25 baseline (retrieval_mode=bm25, rerank_enabled=False)
  - hybrid_raw: BM25 + dense vector RRF + reranker without rejection threshold
  - hybrid_gated: BM25 + dense vector RRF + reranker with min_score & reject_threshold

Usage example (on cloud GPU server):
  python scripts/eval_rag.py \
      --dataset scripts/eval_dataset.sample.jsonl \
      --modes bm25,hybrid_raw,hybrid_gated \
      --top-k 5 \
      --output-json logs/eval_report.json \
      --output-md logs/eval_report.md
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import statistics
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

MODE_CONFIGS = {
    'bm25': {
        'retrieval_mode': 'bm25',
        'rerank_enabled': False,
        'rerank_min_score': 0.0,
        'rerank_reject_threshold': 0.0,
    },
    'hybrid_raw': {
        'retrieval_mode': 'hybrid',
        'rerank_enabled': True,
        'rerank_min_score': 0.0,
        'rerank_reject_threshold': 0.0,
    },
    'hybrid_gated': {
        'retrieval_mode': 'hybrid',
        'rerank_enabled': True,
    },
}


def load_dataset(path: Path) -> list[dict]:
    items = []
    for line_no, raw in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        item = json.loads(line)
        if not item.get('question'):
            raise ValueError(f'Line {line_no}: missing "question"')
        item.setdefault('id', f'Q{len(items) + 1:03d}')
        item.setdefault('category', 'reject' if item.get('should_reject') else 'text')
        item.setdefault('should_reject', item['category'] == 'reject')
        item.setdefault('expected_pages', [])
        item.setdefault('expected_doc_ids', [])
        item.setdefault('gold_keywords', [])
        items.append(item)
    if not items:
        raise ValueError('Dataset is empty')
    return items


def hit_matches_expected(hit: dict, item: dict) -> bool:
    expected_docs = set(item.get('expected_doc_ids') or [])
    if expected_docs and hit.get('document_id') not in expected_docs:
        return False
    expected_pages = set(item.get('expected_pages') or [])
    if expected_pages and hit.get('page') not in expected_pages:
        return False
    if not expected_docs and not expected_pages:
        keywords = item.get('gold_keywords') or []
        text = (hit.get('search_text') or hit.get('text') or '').lower()
        return bool(keywords) and any(kw.lower() in text for kw in keywords)
    return True


def keyword_coverage(text: str, keywords: list[str]) -> float | None:
    if not keywords:
        return None
    lowered = (text or '').lower()
    matched = sum(1 for kw in keywords if kw.lower() in lowered)
    return matched / len(keywords)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def compute_metrics(records: list[dict], *, top_k: int) -> dict:
    answerable = [r for r in records if not r['should_reject']]
    rejectable = [r for r in records if r['should_reject']]

    recall_hits = [1.0 if r['first_hit_rank'] is not None and r['first_hit_rank'] <= top_k else 0.0 for r in answerable]
    mrr_scores = [1.0 / r['first_hit_rank'] if r['first_hit_rank'] is not None else 0.0 for r in answerable]
    false_rejects = [1.0 if r['rejected'] else 0.0 for r in answerable]
    true_rejects = [1.0 if r['rejected'] else 0.0 for r in rejectable]

    ans_scores = [r['answer_keyword_score'] for r in answerable if r.get('answer_keyword_score') is not None]
    cited_flags = [1.0 if r.get('has_citation') else 0.0 for r in answerable if r.get('answer') is not None]

    by_category = {}
    grouped = defaultdict(list)
    for r in records:
        grouped[r['category']].append(r)
    for cat, items in sorted(grouped.items()):
        if all(i['should_reject'] for i in items):
            by_category[cat] = {
                'count': len(items),
                'reject_accuracy': round(sum(1 for i in items if i['rejected']) / len(items), 4),
            }
        else:
            valid = [i for i in items if not i['should_reject']]
            cat_ans = [i['answer_keyword_score'] for i in valid if i.get('answer_keyword_score') is not None]
            by_category[cat] = {
                'count': len(valid),
                f'recall@{top_k}': round(sum(1 for i in valid if i['first_hit_rank'] and i['first_hit_rank'] <= top_k) / len(valid), 4),
                'mrr': round(sum(1.0 / i['first_hit_rank'] for i in valid if i['first_hit_rank']) / len(valid), 4),
                'answer_keyword_acc': round(statistics.mean(cat_ans), 4) if cat_ans else None,
            }

    ret_lat = [r['retrieval_seconds'] for r in records]
    e2e_lat = [r['e2e_seconds'] for r in records if r.get('e2e_seconds') is not None]
    bad_cases = [r for r in records if r.get('bad_case_type')]

    return {
        'total_questions': len(records),
        'answerable_count': len(answerable),
        'rejectable_count': len(rejectable),
        f'recall@{top_k}': round(statistics.mean(recall_hits), 4) if recall_hits else None,
        'mrr': round(statistics.mean(mrr_scores), 4) if mrr_scores else None,
        'false_reject_rate': round(statistics.mean(false_rejects), 4) if false_rejects else None,
        'reject_accuracy': round(statistics.mean(true_rejects), 4) if true_rejects else None,
        'answer_keyword_acc': round(statistics.mean(ans_scores), 4) if ans_scores else None,
        'citation_rate': round(statistics.mean(cited_flags), 4) if cited_flags else None,
        'retrieval_p50_s': percentile(ret_lat, 50),
        'retrieval_p95_s': percentile(ret_lat, 95),
        'e2e_p50_s': percentile(e2e_lat, 50) if e2e_lat else None,
        'e2e_p95_s': percentile(e2e_lat, 95) if e2e_lat else None,
        'by_category': by_category,
        'bad_case_count': len(bad_cases),
    }


def sweep_thresholds(raw_records: list[dict], thresholds: list[float]) -> list[dict]:
    """Calibrate rerank_reject_threshold using un-gated top-1 rerank scores."""
    answerable = [r for r in raw_records if not r['should_reject']]
    rejectable = [r for r in raw_records if r['should_reject']]
    rows = []
    for threshold in thresholds:
        pos_kept = sum(1 for r in answerable if (r.get('top1_rerank_score') or 0.0) >= threshold)
        neg_rejected = sum(1 for r in rejectable if (r.get('top1_rerank_score') or 0.0) < threshold)
        pos_rate = pos_kept / len(answerable) if answerable else 0.0
        neg_rate = neg_rejected / len(rejectable) if rejectable else 0.0
        harmonic = (2 * pos_rate * neg_rate / (pos_rate + neg_rate)) if (pos_rate + neg_rate) > 0 else 0.0
        rows.append({
            'threshold': round(threshold, 3),
            'positive_retention': round(pos_rate, 4),
            'reject_accuracy': round(neg_rate, 4),
            'balanced_f1': round(harmonic, 4),
        })
    return rows


def classify_bad_case(record: dict, *, top_k: int) -> str | None:
    if record['should_reject']:
        return None if record['rejected'] else 'false_accept'
    if record['rejected']:
        return 'false_reject'
    if record['first_hit_rank'] is None or record['first_hit_rank'] > top_k:
        return 'retrieval_or_rerank_miss'
    if record.get('answer_keyword_score') is not None and record['answer_keyword_score'] < 0.5:
        return 'generation_miss'
    return None


def evaluate_mode(factory, base_settings, dataset: list[dict], *, mode: str,
                  document_ids: list[str] | None, top_k: int, skip_generation: bool,
                  min_score_override: float | None, reject_threshold_override: float | None) -> dict:
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.repositories.document import DocumentRepository
    from app.services.rag import retrieve_evidence

    updates = dict(MODE_CONFIGS[mode])
    updates['retrieval_top_k'] = top_k
    if mode == 'hybrid_gated':
        if min_score_override is not None:
            updates['rerank_min_score'] = min_score_override
        if reject_threshold_override is not None:
            updates['rerank_reject_threshold'] = reject_threshold_override
    settings = base_settings.model_copy(update=updates)

    with factory() as session:
        repo = DocumentRepository(session)
        default_versions = repo.searchable_versions(document_ids, index_name=settings.es_index)
    if not default_versions:
        raise RuntimeError('No searchable completed documents found in MySQL for the given scope')

    records = []
    client_ctx = None if skip_generation else TestClient(create_app(settings))
    client = client_ctx.__enter__() if client_ctx else None
    try:
        conversation_id = None
        if client is not None:
            conversation_id = client.post('/api/conversations', json={'title': f'RAG评测-{mode}'}).json()['id']

        for item in dataset:
            item_docs = item.get('expected_doc_ids') if item.get('restrict_to_expected_docs') else document_ids
            if item_docs:
                with factory() as session:
                    versions = DocumentRepository(session).searchable_versions(item_docs, index_name=settings.es_index)
            else:
                versions = default_versions

            t0 = time.monotonic()
            hits, warning = retrieve_evidence(factory, settings, item['question'], versions, top_k)
            ret_seconds = round(time.monotonic() - t0, 3)

            first_rank = None
            for rank, hit in enumerate(hits, 1):
                if hit_matches_expected(hit, item):
                    first_rank = rank
                    break

            top1_rerank = hits[0].get('rerank_score') if hits else None
            rejected = len(hits) == 0
            answer_text = None
            has_citation = None
            answer_kw = None
            e2e_seconds = None
            sources_summary = []

            if client is not None:
                t1 = time.monotonic()
                body = {'text': item['question']}
                if item_docs:
                    body['document_ids'] = item_docs
                resp = client.post(
                    f'/api/conversations/{conversation_id}/messages',
                    json=body,
                    headers={'Idempotency-Key': str(uuid4())},
                )
                e2e_seconds = round(time.monotonic() - t1, 3)
                resp.raise_for_status()
                msg = resp.json()['assistant_message']
                answer_text = msg.get('content') or ''
                sources = msg.get('sources') or []
                has_citation = bool(sources)
                rejected = ('依据不足' in answer_text and not sources) or len(hits) == 0
                if not item['should_reject']:
                    answer_kw = keyword_coverage(answer_text, item.get('gold_keywords') or [])
                sources_summary = [
                    {'page': s.get('page'), 'evidence_type': s.get('evidence_type'), 'rerank_score': s.get('rerank_score')}
                    for s in sources
                ]

            record = {
                'id': item['id'],
                'category': item['category'],
                'should_reject': item['should_reject'],
                'question': item['question'],
                'expected_pages': item.get('expected_pages'),
                'first_hit_rank': first_rank,
                'top1_rerank_score': round(float(top1_rerank), 4) if top1_rerank is not None else None,
                'hit_count': len(hits),
                'top_pages': [h.get('page') for h in hits[:top_k]],
                'warning': warning,
                'rejected': rejected,
                'retrieval_seconds': ret_seconds,
                'e2e_seconds': e2e_seconds,
                'answer_keyword_score': round(answer_kw, 4) if answer_kw is not None else None,
                'has_citation': has_citation,
                'answer': answer_text[:400] if answer_text is not None else None,
                'sources': sources_summary,
            }
            record['bad_case_type'] = classify_bad_case(record, top_k=top_k)
            records.append(record)
    finally:
        if client_ctx is not None:
            client_ctx.__exit__(None, None, None)

    return {
        'mode': mode,
        'config': {
            'retrieval_mode': settings.retrieval_mode,
            'rerank_enabled': settings.rerank_enabled,
            'rerank_min_score': settings.rerank_min_score,
            'rerank_reject_threshold': settings.rerank_reject_threshold,
            'top_k': top_k,
        },
        'metrics': compute_metrics(records, top_k=top_k),
        'records': records,
    }


def render_markdown(report: dict, *, top_k: int) -> str:
    lines = ['# Multimodal RAG 评测报告', '']
    lines.append('## 1. 消融实验总表')
    lines.append('')
    lines.append(f'| 模式 | Recall@{top_k} | MRR | 表格类 Recall@{top_k} | 库外拒答准确率 | 误拒率 | 答案关键词命中 | 检索 P50 (s) | 端到端 P50 (s) |')
    lines.append('| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |')

    def fmt(val):
        if val is None:
            return '-'
        return f'{val * 100:.1f}%'

    for name, res in report['modes'].items():
        m = res['metrics']
        tbl = m['by_category'].get('table', {}).get(f'recall@{top_k}')
        lines.append(
            f"| `{name}` | {fmt(m.get(f'recall@{top_k}'))} | {m.get('mrr') or '-'} | "
            f"{fmt(tbl)} | {fmt(m.get('reject_accuracy'))} | {fmt(m.get('false_reject_rate'))} | "
            f"{fmt(m.get('answer_keyword_acc'))} | {m.get('retrieval_p50_s')} | {m.get('e2e_p50_s') or '-'} |"
        )

    if report.get('threshold_sweep'):
        lines.extend(['', '## 2. Reranker 拒答阈值标定（基于 `hybrid_raw` Top-1 分数）', ''])
        lines.append('| Threshold | 正样本保留率 | 库外拒答准确率 | Balanced F1 |')
        lines.append('| :---: | :---: | :---: | :---: |')
        for row in report['threshold_sweep']:
            lines.append(
                f"| `{row['threshold']:.2f}` | {row['positive_retention'] * 100:.1f}% | "
                f"{row['reject_accuracy'] * 100:.1f}% | {row['balanced_f1'] * 100:.1f}% |"
            )

    last_mode = list(report['modes'].keys())[-1]
    bad_cases = [r for r in report['modes'][last_mode]['records'] if r.get('bad_case_type')]
    lines.extend(['', f'## 3. Bad Case 明细（`{last_mode}`，共 {len(bad_cases)} 条）', ''])
    for bc in bad_cases[:20]:
        lines.append(
            f"- **{bc['id']}** [`{bc['category']}` / `{bc['bad_case_type']}`] {bc['question']} "
            f"（期望页码 `{bc['expected_pages']}`，命中页码 `{bc['top_pages']}`，Top-1 Rerank `{bc['top1_rerank_score']}`）"
        )
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True, help='Path to JSONL evaluation dataset')
    parser.add_argument('--document-ids', default='', help='Comma-separated document IDs (empty = all searchable docs)')
    parser.add_argument('--modes', default='bm25,hybrid_raw,hybrid_gated',
                        help='Comma-separated modes from: bm25,hybrid_raw,hybrid_gated')
    parser.add_argument('--top-k', type=int, default=5)
    parser.add_argument('--min-score', type=float, default=None, help='Override rerank_min_score for hybrid_gated')
    parser.add_argument('--reject-threshold', type=float, default=None,
                        help='Override rerank_reject_threshold for hybrid_gated')
    parser.add_argument('--sweep-thresholds', default='0.15,0.20,0.25,0.30,0.35,0.40,0.45,0.50')
    parser.add_argument('--skip-generation', action='store_true',
                        help='Evaluate retrieval + rerank + rejection gate only (faster, no LLM calls)')
    parser.add_argument('--output-json', type=Path, default=ROOT / 'logs' / 'eval_report.json')
    parser.add_argument('--output-md', type=Path, default=ROOT / 'logs' / 'eval_report.md')
    args = parser.parse_args()

    from app.core.config import get_settings
    from app.db.session import create_db_engine, session_factory

    dataset = load_dataset(args.dataset)
    doc_ids = [d.strip() for d in args.document_ids.split(',') if d.strip()] or None
    modes = [m.strip() for m in args.modes.split(',') if m.strip()]
    for mode in modes:
        if mode not in MODE_CONFIGS:
            raise SystemExit(f'Unsupported mode: {mode}')

    settings = get_settings()
    engine = create_db_engine(settings)
    factory = session_factory(engine)
    report = {'dataset': str(args.dataset), 'top_k': args.top_k, 'modes': {}, 'threshold_sweep': []}
    try:
        for mode in modes:
            print(f'[eval] Running mode={mode} on {len(dataset)} questions...', flush=True)
            report['modes'][mode] = evaluate_mode(
                factory, settings, dataset,
                mode=mode, document_ids=doc_ids, top_k=args.top_k,
                skip_generation=args.skip_generation,
                min_score_override=args.min_score,
                reject_threshold_override=args.reject_threshold,
            )
    finally:
        engine.dispose()

    if 'hybrid_raw' in report['modes'] and args.sweep_thresholds:
        thresholds = [float(x.strip()) for x in args.sweep_thresholds.split(',') if x.strip()]
        report['threshold_sweep'] = sweep_thresholds(report['modes']['hybrid_raw']['records'], thresholds)

    markdown = render_markdown(report, top_k=args.top_k)
    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_md.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    args.output_md.write_text(markdown, encoding='utf-8')
    print('\n' + markdown)
    print(f'Saved JSON report -> {args.output_json}')
    print(f'Saved Markdown report -> {args.output_md}')


if __name__ == '__main__':
    main()
