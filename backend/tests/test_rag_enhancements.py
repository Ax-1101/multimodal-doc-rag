"""Unit tests for cross-page table header inheritance, semantic chunking, rerank thresholds, and eval metrics."""
import io
import json
from pathlib import Path
import sys

from PIL import Image
import pytest

from app.core.config import Settings
from app.services.chunking import build_chunks
from app.services.elasticsearch_store import ElasticsearchStore
from app.services.llm_client import LLMClient
from app.services.mineru_artifacts import load_artifacts
from app.services.reranker import RerankerClient, apply_score_thresholds
from tests.test_rag import chat_api, model_server, png


def _write_multipage_table_doc(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    stream = io.BytesIO()
    Image.new('RGB', (40, 30), 'green').save(stream, format='PNG')
    (directory / 'diagram.png').write_bytes(stream.getvalue())
    (directory / 'doc.md').write_text('# 设备参数\n内容', encoding='utf-8')
    payload = {'pages': [
        {'page_idx': 0, 'blocks': [
            {'type': 'title', 'content': '第三章 电机参数与维护', 'bbox': [0.1, 0.05, 0.9, 0.12]},
            {'type': 'text', 'content': '本章节描述核心型号的额定参数。' * 40, 'bbox': [0.1, 0.14, 0.9, 0.45]},
            {'type': 'table', 'content': (
                '<table><tr><th>型号</th><th>额定功率</th><th>防护等级</th></tr>'
                '<tr><td>M100</td><td>15kW</td><td>IP54</td></tr></table>'
            ), 'captions': ['表3-1 电机参数表'], 'bbox': [0.1, 0.5, 0.9, 0.9]},
            {'type': 'footer', 'content': '第 1 页', 'bbox': [0.4, 0.92, 0.6, 0.98]},
        ]},
        {'page_idx': 1, 'blocks': [
            {'type': 'header', 'content': '设备维护手册', 'bbox': [0.1, 0.01, 0.9, 0.05]},
            {'type': 'table', 'content': (
                '<table><tr><td>M200</td><td>30kW</td><td>IP65</td></tr>'
                '<tr><td>M300</td><td>45kW</td><td>IP66</td></tr></table>'
            ), 'bbox': [0.1, 0.1, 0.9, 0.5]},
            {'type': 'image', 'content': '', 'image_source': 'diagram.png', 'bbox': [0.1, 0.55, 0.8, 0.85]},
        ]},
        {'page_idx': 2, 'blocks': [
            # Different table with explicit caption and different column count must NOT inherit.
            {'type': 'table', 'content': (
                '<table><tr><th>故障码</th><th>处理方案</th></tr>'
                '<tr><td>E01</td><td>检查电源</td></tr></table>'
            ), 'captions': ['表3-2 故障排查表'], 'bbox': [0.1, 0.1, 0.9, 0.5]},
        ]},
    ]}
    (directory / 'structured_content.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def test_cross_page_table_inherits_header_and_propagates_section_title(tmp_path):
    _write_multipage_table_doc(tmp_path)
    artifact = load_artifacts(tmp_path, 'parsed/d/v1')
    page2_table = artifact['pages'][1]['blocks'][1]
    assert page2_table['continued_from_page'] == 1
    assert page2_table['inherited_header'] == '型号 | 额定功率 | 防护等级'
    assert page2_table['table_rows'][0] == '型号 | 额定功率 | 防护等级'
    assert page2_table['text'].startswith('型号 | 额定功率 | 防护等级\nM200 | 30kW | IP65')
    assert page2_table['section_title'] == '第三章 电机参数与维护'

    # Unrelated table on page 3 must not inherit header from page 2.
    page3_table = artifact['pages'][2]['blocks'][0]
    assert 'continued_from_page' not in page3_table
    assert page3_table['table_rows'][0] == '故障码 | 处理方案'

    chunks = build_chunks(document_id='d1', version=1, filename='manual.pdf', artifact=artifact)
    cont_chunk = next(c for c in chunks if c['page'] == 2 and c['evidence_type'] == 'table')
    assert cont_chunk['table_header_inherited'] is True
    assert '[章节：第三章 电机参数与维护]' in cont_chunk['search_text']
    assert '型号 | 额定功率 | 防护等级' in cont_chunk['text']
    # Verbatim offset invariant always holds.
    assert cont_chunk['text'] == page2_table['text'][cont_chunk['char_offset']:cont_chunk['char_end']]

    img_chunk = next(c for c in chunks if c['page'] == 2 and c['evidence_type'] == 'image')
    assert '[章节：第三章 电机参数与维护]' in img_chunk['search_text']


def test_long_single_table_repeats_header_in_search_text_without_breaking_offsets():
    rows = ['型号 | 功率 | 说明'] + [f'M{i:03d} | {i}kW | 工业级标准运行参数说明行' for i in range(1, 35)]
    table_text = '\n'.join(rows)
    artifact = {'schema_version': 2, 'pages': [{'page': 1, 'blocks': [{
        'block_index': 0, 'type': 'table', 'evidence_type': 'table', 'content': '',
        'table_rows': rows, 'text': table_text, 'text_origin': 'content',
        'section_title': '参数汇总', 'bbox': [0.1, 0.1, 0.9, 0.9], 'image_keys': [],
    }]}]}
    chunks = build_chunks(document_id='d1', version=1, filename='t.pdf', artifact=artifact, max_chars=300)
    assert len(chunks) >= 3
    for idx, chunk in enumerate(chunks):
        assert chunk['text'] == table_text[chunk['char_offset']:chunk['char_end']]
        assert '[章节：参数汇总]' in chunk['search_text']
        if idx > 0:
            assert chunk['table_header_inherited'] is True
            assert '[续表表头] 型号 | 功率 | 说明' in chunk['search_text']


def test_semantic_text_chunking_uses_sentence_boundaries_and_overlap():
    sentences = [f'第{i}条规则明确规定了设备定期巡检周期为{i * 7}天。' for i in range(1, 30)]
    full_text = ''.join(sentences)
    artifact = {'schema_version': 2, 'pages': [{'page': 1, 'blocks': [{
        'block_index': 0, 'type': 'text', 'evidence_type': 'text', 'content': full_text,
        'table_rows': [], 'text': full_text, 'text_origin': 'content',
        'section_title': '巡检规范', 'bbox': [0.1, 0.1, 0.9, 0.9], 'image_keys': [],
    }]}]}
    chunks = build_chunks(document_id='d1', version=1, filename='s.pdf', artifact=artifact, max_chars=260, overlap=60)
    assert len(chunks) >= 3
    for chunk in chunks[:-1]:
        assert chunk['text'].endswith('。')
        assert chunk['text'] == full_text[chunk['char_offset']:chunk['char_end']]
    # Verify consecutive chunks genuinely overlap.
    assert chunks[1]['char_offset'] < chunks[0]['char_end']


def test_rerank_threshold_filters_tail_and_rejects_low_top1_without_affecting_degraded():
    completed = [
        {'chunk_id': 'a', 'rerank_score': 0.72, 'rerank_status': 'completed'},
        {'chunk_id': 'b', 'rerank_score': 0.28, 'rerank_status': 'completed'},
        {'chunk_id': 'c', 'rerank_score': 0.09, 'rerank_status': 'completed'},
    ]
    kept, rejected = apply_score_thresholds(completed, min_score=0.20, reject_threshold=0.35)
    assert rejected is False and [h['chunk_id'] for h in kept] == ['a', 'b']

    low = [
        {'chunk_id': 'x', 'rerank_score': 0.21, 'rerank_status': 'completed'},
        {'chunk_id': 'y', 'rerank_score': 0.12, 'rerank_status': 'completed'},
    ]
    kept, rejected = apply_score_thresholds(low, min_score=0.20, reject_threshold=0.35)
    assert rejected is True and kept == []

    degraded = [{'chunk_id': 'd', 'score': 0.01, 'rerank_status': 'degraded'}]
    kept, rejected = apply_score_thresholds(degraded, min_score=0.20, reject_threshold=0.35)
    assert rejected is False and kept == degraded


def test_rag_short_circuits_on_low_rerank_score_without_calling_llm(chat_api, monkeypatch):
    api = chat_api
    api.settings.rerank_enabled = True
    api.settings.rerank_reject_threshold = 0.40
    monkeypatch.setattr(RerankerClient, 'score', lambda *a, **k: [0.12])
    monkeypatch.setattr(LLMClient, 'complete', lambda *a, **k: pytest.fail('LLM should not be called on rejected query'))
    answer = api.ask({'text': '火星银行利润是多少？', 'document_ids': [api.doc1]}).json()['assistant_message']
    assert answer['status'] == 'completed'
    assert '依据不足' in answer['content'] and answer['sources'] == []


def test_eval_rag_metrics_and_threshold_sweep():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
    import eval_rag

    records = [
        {'id': 'Q1', 'category': 'text', 'should_reject': False, 'first_hit_rank': 1, 'top1_rerank_score': 0.82,
         'rejected': False, 'retrieval_seconds': 0.2, 'e2e_seconds': 1.2, 'answer_keyword_score': 1.0,
         'has_citation': True, 'bad_case_type': None},
        {'id': 'Q2', 'category': 'table', 'should_reject': False, 'first_hit_rank': 2, 'top1_rerank_score': 0.55,
         'rejected': False, 'retrieval_seconds': 0.3, 'e2e_seconds': 1.5, 'answer_keyword_score': 1.0,
         'has_citation': True, 'bad_case_type': None},
        {'id': 'Q3', 'category': 'reject', 'should_reject': True, 'first_hit_rank': None, 'top1_rerank_score': 0.14,
         'rejected': True, 'retrieval_seconds': 0.1, 'e2e_seconds': 0.1, 'answer_keyword_score': None,
         'has_citation': False, 'bad_case_type': None},
    ]
    metrics = eval_rag.compute_metrics(records, top_k=5)
    assert metrics['recall@5'] == 1.0
    assert metrics['mrr'] == 0.75
    assert metrics['reject_accuracy'] == 1.0
    assert metrics['false_reject_rate'] == 0.0

    sweep = eval_rag.sweep_thresholds(records, [0.20, 0.60])
    assert sweep[0]['balanced_f1'] == 1.0
    assert sweep[1]['positive_retention'] == 0.5
