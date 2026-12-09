"""Cross-check the Word main story against its local paginated render."""
from bisect import bisect_left
from collections import Counter
import hashlib
import posixpath
import re
from urllib.parse import unquote
import xml.etree.ElementTree as ET
import zipfile

import pymupdf
from native_images import render_figure, save_figure
from native_regions import _md_table


def _tag(node):
    return node.tag.rsplit('}', 1)[-1]


def _attr(node, local):
    return next((v for k, v in node.attrib.items() if k.rsplit('}', 1)[-1] == local), '')


def _key(text):
    # Ignore layout whitespace, but keep every digit, symbol and punctuation mark.
    return ''.join(text.split())


def _table_data(table):
    rows = []
    for row in table:
        if _tag(row) != 'tr':
            continue
        values = []
        for cell in row:
            if _tag(cell) == 'tc':
                paragraphs = [''.join(t.text or '' for t in p.iter() if _tag(t) == 't')
                              for p in cell if _tag(p) == 'p']
                values.append('\n'.join(paragraphs))
        rows.append(values)
    complicated = {'gridSpan', 'vMerge', 'hMerge', 'gridBefore', 'gridAfter', 'drawing',
                   'oMath', 'del', 'ins', 'fldChar', 'br', 'tab', 'instrText', 'hyperlink', 'sdt'}
    plain = bool(rows and len(rows[0]) >= 1 and all(len(row) == len(rows[0]) for row in rows)
                 and not any('\n' in cell for row in rows for cell in row)
                 and not any(_tag(n) in complicated or n is not table and _tag(n) == 'tbl'
                             for n in table.iter()))
    return rows, plain


def _object_scopes(body, pages, first, last, clip_top):
    """Classify OOXML objects by unique paragraph anchors in the existing extract."""
    if first == 1 and last == len(pages) and clip_top is None:
        return None
    before, selected, after = set(), set(), set()
    for pg in pages:
        if not pg.get('excluded'):
            selected.update(_key(line['text']) for line in pg.get('lines', ())
                            if pg['page'] != first or clip_top is None or line['bbox'][3] > clip_top)
        retained = before if pg['page'] <= first else after
        for block in pg.get('retained', ()):
            value = block['text']
            retained.add(_key(value))
            retained.update(_key(line) for line in value.splitlines())
    texts = [_key(''.join(e.text or '' for e in node.iter() if _tag(e) == 't'))
             if _tag(node) == 'p' else '' for node in body]
    counts = Counter(texts)
    anchors = [i for i, t in enumerate(texts) if len(t) >= 4 and counts[t] == 1]
    retained_text = before | after
    inside = [i for i in anchors if texts[i] in selected and texts[i] not in retained_text]
    start = 0 if first == 1 and clip_top is None else min(inside, default=len(body))
    end = len(body)-1 if last == len(pages) else max(inside, default=-1)
    front = max((i for i in anchors if i < start and texts[i] in before and texts[i] not in selected), default=-1)
    back = min((i for i in anchors if i > end and texts[i] in after and texts[i] not in selected), default=len(body))
    scopes = {}
    for i, node in enumerate(body):
        scope = 'outside' if i <= front or i >= back else 'body' if start <= i <= end else 'unknown'
        for obj in node.iter():
            if _tag(obj) in {'tbl', 'drawing', 'pict', 'object'}:
                scopes[obj] = scope
    return scopes


def _page_words(page, clip):
    words = [w for w in page.get_text('words', clip=clip) if _key(w[4])]
    starts, pieces, offset = [], [], 0
    for word in words:
        starts.append(offset)
        text = _key(word[4])
        pieces.append(text)
        offset += len(text)
    starts.append(offset)
    return ''.join(pieces), starts, words


def _table_location(needle, layouts):
    """Require a unique sequence of complete words and no unrelated text inside its box."""
    if not needle:
        return None
    hits = []
    for page, (text, starts, words) in layouts.items():
        pos = text.find(needle)
        while pos >= 0:
            end = pos + len(needle)
            i, j = bisect_left(starts, pos), bisect_left(starts, end)
            if starts[i] == pos and starts[j] == end:
                box = pymupdf.Rect(words[i][:4])
                for word in words[i + 1:j]:
                    box |= pymupdf.Rect(word[:4])
                clean = not any(box.contains(pymupdf.Point((w[0]+w[2])/2, (w[1]+w[3])/2))
                                for k, w in enumerate(words) if not i <= k < j)
                hits.append((page, box, clean))
                if len(hits) > 1:
                    return None
            pos = text.find(needle, pos + 1)
    return hits[0] if hits else None


