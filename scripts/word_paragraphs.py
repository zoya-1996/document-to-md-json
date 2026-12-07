"""Restore paragraph boundaries and spacing when native Word text agrees with the render."""
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
import posixpath
import re
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from native_text import BULLET, union

# These require Word's visibility, field evaluation, or an independent object representation.
_COMPLEX = set('drawing pict object fldChar fldSimple instrText del ins moveFrom moveTo '
               'oMath oMathPara sdt AlternateContent sym footnoteReference endnoteReference '
               'commentReference vanish webHidden br cr ruby noBreakHyphen softHyphen'.split())
_PLAIN = {'paragraph', 'heading', 'list_item'}
_MARK = re.compile(r'^\s*(?:(?:第[〇零一二三四五六七八九十百千万\d]+[章节篇部])|'
                   r'(?:[（(][〇零一二三四五六七八九十百千万\dA-Za-z]+[）)])|'
                   r'(?:[〇零一二三四五六七八九十百千万]+[、.．])|'
                   r'(?:\d+(?:[.．]\d+)+(?:[.．、])?)|(?:\d+[)、.．])|'
                   r'(?:\d+(?=\s))|(?:[a-zA-Z][.)、])|[·•▪●○◦\uf000-\uf8ff①-⑳])\s*')


def _key(text):
    return ''.join(text.split())


@dataclass
class Paragraph:
    number: int
    text: str
    level: int
    numbered: bool
    bullet: bool


def _path(base, target):
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(target))).lstrip('/')


def _related(z, base, relation):
    folder, name = posixpath.split(base)
    relpath = posixpath.join(folder, '_rels', name + '.rels')
    if relpath not in z.NameToInfo:
        return None
    for r in ET.fromstring(z.read(relpath)):
        if r.get('Type', '').endswith('/' + relation) and r.get('TargetMode') != 'External':
            return _path(base, r.get('Target', ''))
    return None


def _styles(z, part, w):
    path = _related(z, part, 'styles')
    nodes = {} if not path else {s.get(w+'styleId'): s for s in
                                  ET.fromstring(z.read(path)).findall(w+'style')}
    styles = {}
    for style in nodes:
        name, seen, level, numbered = style, set(), None, None
        while name in nodes and name not in seen:
            seen.add(name)
            node = nodes[name]
            outline = node.find('./'+w+'pPr/'+w+'outlineLvl')
            label = node.find(w+'name')
            heading = re.fullmatch(r'heading\s*([1-9])', label.get(w+'val', '') if label is not None else '', re.I)
            if level is None:
                if outline is not None and outline.get(w+'val', '').isdigit():
                    level = int(outline.get(w+'val')) + 1
                elif heading:
                    level = int(heading.group(1))
            num = node.find('./'+w+'pPr/'+w+'numPr/'+w+'numId')
            if numbered is None and num is not None:
                numbered = num.get(w+'val', '0') != '0'
            parent = node.find(w+'basedOn')
            name = parent.get(w+'val') if parent is not None else None
        styles[style] = (level or 0, bool(numbered))
    return styles


def _bullet_levels(z, part, w):
    path = _related(z, part, 'numbering')
    if not path:
        return set()
    root = ET.fromstring(z.read(path))
    abstracts = {n.get(w+'abstractNumId'): {lv.get(w+'ilvl'):lv for lv in n.findall(w+'lvl')}
                 for n in root.findall(w+'abstractNum')}
    bullets = set()
    for num in root.findall(w+'num'):
        link = num.find(w+'abstractNumId')
        levels = dict(abstracts.get(link.get(w+'val') if link is not None else None, {}))
        for override in num.findall(w+'lvlOverride'):
            lvl = override.find(w+'lvl')
            if lvl is not None:
                levels[override.get(w+'ilvl')] = lvl
        for ilvl, lvl in levels.items():
            fmt = lvl.find(w+'numFmt')
            if fmt is not None and fmt.get(w+'val') == 'bullet':
                bullets.add((num.get(w+'numId'), ilvl))
    return bullets


