"""Bounded evidence chunks with semantic boundaries, overlap, and context enrichment."""
from __future__ import annotations

from app.services.mineru_artifacts import TITLE_BLOCK_TYPES, evidence_type

_SENTENCE_BREAKS = ('\n\n', '\n', '。', '！', '？', '；', '. ', '! ', '? ', '; ')


def _find_text_boundary(text: str, start: int, end: int) -> int:
    """Prefer paragraph, newline, or sentence endings in the latter half of a chunk."""
    floor = start + max(1, (end - start) // 2)
    for delimiter in _SENTENCE_BREAKS:
        pos = text.rfind(delimiter, floor, end)
        if pos != -1:
            candidate = pos + len(delimiter)
            if candidate > start:
                return candidate
    return end


def text_spans(text: str, max_chars: int, *, table: bool, overlap: int = 0):
    effective_overlap = 0 if table or overlap <= 0 or max_chars < 200 else min(overlap, max_chars // 4)
    start = 0
    length = len(text)
    while start < length:
        end = min(start + max_chars, length)
        if end < length:
            if table:
                # Prefer whole rows; exceptionally long rows still obey the size bound.
                boundary = text.rfind('\n', start, end)
                if boundary >= start:
                    end = boundary + 1
            else:
                end = _find_text_boundary(text, start, end)
        yield start, end
        if end >= length:
            break
        if effective_overlap > 0:
            next_start = max(start + 1, end - effective_overlap)
            # Snap overlap start forward slightly to avoid opening mid-sentence when convenient.
            snap_limit = min(end - 1, next_start + 40)
            for delimiter in ('\n', '。', '！', '？', '；', '. '):
                pos = text.find(delimiter, next_start, snap_limit)
                if pos != -1 and pos + len(delimiter) < end:
                    next_start = pos + len(delimiter)
                    break
            start = next_start
        else:
            start = end


def _build_search_text(slice_text: str, *, block: dict, kind: str, offset: int) -> tuple[str, bool]:
    """Attach section heading and continuation table header without mutating verbatim slice offsets."""
    prefixes: list[str] = []
    section = (block.get('section_title') or '').strip()
    if section and block.get('type') not in TITLE_BLOCK_TYPES and not slice_text.lstrip().startswith(section):
        prefixes.append(f'[章节：{section}]')
    header_inherited = bool(kind == 'table' and block.get('continued_from_page'))
    if kind == 'table' and offset > 0:
        rows = block.get('table_rows') or []
        header = rows[0].strip() if rows else (block.get('text', '').splitlines()[0].strip() if block.get('text') else '')
        if header and not slice_text.lstrip().startswith(header):
            prefixes.append(f'[续表表头] {header}')
            header_inherited = True
    if not prefixes:
        return slice_text, header_inherited
    return '\n'.join([*prefixes, slice_text]), header_inherited


def build_chunks(*, document_id: str, version: int, filename: str,
                 artifact: dict, max_chars: int = 1200, overlap: int = 150) -> list[dict]:
    if max_chars <= 0:
        raise ValueError('max_chars must be positive')
    if overlap < 0:
        raise ValueError('overlap must be non-negative')
    chunks = []
    for page in artifact['pages']:
        page_images = sorted({key for b in page['blocks'] for key in b['image_keys']})
        for block in page['blocks']:
            text = block['text']
            kind = block.get('evidence_type', evidence_type(block['type']))
            for offset, end in text_spans(text, max_chars, table=kind == 'table', overlap=overlap):
                slice_text = text[offset:end]
                if not slice_text.strip():
                    continue
                search_text, header_inherited = _build_search_text(
                    slice_text, block=block, kind=kind, offset=offset)
                chunks.append({
                    'chunk_id': f'{document_id}:{version}:{page["page"]}:{block["block_index"]}:{offset}',
                    'document_id': document_id, 'version': version, 'filename': filename,
                    'page': page['page'], 'block_index': block['block_index'],
                    'evidence_type': kind, 'text_origin': block.get('text_origin', 'content'),
                    'char_offset': offset, 'char_end': end, 'bbox': block['bbox'],
                    'image_keys': block['image_keys'], 'page_image_keys': page_images,
                    'section_title': (block.get('section_title') or '').strip(),
                    'table_header_inherited': header_inherited,
                    'chunk_index': len(chunks), 'text': slice_text, 'search_text': search_text,
                })
    return chunks