def _check_tables(tables, pdf, regions, exclusions, clips, issues, note):
    if not tables:
        return
    layouts = {n: _page_words(pdf[n-1], clip) for n, clip in clips.items()}
    for i, table in tables:
        rows, simple = _table_data(table)
        needle = _key(''.join(v for row in rows for v in row))
        label = f'Word 原生表 {i}（{len(rows)} 行，首行：{" | ".join(rows[0])[:90] if rows else ""}）'
        hit = _table_location(needle, layouts)
        if hit is None:
            note(table, label + '：无法在正文渲染中唯一定位，请核对跨页行列和空单元格。')
            continue
        n, box, clean = hit
        if simple and any(b['type'] == 'table' and b['rows'] == rows
                          and any(s['page'] == n and pymupdf.Rect(s['bbox']).intersects(box)
                                  for s in b['source']) for b in regions[n]):
            # The PDF table detector may bound the grid by baselines rather
            # than glyph extents. The entire unique grid already matches.
            continue
        overlaps = [b for b in regions[n] if b['type'] == 'table' and
                    any((pymupdf.Rect(s['bbox']) & box).get_area() >= .90 * box.get_area()
                        for s in b['source'] if s['page'] == n)]
        if len(overlaps) == 1 and _key(''.join(v or '' for row in overlaps[0]['rows'] for v in row)) == needle:
            if not simple or overlaps[0]['rows'] == rows:
                continue
            # Renderers may collapse an empty column. Use the native Word grid.
            overlaps[0].update(rows=rows, markdown=_md_table(rows), text='\n'.join(' | '.join(r) for r in rows))
            for field in ('cells', 'html'):
                overlaps[0].pop(field, None)
            continue
        if simple and clean and not any(pymupdf.Rect(b).intersects(box) for b in exclusions[n]):
            source = [{'page': n, 'bbox': list(box)}]
            regions[n].append(dict(type='table', rows=rows, markdown=_md_table(rows),
                                   text='\n'.join(' | '.join(r) for r in rows),
                                   word_table_index=i, page_start=n, page_end=n, source=source))
            exclusions[n].append(list(box))
        else:
            issues.append(dict(page=n, bbox=list(box), kind='word_table',
                               detail=label + '：对照原 Word 核对排版、嵌套内容与合并关系。'))


def _drawing_signature(node, parent=''):
    """Compare source appearance, including group overlays. Page placement is tracked per copy."""
    tag = _tag(node)
    attributes = dict(node.attrib)
    value = node.text or ''
    if tag in {'docPr', 'cNvPr'}:
        attributes.pop('id', None)
        if re.fullmatch(r'(?:Group|Graphic|Image|Textbox|Picture|Shape) \d+', attributes.get('name', '')):
            attributes.pop('name')
    if tag == 'anchor':
        attributes.pop('relativeHeight', None)
    if tag == 'simplePos' and parent == 'anchor':
        attributes.pop('x', None)
        attributes.pop('y', None)
    if tag == 'posOffset' and parent in {'positionH', 'positionV'}:
        value = ''
    return (node.tag, tuple(sorted(attributes.items())), value if value.strip() or tag == 't' else '',
            tuple(_drawing_signature(child, tag) for child in node))


def _outside_drawing_text(node):
    if _tag(node) in {'drawing', 'pict', 'object'}:
        return ''
    if _tag(node) == 't':
        return node.text or ''
    return ''.join(_outside_drawing_text(child) for child in node)


def _masked_image_digests(page, dimensions, xrefs):
    """Image-info hashes exclude soft masks. Verify the actual RGBA against the Word PNG."""
    verified = {}
    for xref, mask, width, height, *_ in page.get_images():
        if (width, height) != dimensions or not xref:
            continue
        key = (xref, mask)
        if key not in xrefs:
            try:
                base = pymupdf.Pixmap(page.parent, xref)
                merged = pymupdf.Pixmap(base, pymupdf.Pixmap(page.parent, mask)) if mask else base
                xrefs[key] = (base.digest, merged.digest)
            except (ValueError, RuntimeError):
                xrefs[key] = None
        if xrefs[key]:
            base_digest, final_digest = xrefs[key]
            verified.setdefault(base_digest, set()).add(final_digest)
    return verified


