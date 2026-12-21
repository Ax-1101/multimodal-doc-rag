"""Normalize observed MinerU pages into text, table and image evidence."""
from __future__ import annotations

from html.parser import HTMLParser
import json
import math
from pathlib import Path, PurePosixPath

from app.services.mineru_cli import MineruError


class TableContent(HTMLParser):
    """Keep cell/row boundaries and embedded image references, never execute HTML."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.cells, self.cell, self.images = [], [], [], []
        self.in_cell = False

    def handle_starttag(self, tag, attrs):
        if tag in ('td', 'th'):
            self.in_cell = True
            self.cell = []
        elif tag == 'br' and self.in_cell:
            self.cell.append(' ')
        elif tag == 'img':
            attrs = dict(attrs)
            if attrs.get('src'):
                self.images.append(attrs['src'])
            if self.in_cell and attrs.get('alt'):
                self.cell.append(attrs['alt'])

    def handle_data(self, data):
        if self.in_cell:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.in_cell:
            self.cells.append(' '.join(''.join(self.cell).split()))
            self.in_cell = False
        elif tag == 'tr':
            if self.cells:
                self.rows.append(' | '.join(self.cells))
                self.cells = []


TITLE_BLOCK_TYPES = frozenset({'title', 'paragraph_title', 'heading', 'section_title'})
DECORATIVE_BLOCK_TYPES = frozenset({'header', 'footer', 'page_number', 'page_footnote', 'aside_text'})


def evidence_type(block_type: str) -> str:
    return block_type if block_type in ('table', 'image') else 'text'


def _table_columns(row: str) -> int:
    return len(row.split(' | ')) if ' | ' in row else 1


def _is_continuation_table(prev_block: dict, curr_block: dict) -> bool:
    if prev_block.get('evidence_type') != 'table' or curr_block.get('evidence_type') != 'table':
        return False
    prev_rows = prev_block.get('table_rows') or []
    curr_rows = curr_block.get('table_rows') or []
    if not prev_rows or not curr_rows:
        return False
    prev_header = prev_rows[0].strip()
    curr_first = curr_rows[0].strip()
    if not prev_header or not curr_first or curr_first == prev_header:
        return False
    prev_cols = _table_columns(prev_header)
    if prev_cols < 2 or _table_columns(curr_first) != prev_cols:
        return False
    curr_captions = ' '.join(curr_block.get('captions') or []).strip()
    if curr_captions and not any(token in curr_captions.lower() for token in ('续表', '续', 'continued')):
        return False
    return True


def _apply_cross_page_table_headers(pages: list[dict]) -> None:
    """Propagate table column headers across page breaks for uncaptioned continuation tables."""
    for prev_page, curr_page in zip(pages, pages[1:]):
        prev_blocks = [b for b in prev_page['blocks']
                       if b.get('type') not in DECORATIVE_BLOCK_TYPES and (b.get('text') or b.get('table_rows'))]
        curr_blocks = [b for b in curr_page['blocks']
                       if b.get('type') not in DECORATIVE_BLOCK_TYPES and (b.get('text') or b.get('table_rows'))]
        if not prev_blocks or not curr_blocks:
            continue
        last_block, first_block = prev_blocks[-1], curr_blocks[0]
        if _is_continuation_table(last_block, first_block):
            prev_header = last_block['table_rows'][0]
            first_block['table_rows'] = [prev_header, *first_block['table_rows']]
            first_block['text'] = f"{prev_header}\n{first_block['text']}" if first_block['text'] else prev_header
            first_block['continued_from_page'] = prev_page['page']
            first_block['inherited_header'] = prev_header


def _annotate_sections(pages: list[dict]) -> None:
    """Propagate the active section heading across blocks and page boundaries."""
    current_section = ''
    for page in pages:
        for block in page['blocks']:
            if block.get('type') in TITLE_BLOCK_TYPES and block.get('text', '').strip():
                current_section = ' '.join(block['text'].split())[:120]
            block['section_title'] = current_section


def load_artifacts(directory: Path, artifact_key: str) -> dict:
    try:
        directory = directory.resolve()
        candidates = sorted(directory.rglob('structured_content.json'))
        if len(candidates) != 1:
            raise ValueError('expected one structured_content.json')
        source = candidates[0]
        markdown = list(source.parent.glob('*.md'))
        if not markdown or not any(p.read_text(encoding='utf-8').strip() for p in markdown):
            raise ValueError('missing Markdown')
        pages = json.loads(source.read_text(encoding='utf-8'))['pages']
        if not isinstance(pages, list) or not pages:
            raise ValueError('missing pages')
        result, seen = [], set()
        for page in pages:
            idx = page['page_idx']
            if type(idx) is not int or idx < 0 or idx in seen:
                raise ValueError('invalid page index')
            seen.add(idx)
            blocks = []
            for number, block in enumerate(page['blocks']):
                content = block.get('content', '')
                if not isinstance(content, str) or not isinstance(block['type'], str):
                    raise ValueError('unsupported block content')
                kind = evidence_type(block['type'])
                annotations = {}
                for field in ('captions', 'footnotes'):
                    annotations[field] = []
                    for note in block.get(field, []):
                        value = note if isinstance(note, str) else note['content']
                        if not isinstance(value, str):
                            raise ValueError('invalid annotation')
                        annotations[field].append(value)
                table = TableContent()
                if kind == 'table':
                    table.feed(content)
                    table.close()
                text = '\n'.join(table.rows) if table.rows else content
                references = [block['image_source']] if block.get('image_source') else []
                references.extend(table.images)
                images = []
                for image in dict.fromkeys(references):
                    path = PurePosixPath(image)
                    if path.is_absolute() or '\\' in image or ':' in image or '..' in path.parts:
                        raise ValueError('unsafe image reference')
                    target = (source.parent / image).resolve()
                    target.relative_to(directory.resolve())
                    if not target.is_file() or not target.stat().st_size:
                        raise ValueError('missing image')
                    images.append(f'{artifact_key}/{target.relative_to(directory).as_posix()}')
                bbox = block.get('bbox')
                if bbox is not None and (not isinstance(bbox, list) or len(bbox) != 4 or
                    any(type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x <= 1 for x in bbox)
                    or bbox[0] > bbox[2] or bbox[1] > bbox[3]):
                    raise ValueError('invalid normalized bbox')
                blocks.append({'block_index': number, 'type': block['type'], 'evidence_type': kind,
                    'content': content, **annotations, 'table_rows': table.rows,
                    'text': '\n'.join([text, *annotations['captions'], *annotations['footnotes']]).strip(),
                    'text_origin': 'content', 'bbox': bbox, 'image_keys': images})
            # An image without OCR/caption still needs its own searchable evidence.
            # Context is explicitly labelled; it is never presented as a visual description.
            for number, block in enumerate(blocks):
                if not block['text'] and block['image_keys']:
                    neighbors = [b['text'][:400] for b in blocks[max(0, number - 1):number + 2]
                                 if b['evidence_type'] == 'text' and b['text']]
                    block['text'] = ('图片证据（无文字说明）' if block['evidence_type'] == 'image' else '表格证据（无文字说明）')
                    if neighbors:
                        block['text'] += '\n同页相邻正文：' + '\n'.join(neighbors)
                    block['text_origin'] = 'page_context'
            result.append({'page': idx + 1, 'blocks': blocks})
        if seen != set(range(len(pages))):
            raise ValueError('non-contiguous page indexes')
        if not any(b['text'] for p in result for b in p['blocks']):
            raise ValueError('no searchable evidence')
        ordered = sorted(result, key=lambda p: p['page'])
        _annotate_sections(ordered)
        _apply_cross_page_table_headers(ordered)
        return {'schema_version': 2, 'pages': ordered}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise MineruError('ARTIFACT_INVALID', 'MinerU 产物结构、页码或图片关联无效', retryable=False) from exc