def _story(source):
    with ZipFile(source) as z:
        part = _related(z, '', 'officeDocument')
        if not part:
            raise ValueError('缺少 Word 主文档关系')
        root = ET.fromstring(z.read(part))
        w = root.tag.rsplit('}', 1)[0] + '}'
        styles = _styles(z, part, w)
        bullet_levels = _bullet_levels(z, part, w)
    body = root.find(w+'body')
    if body is None:
        raise ValueError('缺少 Word 正文')
    pieces, paras, number, offset = [], {}, 0, 0
    field_depth = 0
    for node in body:
        para = None
        if node.tag == w+'p':
            number += 1
            # Exclude pPr, where tab stops, hidden paragraph marks and historical
            # formatting do not themselves contribute visible paragraph text.
            content = [e for child in node if child.tag != w+'pPr' for e in child.iter()]
            in_field = bool(field_depth)
            for e in content:
                if e.tag == w+'fldChar':
                    mode = e.get(w+'fldCharType')
                    if mode == 'begin':
                        field_depth += 1
                    elif mode == 'end':
                        field_depth = max(0, field_depth - 1)
            if not in_field and not any(e.tag.rsplit('}', 1)[-1] in _COMPLEX for e in content):
                text = ''.join((e.text or '') if e.tag == w+'t' else '\t' for e in content
                               if e.tag == w+'t' or e.tag == w+'tab').strip()
                if not _key(text):
                    continue
                style = node.find('./'+w+'pPr/'+w+'pStyle')
                level, numbered = styles.get(style.get(w+'val') if style is not None else None, (0, False))
                outline = node.find('./'+w+'pPr/'+w+'outlineLvl')
                if outline is not None and outline.get(w+'val', '').isdigit():
                    level = int(outline.get(w+'val')) + 1
                num = node.find('./'+w+'pPr/'+w+'numPr/'+w+'numId')
                bullet = False
                if num is not None:
                    num_id = num.get(w+'val', '0')
                    numbered = num_id != '0'
                    ilvl = node.find('./'+w+'pPr/'+w+'numPr/'+w+'ilvl')
                    bullet = (num_id, ilvl.get(w+'val') if ilvl is not None else '0') in bullet_levels
                para = Paragraph(number, text, min(level, 6) if level <= 9 else 0, numbered, bullet)
        value = _key(para.text) if para else '\0'
        if para:
            paras[offset] = para
        pieces.append(value)
        offset += len(value)
    return ''.join(pieces), paras


@dataclass
class Unit:
    block: int
    text: str
    sources: list
    choices: list
    hit: tuple = None


def _units(i, block, page_lines):
    # Splitting an existing PDF block is safe only with the coordinates and
    # exact text of every constituent visual line. Otherwise keep it atomic.
    lines = []
    for src in block['source']:
        x, y, r, b = src['bbox']
        for line in page_lines.get(src['page'], ()):
            a, t, c, d = line['bbox']
            if x-.02 <= a and c <= r+.02 and y-.02 <= t and d <= b+.02:
                lines.append((line['text'], [{'page':src['page'], 'bbox':line['bbox']}]))
    if len(lines) < 2 or ''.join(_key(t) for t, _ in lines) != _key(block['text']):
        lines = [(block['text'], block['source'])]
    for t, src in lines:
        choices = [(_key(t), '')]
        m = _MARK.match(t)
        if m and _key(t[m.end():]):
            choices.append((_key(t[m.end():]), t[:m.end()]))
        yield Unit(i, t, src, choices)


def _locate(stream, paras, units):
    # Index only requested prefixes, once. Short or repeated text is resolved
    # between unique neighboring anchors; arbitrary first occurrences are unsafe.
    width = 12
    postings = {s[:width]: [] for u in units for s, _ in u.choices if len(s) >= width}
    for i in range(len(stream)-width+1):
        hits = postings.get(stream[i:i+width])
        if hits is not None and len(hits) < 65:
            hits.append(i)

    def allowed(pos, marker):
        return not marker or (pos in paras and paras[pos].numbered)

    previous = 0
    for u in units:
        for s, marker in u.choices:
            hits = postings.get(s[:width], ())
            if not s or len(s) < width or len(hits) > 64:
                continue
            positions = [p for p in hits if stream.startswith(s, p) and allowed(p, marker)]
            if len(positions) == 1 and positions[0] >= previous:
                p = positions[0]
                u.hit = (p, p+len(s), marker)
                previous = p+len(s)
                break
    following = len(stream)
    bounds = [0]*len(units)
    for i in range(len(units)-1, -1, -1):
        bounds[i] = following
        if units[i].hit:
            following = units[i].hit[0]
    previous = 0
    for i, u in enumerate(units):
        if not u.hit:
            upper = bounds[i]
            for s, marker in u.choices:
                if not s or upper - previous > 8192:
                    continue
                pos = stream.find(s, previous, upper)
                if pos < 0 or not allowed(pos, marker):
                    continue
                # Even adjacent fragments can duplicate an omitted drawing,
                # header or field. Only accept a unique match in the interval.
                if stream.find(s, pos+1, upper) >= 0:
                    continue
                u.hit = (pos, pos+len(s), marker)
                break
        if u.hit:
            previous = u.hit[1]