def _drawing_box(obj, text, source_image, pdf_page, placements, anchor_box, xrefs):
    """Locate a single framed bitmap, including any coextensive text overlay."""
    ext = next((n for n in obj.iter() if _tag(n) == 'extent'), None)
    if (ext is None or sum(_tag(n) == 'blip' for n in obj.iter()) != 1
            or any(_tag(n) in {'srcRect', 'custGeom', 'effectDag', 'pict', 'object'} for n in obj.iter())
            or any(_tag(n) == 'effectLst' and len(n) for n in obj.iter())):
        return None
    try:
        if any(any(int(v) for v in n.attrib.values()) for n in obj.iter() if _tag(n) == 'effectExtent'):
            return None
        width, height = (int(ext.get(k)) / 12700 for k in ('cx', 'cy'))
        for xf in (n for n in obj.iter() if _tag(n) == 'xfrm'):
            if any(xf.get(k) for k in ('rot', 'flipH', 'flipV')):
                return None
            for child in xf:
                if _tag(child) in {'off', 'chOff'} and any(int(child.get(k)) for k in ('x', 'y')):
                    return None
                if _tag(child) in {'ext', 'chExt'} and any(abs(int(child.get(k))/12700 - value) > .02
                        for k, value in (('cx', width), ('cy', height))):
                    return None
    except (TypeError, ValueError):
        return None
    dimensions, digest = source_image
    digests = _masked_image_digests(pdf_page, dimensions, xrefs)
    hits = []
    for im in placements:
        if (im['width'], im['height']) != dimensions or digests.get(im['digest']) != {digest}:
            continue
        box = pymupdf.Rect(im['bbox'])
        if abs(box.width - width) > .3 or abs(box.height - height) > .3:
            continue
        # The drawing must touch the anchored text line or its immediate inline margin.
        if not (box + (-36, -3, 36, 3)).intersects(anchor_box):
            continue
        crop = (box + (-2, -3, 2, 3)) & (pdf_page.rect * pdf_page.derotation_matrix)
        raw = pdf_page.get_text('rawdict', clip=crop, flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
        chars = [c['c'] for b in raw['blocks'] if b['type'] == 0 for line in b['lines']
                 for span in line['spans'] for c in span['chars'] if box.contains(
                     pymupdf.Point((c['bbox'][0]+c['bbox'][2])/2, (c['bbox'][1]+c['bbox'][3])/2))]
        if _key(''.join(chars)) == _key(text):
            hits.append(box)
    return list(hits[0]) if len(hits) == 1 else None


def _anchor_evidence(body_text, source_index, page_text, page_lines):
    candidates = ((source_index, 'same'), (source_index + 1, 'next'), (source_index - 1, 'previous'))
    for i, relation in candidates:
        if body_text.get(i):
            break
    else:
        return {}, None
    excerpt = body_text[i]
    evidence = {'anchor_text': excerpt[:72], 'anchor_relation': relation}
    needle = _key(excerpt)[:32]
    if len(needle) < 2:
        return evidence, None
    hits = [n for n, text in page_text.items() if needle in text]
    if len(hits) != 1 or len(needle) < 6:
        if relation != 'same' or not hits:
            return evidence, None
        for j in (i+1, i-1):
            clue = _key(body_text.get(j, ''))[:24]
            if len(clue) >= 6:
                matched = [n for n in hits if clue in page_text[n]]
                if len(matched) == 1:
                    hits = matched
                    break
        else:
            return evidence, None
    page = hits[0]
    evidence['anchor_page'] = page
    if relation == 'same' and page_text[page].count(needle) == 1:
        offset = page_text[page].index(needle)
        for line in page_lines[page]:
            length = len(_key(line['text']))
            if length > offset:
                return evidence, pymupdf.Rect(line['bbox'])
            offset -= length
    return evidence, None


def _review_media(rid, rel, folder, archive, bundle):
    info = {'relationship_id': rid}
    if rel is None:
        return {**info, 'status': 'missing_relationship'}, None
    if rel.get('TargetMode') == 'External':
        return {**info, 'status': 'external'}, None
    if not rel.get('Type', '').endswith('/image'):
        return {**info, 'status': 'non_image'}, None
    part = posixpath.normpath(posixpath.join(folder, unquote(rel.get('Target', '')))).lstrip('/')
    if part not in archive.NameToInfo:
        return {**info, 'status': 'missing_part'}, None
    info['source_part'] = part
    if archive.getinfo(part).file_size > 32 * 1024 * 1024:
        return info, None
    data = archive.read(part)
    source_image = None
    if data.startswith(bytes.fromhex('89504e470d0a1a0a')):
        ext = 'png'
        width, height = (int.from_bytes(data[i:i+4], 'big') for i in (16, 20))
        if 0 < width * height <= 2_000_000:
            try:
                source_image = ((width, height), pymupdf.Pixmap(data).digest)
            except (ValueError, RuntimeError):
                return {**info, 'status': 'unreadable_image'}, None
    elif data.startswith(bytes.fromhex('ffd8ff')):
        ext = 'jpg'
    else:
        return info, None
    name = hashlib.sha256(data).hexdigest()[:24] + '.' + ext
    dest = 'review/word-media/' + name
    path = bundle.parent / dest
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(data)
    return {**info, 'preview': dest}, source_image


def _drawing_notes(pending, body, pages, archive, folder, rels, bundle, pdf, placements):
    if not pending:
        return []
    positions = {obj: i for i, child in enumerate(body) for obj in child.iter()
                 if _tag(obj) in {'drawing', 'pict', 'object'}}
    page_text, page_lines, by_page = {}, {}, {}
    for pg in pages:
        if not pg.get('excluded'):
            number = pg['page']
            lines = pg.get('lines', ())
            page_lines[number] = lines
            page_text[number] = _key(''.join(line['text'] for line in lines))
    body_text = {i: _outside_drawing_text(body[i]).strip() for _, obj, _ in pending
                 for i in range(max(0, positions[obj]-1), min(len(body), positions[obj]+2))}
    for number, im in placements:
        by_page.setdefault(number, []).append(im)
    media_cache, xrefs, groups = {}, {}, {}
    for index, obj, reason in pending:
        source_index = positions[obj]
        occurrence = {'drawing_index': index, 'body_index': source_index + 1, 'tag': _tag(obj)}
        anchor, anchor_box = _anchor_evidence(body_text, source_index, page_text, page_lines)
        occurrence.update(anchor)
        for axis in ('positionH', 'positionV'):
            pos = next((n for n in obj.iter() if _tag(n) == axis), None)
            if pos is not None:
                occurrence[axis] = {**pos.attrib, **{_tag(n): n.text for n in pos}}
        anchor = next((n for n in obj if _tag(n) == 'anchor'), None)
        if anchor is not None:
            occurrence['relative_height'] = anchor.get('relativeHeight')
            simple = next((n for n in anchor if _tag(n) == 'simplePos'), None)
            if simple is not None:
                occurrence['simple_position'] = dict(simple.attrib)
        media, safe = [], not any(_tag(n) in {'object', 'OLEObject', 'fldChar', 'fldSimple', 'stCxn', 'endCxn'}
                                    for n in obj.iter())
        source_image = None
        for rid in dict.fromkeys(v for n in obj.iter() for k, v in n.attrib.items()
                                 if '/relationships}' in k):
            if rid not in media_cache:
                media_cache[rid] = _review_media(rid, rels.get(rid), folder, archive, bundle)
            info, source_image = media_cache[rid]
            media.append(info)
            safe = safe and 'source_part' in info and 'status' not in info
        signature = _drawing_signature(obj) if safe else (_tag(obj), index)
        key = (reason, signature)
        if key not in groups:
            texts = [''.join(t.text or '' for t in p.iter() if _tag(t) == 't') for p in obj.iter() if _tag(p) == 'p']
            alt = list(dict.fromkeys(v for n in obj.iter() if _tag(n) in {'docPr', 'cNvPr'}
                                     for k in ('title', 'descr') if (v := n.get(k))))
            groups[key] = {'reason': reason, 'occurrences': [], 'media': media, 'drawing_text': '\n'.join(texts), 'alt_text': alt}
        if anchor_box and len(media) == 1 and source_image:
            number = occurrence['anchor_page']
            box = _drawing_box(obj, groups[key]['drawing_text'], source_image,
                               pdf[number-1], by_page.get(number, ()), anchor_box, xrefs)
            if box:
                occurrence.update(page=number, bbox=box)
        groups[key]['occurrences'].append(occurrence)
    boxes = Counter((o['page'], tuple(o['bbox'])) for group in groups.values()
                    for o in group['occurrences'] if 'bbox' in o)
    for group in groups.values():
        for occurrence in group['occurrences']:
            if 'bbox' in occurrence and boxes[(occurrence['page'], tuple(occurrence['bbox']))] > 1:
                del occurrence['page'], occurrence['bbox']
        reason = group.pop('reason')
        count = len(group['occurrences'])
        first = group['occurrences'][0]['drawing_index']
        label = {'pict': '旧式绘图', 'object': '嵌入对象'}.get(group['occurrences'][0]['tag'], '绘图')
        group['detail'] = f'Word {label} {first}' + (f'（同样内容共 {count} 处）' if count > 1 else '') + '：' + reason
        if count > 1:
            group['detail'] += ' 共用素材核对一次，逐处确认放置及正文顺序。'
    return list(groups.values())


def _check_images(drawings, legacy, archive, part, pdf, regions, assets, bundle, clips, issues, confirmed,
                  body, pages):
    if not drawings and not legacy:
        return []
    folder, filename = posixpath.split(part)
    relpath = posixpath.join(folder, '_rels', filename + '.rels')
    rels = {r.get('Id'): r for r in ET.fromstring(archive.read(relpath))} if relpath in archive.NameToInfo else {}
    placements = []
    for n, clip in clips.items():
        page = pdf[n-1]
        if clip is None:
            pictures = page.get_image_info(hashes=True)
        else:
            textpage = page.get_textpage(clip=clip, flags=pymupdf.TEXT_PRESERVE_IMAGES)
            pictures = textpage.extractIMGINFO(hashes=True)
        placements.extend((n, im) for im in pictures if clip is None or clip.contains(pymupdf.Rect(im['bbox'])))
    used, digests = set(), {}
    pending = [(i, obj, '核对正文中的旧式绘图或嵌入对象。') for i, obj in legacy if confirmed(obj)]
    # A media file can also appear in the cover. Attribute the known body
    # occurrence first, keeping Word's original index in labels and asset IDs.
    for i, drawing in sorted(drawings, key=lambda item: not confirmed(item[1])):
        blips = [e for e in drawing.iter() if _tag(e) == 'blip']
        composite = any(_tag(n) in {'wgp', 'grpSp', 'txbx', 'txBody', 'txbxContent'} for n in drawing.iter())
        if len(blips) != 1 or not _attr(blips[0], 'embed') or composite:
            if confirmed(drawing):
                pending.append((i, drawing, '核对正文图表、组合对象或外部链接图像。'))
            continue
        rid = _attr(blips[0], 'embed')
        if rid not in digests:
            rel = rels.get(rid)
            digest = None
            if rel is not None and rel.get('TargetMode') != 'External' and rel.get('Type', '').endswith('/image'):
                relative = unquote(rel.get('Target', ''))
                media = posixpath.normpath(posixpath.join(folder, relative)).lstrip('/')
                if media in archive.NameToInfo and archive.getinfo(media).file_size <= 32*1024*1024:
                    try:
                        digest = pymupdf.Pixmap(archive.read(media)).digest
                    except (ValueError, RuntimeError):
                        pass
            digests[rid] = digest
        if digests[rid] is None:
            if confirmed(drawing):
                pending.append((i, drawing, '未取得可核对的原 Word 图像像素，请对照该处的渲染。'))
            continue
        matches = [k for k, (_, im) in enumerate(placements) if k not in used and im['digest'] == digests[rid]]
        if len(matches) != 1 and confirmed(drawing):
            # Writer can resample an image. Use its displayed size only when this
            # identifies a single rendered object; the crop goes to visual review.
            extent = next((e for e in drawing.iter() if _tag(e) == 'extent'), None)
            if extent is not None:
                try:
                    w, h = (int(extent.get(dim)) / 12700 for dim in ('cx', 'cy'))
                except (ValueError, TypeError):
                    w = h = 0
                pool = matches or [k for k in range(len(placements)) if k not in used]
                matches = [k for k in pool if abs(pymupdf.Rect(placements[k][1]['bbox']).width - w) < .3
                           and abs(pymupdf.Rect(placements[k][1]['bbox']).height - h) < .3]
        if len(matches) != 1:
            if confirmed(drawing):
                pending.append((i, drawing, '未能与正文渲染图像唯一对应，请核对该绘图。'))
            continue
        k = matches[0]
        used.add(k)
        n, im = placements[k]
        page = pdf[n-1]
        box = pymupdf.Rect(im['bbox']) & (page.rect * page.derotation_matrix)
        if box.is_empty:
            continue
        if any(b['type'] == 'image' and any((pymupdf.Rect(s['bbox']) & box).get_area() >= .97 * box.get_area()
               for s in b['source'] if s['page'] == n) for b in regions[n]):
            continue
        if any(box.intersects(pymupdf.Rect(w[:4])) for w in page.get_text('words', clip=clips[n])):
            issues.append(dict(page=n, bbox=list(box), kind='word_image',
                               detail=f'Word 绘图 {i} 与文字重叠，对照原 Word 确认图像和阅读顺序。'))
            continue
        aid = f'word_image_{i:04d}'
        pix, ext = render_figure(page, box, images=[im])
        path = f'images/{aid}.{ext}'
        (bundle/'images').mkdir(exist_ok=True)
        save_figure(pix, bundle/path)
        assets.append(dict(asset_id=aid, path=path, kind='figure', page=n, bbox=list(box),
                           width_px=pix.width, height_px=pix.height))
        alt = next((e.get('descr') for e in drawing.iter() if _tag(e) == 'docPr' and e.get('descr')), '')
        label = ' '.join(alt.splitlines()).replace('\\', '\\\\').replace('[', '\\[').replace(']', '\\]')
        regions[n].append(dict(type='image', asset_id=aid, path=path, text=alt, markdown=f'![{label}]({path})',
                               page_start=n, page_end=n, source=[{'page': n, 'bbox': list(box)}]))
    return _drawing_notes(pending, body, pages, archive, folder, rels, bundle, pdf, placements)


def crosscheck_docx(source, pdf, pages, regions, exclusions, assets, bundle, clip_top=None):
    """Return (located review items, unlocated review notes); enrich trusted regions in place."""
    issues, notes = [], []
    clips = {p['page']: None for p in pages if not p.get('excluded')}
    if not clips:
        return issues, notes
    first, last = min(clips), max(clips)
    if clip_top is not None:
        page = pdf[first-1]
        clip = page.rect * page.derotation_matrix
        clip.y0 = clip_top
        clips[first] = clip

    try:
        with zipfile.ZipFile(source) as archive:
            main = next((r for r in ET.fromstring(archive.read('_rels/.rels'))
                         if r.get('Type', '').endswith('/officeDocument') and r.get('TargetMode') != 'External'), None)
            if main is None:
                raise ValueError('未找到正文部件')
            part = posixpath.normpath(unquote(main.get('Target', ''))).lstrip('/')
            root = ET.fromstring(archive.read(part))
            body = next((e for e in root if _tag(e) == 'body'), None)
            if body is None:
                raise ValueError('正文部件缺少 body')
            for choice in (e for e in body.iter() if _tag(e) == 'AlternateContent'):
                fallback = next((e for e in choice if _tag(e) == 'Fallback'), None)
                if fallback is not None and any(_tag(e) == 'Choice' for e in choice):
                    choice.remove(fallback)
            all_objects = [e for e in body.iter() if _tag(e) in {'tbl', 'drawing', 'pict', 'object'}]
            if not all_objects:
                return issues, notes
            scopes = _object_scopes(body, pages, first, last, clip_top)

            def candidates(tag):
                objects = (e for e in all_objects if _tag(e) == tag)
                return [(i, obj) for i, obj in enumerate(objects, 1)
                        if scopes is None or scopes[obj] != 'outside']

            def confirmed(obj):
                return scopes is None or scopes[obj] == 'body'

            def note(obj, message):
                if confirmed(obj):
                    notes.append(message)

            legacy = candidates('pict') + candidates('object')
            _check_tables(candidates('tbl'), pdf, regions, exclusions, clips, issues, note)
            notes.extend(_check_images(candidates('drawing'), legacy, archive, part, pdf, regions, assets,
                                       bundle, clips, issues, confirmed, body, pages))
    except (zipfile.BadZipFile, KeyError, ValueError, ET.ParseError, RuntimeError, NotImplementedError) as error:
        notes.append(f'原生 Word 结构未能完整核对（{error}），请对照原文核实渲染结果中的表格与绘图。')
    return issues, notes
