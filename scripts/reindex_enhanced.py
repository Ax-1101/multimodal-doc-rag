"""Re-normalize and re-index existing parsed documents without re-running MinerU.

Reads each completed document's persisted `structured_content.json` from `data/parsed/...`,
re-applies updated section tracking, cross-page table header inheritance, and enhanced
chunking (`search_text` + semantic overlap), rewrites `normalized.json`, and updates
the configured Elasticsearch BM25 index (and active vector generations when enabled).

Usage (on cloud GPU server):
  python scripts/reindex_enhanced.py
  python scripts/reindex_enhanced.py --document-ids <doc_id_1>,<doc_id_2> --skip-vectors
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from app.core.config import get_settings
from app.db.session import create_db_engine, session_factory
from app.repositories.document import DocumentRepository
from app.services.chunking import build_chunks
from app.services.elasticsearch_store import ElasticsearchStore
from app.services.images import resource_path
from app.services.mineru_artifacts import load_artifacts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--document-ids', default='', help='Comma-separated document IDs (empty = all searchable)')
    parser.add_argument('--skip-vectors', action='store_true', help='Only update normalized.json and BM25 ES index')
    args = parser.parse_args()

    settings = get_settings()
    engine = create_db_engine(settings)
    factory = session_factory(engine)
    store = ElasticsearchStore(settings)
    doc_ids = [d.strip() for d in args.document_ids.split(',') if d.strip()] or None

    summary = []
    try:
        with factory() as session:
            versions = DocumentRepository(session).searchable_versions(doc_ids, index_name=settings.es_index)
        if not versions:
            raise SystemExit('No searchable documents found.')

        vector_store = None
        if not args.skip_vectors and (settings.vector_enabled or settings.retrieval_mode == 'hybrid'):
            from app.services.vector_index import VectorIndex
            vector_store = VectorIndex(settings)

        for document_id, version in versions.items():
            with factory() as session:
                doc, task = DocumentRepository(session).source_record(document_id, version)
            if not task.artifact_key:
                summary.append({'document_id': document_id, 'status': 'skipped_no_artifact'})
                continue
            artifact_dir = resource_path(settings, task.artifact_key + '/normalized.json').parent
            artifact = load_artifacts(artifact_dir, task.artifact_key)
            artifact.update(document_id=document_id, version=version)
            chunks = build_chunks(
                document_id=document_id,
                version=version,
                filename=doc.original_filename,
                artifact=artifact,
            )
            tmp_path = artifact_dir / 'normalized.json.tmp'
            tmp_path.write_text(json.dumps(artifact, ensure_ascii=False), encoding='utf-8')
            tmp_path.replace(artifact_dir / 'normalized.json')

            store.index_chunks(chunks)
            if vector_store is not None:
                vector_store.index_chunks(chunks)

            inherited = sum(1 for c in chunks if c.get('table_header_inherited'))
            summary.append({
                'document_id': document_id,
                'filename': doc.original_filename,
                'version': version,
                'chunks': len(chunks),
                'table_header_inherited_chunks': inherited,
            })
            print(json.dumps(summary[-1], ensure_ascii=False), flush=True)
    finally:
        engine.dispose()

    print(json.dumps({'ok': True, 'reindexed': len(summary), 'items': summary}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