def _restored(para, text, old, opening, sources):
    by_page = defaultdict(list)
    for src in sources:
        by_page[src['page']].append(src['bbox'])
    source = [dict(page=n, bbox=union(boxes)) for n, boxes in by_page.items()]
    # Preserve source headings/lists if their opening is unchanged. Subsequent
    # paragraphs split from the same visual block do not inherit that heading.
    kind = old['type'] if opening else 'paragraph'
    if para.level:
        kind = 'heading'
    elif text != para.text and para.numbered and kind != 'heading':
        kind = 'list_item'
    out = dict(type=kind, text=text, markdown=text, page_start=source[0]['page'],
               page_end=source[-1]['page'], source=source, word_paragraph=para.number)
    if kind == 'heading':
        out['level'] = para.level or old.get('level') or 1
        out['markdown'] = '#'*out['level'] + ' ' + text
    elif kind == 'list_item':
        out['markdown'] = BULLET.sub('- ', text, count=1)
    return out


def _short_move(actual, expected):
    """Accept a single displaced run of up to four characters, such as a raised citation."""
    if len(actual) != len(expected):
        return False
    start, end = 0, len(actual)
    while start < end and actual[start] == expected[start]:
        start += 1
    while end > start and actual[end-1] == expected[end-1]:
        end -= 1
    a, b = actual[start:end], expected[start:end]
    return not a or any(a[k:]+a[:k] == b or a[-k:]+a[:-k] == b for k in range(1, min(5, len(a))))


def _word_difference(para, raw, units):
    """Locate a directly observable disagreement via an unambiguous paragraph opening."""
    expected = _key(para.text)
    if len(expected) < 16 or expected.replace('\u200b', '') in raw.replace('\u200b', ''):
        return None
    prefix = expected[:12]
    start = raw.find(prefix)
    if start < 0 or raw.find(prefix, start+1) >= 0:
        return None
    pos = start + len(prefix)
    while pos < len(raw) and pos-start < len(expected) and raw[pos] == expected[pos-start]:
        pos += 1
    offset = 0
    for unit in units:
        offset += len(_key(unit.text))
        if pos < offset:
            break
    src = unit.sources[0]
    original = [i for i, c in enumerate(para.text) if not c.isspace()]
    index = original[min(pos-start, len(original)-1)]
    expected_excerpt = para.text if len(para.text) <= 120 else para.text[max(0,index-24):index+32]
    return dict(kind='word_paragraph', page=src['page'], bbox=src['bbox'],
                detail=f'Word 第 {para.number} 段与渲染文字有差异，请对照原文片段「{expected_excerpt}」核对。')


def _bounded_gaps(out, paras, stats, page_lines):
    # Two independently proven native neighbors identify the enclosed paragraphs.
    by_number = {p.number:offset for offset, p in paras.items()}
    starts = list(paras)
    matches = [i for i, b in enumerate(out) if 'word_paragraph' in b]
    restored, issues, cursor = [], [], 0
    for l, r in zip(matches, matches[1:]):
        if l+1 == r:
            continue
        gap = out[l+1:r]
        if any(b['type'] not in _PLAIN for b in gap):
            continue
        left, end = by_number[out[l]['word_paragraph']], by_number[out[r]['word_paragraph']]
        begin = left + len(_key(paras[left].text))
        first, last = bisect_left(starts, begin), bisect_left(starts, end)
        if last <= first or last-first > 12 or end-begin > 8192:
            continue
        raw = ''.join(b['text'] for b in gap)
        para = paras.get(begin)
        if para and begin+len(_key(para.text)) == end:
            marker = _MARK.match(raw) if para.numbered else None
            expected = _key(para.text)
            prefixes = ('', marker.group()) if marker else ('',)
            prefix = next((p for p in prefixes if _short_move(_key(raw[len(p):]), expected)), None)
            if prefix is not None:
                sources = [src for b in gap for src in b['source']]
                restored.extend(out[cursor:l+1])
                restored.append(_restored(para, prefix + para.text, gap[0], True, sources))
                cursor = r
                stats['matched_paragraphs'] += 1
                stats['restored_blocks'] += len(gap)
                stats['fallback_blocks'] -= len(gap)
                stats['reordered_paragraphs'] += int(_key(raw[len(prefix):]) != expected)
                continue
        # Report concrete disagreements only inside a bounded passage, using
        # the precise visual line when it is available. Complex fields remain
        # the render's responsibility and never contribute native candidates.
        units = [u for b in gap for u in _units(0, b, page_lines)]
        normalized = _key(raw)
        for pos in starts[first:last]:
            issue = _word_difference(paras[pos], normalized, units)
            if issue:
                issues.append(issue)
    restored.extend(out[cursor:])
    return restored, issues


def _symbol_bullets(out, paras, pdf):
    """Only translate an isolated Symbol-font list marker confirmed by OOXML numbering."""
    native = {p.number:p for p in paras.values() if p.bullet}
    symbol = '\uf0b7'
    boxes = {}
    for block in out:
        para = native.get(block.get('word_paragraph'))
        if (not para or block['type'] != 'list_item' or
                not block['text'].startswith(symbol) or block['text'][1:].lstrip() != para.text):
            continue
        n = block['page_start']
        if n not in boxes:
            boxes[n] = [sp['bbox'] for row in pdf[n-1].get_text('dict', flags=0)['blocks']
                        for line in row.get('lines', ()) for sp in line['spans']
                        if sp['text'].strip() == symbol and
                        sp['font'].split('+')[-1].casefold() in {'symbol', 'opensymbol'}]
        x, y, r, b = block['source'][0]['bbox']
        if any(x-.1 <= (a+c)/2 <= r+.1 and y-.1 <= (t+d)/2 <= b+.1
               and abs(t-y) <= d-t+1 for a, t, c, d in boxes[n]):
            block['word_list_marker'] = symbol
            block['markdown'] = '- ' + para.text


def restore_paragraphs(source, pdf, pages, blocks, scope):
    """Replace whole render blocks only at proven native/visual paragraph boundaries."""
    stats = dict(native_paragraphs=0, matched_paragraphs=0, fallback_blocks=0,
                 restored_blocks=0, reordered_paragraphs=0)
    try:
        stream, paras = _story(source)
    except (OSError, BadZipFile, KeyError, ValueError, ET.ParseError, RuntimeError, NotImplementedError) as exc:
        stats['fallback_reason'] = str(exc)
        stats['fallback_blocks'] = sum(b['type'] in _PLAIN for b in blocks)
        return blocks, stats, []
    stats['native_paragraphs'] = len(paras)
    page_lines = {p['page']:p['lines'] for p in pages if not p.get('excluded')}
    groups = {}
    for i, block in enumerate(blocks):
        if (block['type'] in _PLAIN and block['page_start'] >= scope['first_page']
                and block['page_end'] <= scope['last_page']):
            groups[i] = list(_units(i, block, page_lines))
    _locate(stream, paras, [u for us in groups.values() for u in us])
    replacements, pending, next_pos = {}, [], None
    ends = {p + len(_key(para.text)) for p, para in paras.items()}
    for i, us in groups.items():
        if not all(u.hit for u in us) or any(a.hit[1] != b.hit[0] for a, b in zip(us, us[1:])):
            pending.clear()
            continue
        begin, end = us[0].hit[0], us[-1].hit[1]
        if pending and (begin != next_pos or pending[-1].block + 1 != i):
            pending.clear()
        if not pending and begin not in paras:
            continue
        pending.extend(us)
        next_pos = end
        if end not in ends:
            continue
        # Each native breakpoint must be a visual unit boundary. In particular,
        # never apportion a line's coordinates from the relative text length.
        chunks, section = [], []
        for u in pending:
            if u.hit[0] in paras:
                if section:
                    chunks.append(section)
                section = []
            section.append(u)
        chunks.append(section)
        if all(s[0].hit[0] in paras and
               s[-1].hit[1] == s[0].hit[0] + len(_key(paras[s[0].hit[0]].text)) for s in chunks):
            first_block = pending[0].block
            new = []
            for chunk in chunks:
                first = chunk[0]
                para = paras[first.hit[0]]
                old = blocks[first.block]
                sources = [src for u in chunk for src in u.sources]
                new.append(_restored(para, first.hit[2] + para.text, old,
                                     first is groups[first.block][0], sources))
            replacements[first_block] = (i+1, new)
            stats['restored_blocks'] += i+1-first_block
            stats['matched_paragraphs'] += len(chunks)
        pending.clear()
    stats['fallback_blocks'] = len(groups) - stats['restored_blocks']
    out, i = [], 0
    while i < len(blocks):
        if i in replacements:
            i, new = replacements[i]
            out.extend(new)
        else:
            out.append(blocks[i])
            i += 1
    out, issues = _bounded_gaps(out, paras, stats, page_lines)
    _symbol_bullets(out, paras, pdf)
    return out, stats, issues
