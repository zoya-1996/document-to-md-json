"""Locate mathematical typesetting and render batched, numbered source crops."""
from pathlib import Path
import re
import statistics

try:
    import pymupdf as fitz
except ImportError:
    import fitz

from native_math import CJK as CJK_CHAR, MATH_FONT, has_variable, run_latex

RELATION = re.compile(r'[=＝≈≠≤≥≡∝]')
SPECIAL_MATH = re.compile(r'[∑∏√∫∞∈∉⊂⊆∂∇]')
GLYPH_ERROR = re.compile(r'[\uFFFD\u0000-\u0008\uE000-\uF8FF]|\(cid:\d+\)')
CJK = re.compile(r'[\u3400-\u9fff]+')
FORMULA_CUE = re.compile(r'(?:公式|表达式|计算式|方程)(?:如下|为|是|为如下)?\s*[：:]\s*$|(?:formula|equation)\s*:\s*$', re.I)
TEX_MATH = re.compile(r'\$[^$\n]{1,180}\$|\\(?:frac|sqrt|sum|begin|alpha|beta|gamma)\b')
TEX_SYMBOLS = {
    'α':'alpha', 'β':'beta', 'γ':'gamma', 'δ':'delta', 'ε':'epsilon',
    'ζ':'zeta', 'η':'eta', 'θ':'theta', 'ι':'iota', 'κ':'kappa',
    'λ':'lambda', 'μ':'mu', 'ν':'nu', 'ξ':'xi', 'π':'pi', 'ρ':'rho',
    'σ':'sigma', 'τ':'tau', 'υ':'upsilon', 'φ':'phi', 'χ':'chi',
    'ψ':'psi', 'ω':'omega', 'Γ':'Gamma', 'Δ':'Delta', 'Θ':'Theta',
    'Λ':'Lambda', 'Ξ':'Xi', 'Π':'Pi', 'Σ':'Sigma', 'Φ':'Phi', 'Ψ':'Psi',
    'Ω':'Omega', '×':'times', '÷':'div', '·':'cdot', '⋅':'cdot',
    '≈':'approx', '≠':'ne', '≤':'le', '≥':'ge', '→':'to', '∝':'propto'
}


def _rect(value):
    return [round(float(v), 2) for v in value]


def _issue(page, box, detail, **fields):
    return dict(page=page.number + 1, kind='formula', bbox=_rect(box), detail=detail, **fields)


def _safe_tex(value):
    """Small whitelist; suggest only a faithful linear equation or its simple scripts."""
    tokens = []
    for chunk in re.findall(r'[\u3400-\u9fff]+|.', value):
        if CJK.fullmatch(chunk):
            tokens.append(r'\text{' + chunk + '}')
        elif chunk.isspace():
            # A visual line may encode its gaps as nonbreaking or thin spaces.
            tokens.append(' ')
        elif chunk in TEX_SYMBOLS:
            tokens.append('\\' + TEX_SYMBOLS[chunk] + ' ')
        elif chunk == '%':
            tokens.append(r'\%')
        elif chunk == '−':
            tokens.append('-')
        elif chunk == '＝':
            tokens.append('=')
        elif re.fullmatch(r'[a-zA-Z0-9()\[\].,+\-= /]', chunk):
            tokens.append(chunk)
        else:
            return None
    return ''.join(tokens)


def _linear_equation(spans):
    # Use the baseline of operators / full-sized letters, not the raised PDF bounding boxes.
    chunks = [s for s in spans if s['text'].strip()]
    if not chunks:
        return None
    base_size = max(s['size'] for s in chunks)
    normal = [s for s in chunks if s['size'] >= .82 * base_size]
    if not normal or any(CJK.search(s['text']) for s in normal):
        return None
    baseline = statistics.median(s['origin'][1] for s in normal)
    segments = []
    for span in chunks:
        text = span['text'].strip()
        small = span['size'] < .82 * base_size
        dy = span['origin'][1] - baseline
        if small and (abs(dy) < .065 * base_size or not segments):
            return None
        if not small and abs(dy) > .33 * base_size:
            return None
        role = ('sub' if dy > 0 else 'sup') if small else 'main'
        if segments and segments[-1][0] == role:
            segments[-1][1] += text
        else:
            segments.append([role, text])
    pieces = []
    for role, value in segments:
        encoded = _safe_tex(value)
        if encoded is None:
            return None
        if role == 'main':
            pieces.append(encoded)
        else:
            pieces.append(('_' if role == 'sub' else '^') + '{' + encoded.rstrip() + '}')
    return re.sub(r'\\([A-Za-z]+) (?=[^A-Za-z])', r'\\\1', ''.join(pieces)).strip()


def _is_expression(text):
    # A complete relation with a short Latin or Greek LHS. Avoid URLs and ordinary prose.
    if not RELATION.search(text) or re.search(r'https?[:/]|www\.|[?&]\s*\w+\s*=|[。；：:]', text, re.I):
        return False
    left = RELATION.split(text, maxsplit=1)[0].strip()
    return bool(left and len(left) < 60 and re.match(r'^[ (（]*[A-Za-zΑ-ω]', left)
                and not re.search(r'[\s\u4e00-\u9fff]{6,}', left))


def _visible_box(span):
    # Malformed ascenders in some embedded mathematical fonts make their reported
    # boxes cover as many as three body lines. Clip vertically around the drawn baseline.
    x0, y0, x1, y1 = span['bbox']
    size = span['size']
    y = span['origin'][1]
    return fitz.Rect(x0, max(y0, y - 1.1 * size), x1, min(y1, y + .45 * size))


def _math_line_items(page, line, word=False):
    spans = line['spans']
    text = ''.join(s['text'] for s in spans).strip()
    math_spans = [s for s in spans if MATH_FONT.search(s['font'])]
    if _is_expression(text) and line.get('dir', (1, 0))[0] > .99:
        # A false positive is harmless only if it remains a review item. A formula
        # with mis-mapped glyphs, fractions, integral bounds or vectors needs visual QA.
        box = fitz.Rect()
        for s in spans:
            box |= _visible_box(s)
        latex = None if math_spans or GLYPH_ERROR.search(text) else _linear_equation(spans)
        if latex:
            return [_issue(page, box, 'Confirm displayed equation against source.',
                           display='block', suggested_latex=latex, source_text=text)]
    if math_spans:
        drawn = ''.join(s['text'] for s in math_spans)
        if not has_variable(drawn) and not GLYPH_ERROR.search(drawn):
            # An arrow, operator or number set in a mathematical font is ordinary text.
            return []
        # Retain surrounding words for locating inline formulas; no blind text replacement.
        box = fitz.Rect()
        for s in math_spans:
            box |= _visible_box(s)
        fields = {} if GLYPH_ERROR.search(text) else {"source_text": text}
        if (word and len(spans) == 1 and text == '\uf0b7'
                and math_spans[0]['font'].split('+')[-1] in {'Symbol', 'OpenSymbol'}):
            fields['candidate'] = 'word_list_symbol'
        return [_issue(page, box, 'Check mathematical font, glyphs, operators and scripts.', **fields)]
    mathematical_text = re.sub(r'^√\s*[“「『\x22]?\s*(?=[\u3400-\u9fff]{2,})', '', text)
    # TeX source typed into the document is ordinary text and is copied as it stands.
    if SPECIAL_MATH.search(mathematical_text):
        return [_issue(page, line['bbox'], 'Inspect inline mathematical notation.', source_text=text)]
    if _is_expression(text):
        return [_issue(page, line['bbox'], 'Inspect equation and source layout.', candidate='relation', source_text=text)]
    return []


def _visual_equations(page, lines, raster, drawings):
    """Queue graphical content after an equation cue, or a narrow centered uncaptioned image."""
    bounds = page.rect * page.derotation_matrix
    cue_boxes = [fitz.Rect(line['bbox']) for line in lines if FORMULA_CUE.search(line['text'])]
    captions = [fitz.Rect(line['bbox']) for line in lines
                if re.match(r'\s*(?:图|表|Fig\.?|Figure|Table)\s*\d', line['text'], re.I)]
    result = []
    for img in raster:
        b = fitz.Rect(img['bbox']) & bounds
        near_cue = any(-2 <= b.y0 - c.y1 <= 36 for c in cue_boxes)
        centered = abs((b.x0 + b.x1 - bounds.x0 - bounds.x1) / 2) < .08 * bounds.width
        narrow = 5 <= b.height <= 55 and b.width > 28 and 2 <= b.width / b.height <= 35
        has_caption = any(-3 < c.y0 - b.y1 < 28 for c in captions)
        if narrow and not has_caption and (near_cue or centered and .12 * bounds.height < b.y0 < .87 * bounds.height):
            result.append(_issue(page, b, 'Possible image equation; identify from the crop.'))
    if cue_boxes and drawings:
        # Use just the space following the cue up to the next prose line.
        # Existing textual equations are detected separately by the font/line check.
        for c in cue_boxes:
            stop = min([line['bbox'][1] for line in lines
                        if line['bbox'][1] > c.y1 + 2 and len(line['text']) > 12]
                       + [c.y1 + 75])
            box = fitz.Rect()
            for d in drawings:
                b = fitz.Rect(d['rect'])
                if (b.y0 >= c.y1 - 1 and b.y1 < stop and b.x1 > c.x0
                        and b.width < bounds.width * .85 and b.height < 65):
                    # PDF hairlines can have zero-height rectangles.
                    box |= b + (-.5, -.5, .5, .5)
            if box.width > 14 and not box.is_empty:
                result.append(_issue(page, box, 'Possible vector equation after formula cue.'))
    # Some PDFs encode an entire expression as filled Bézier glyph outlines.
    # Collect neighboring small paths on one baseline that have no selectable text.
    contours = []
    for drawing in drawings:
        rect = fitz.Rect(drawing['rect'])
        curves = sum(segment[0] == 'c' for segment in drawing['items'])
        if ('f' in drawing['type'] and curves >= 2 and 4 <= rect.height <= 35
                and rect.width <= bounds.width * .75 and rect.width > 1
                and rect.y0 > .1 * bounds.height and rect.y1 < .93 * bounds.height):
            contours.append((rect, curves))
    bands = []
    for rect, curves in sorted(contours, key=lambda pair: pair[0].y0):
        center_y = (rect.y0 + rect.y1) / 2
        if not bands or abs(center_y - bands[-1][0]) > max(3, rect.height * .5):
            bands.append((center_y, []))
        bands[-1][1].append((rect, curves))
    for _, band in bands:
        clusters = []
        for rect, curves in sorted(band, key=lambda pair: pair[0].x0):
            if not clusters or rect.x0 - clusters[-1][0].x1 > max(8, rect.height * 1.4):
                clusters.append([fitz.Rect(rect), curves])
            else:
                clusters[-1][0] |= rect
                clusters[-1][1] += curves
        for box, curves in clusters:
            if box.width < max(30, box.height * 2.4) or curves < 14:
                continue
            if any(fitz.Rect(l['bbox']).intersects(box) for l in lines):
                continue
            if not any(fitz.Rect(item['bbox']).intersects(box) for item in result):
                result.append(_issue(page, box, 'Review outlined, non-selectable text or equation.'))
    return result


def image_body_without_text(page, lines, minimum_y=None):
    """Locate visible image content in large gaps in an otherwise usable text layer."""
    if not lines:
        return []
    bounds = page.rect * page.derotation_matrix
    top = max(bounds.y0, minimum_y or bounds.y0)
    pictures = [fitz.Rect(image['bbox']) & bounds for image in page.get_image_info()]
    if not any(box.width >= bounds.width * .65 for box in pictures):
        return []
    # A page-sized background alone says little. Inspect only large vertical
    # gaps between extracted lines; page headers and footers can remain selectable.
    intervals = sorted((line['bbox'][1], line['bbox'][3]) for line in lines)
    cursor = top
    candidates = []
    for y0, y1 in [*intervals, (bounds.y1, bounds.y1)]:
        if y0 - cursor >= (bounds.y1 - top) * .40:
            gap = fitz.Rect(bounds.x0, cursor, bounds.x1, y0)
            for picture in pictures:
                overlap = gap & picture
                if overlap.get_area() < .55 * gap.get_area():
                    continue
                # Trim the boundary so touching glyphs or a rule from the text
                # layer do not look like a separate piece of printed content.
                inset = min(6, overlap.height / 10, overlap.width / 10)
                clip = overlap + (inset, inset, -inset, -inset)
                pix = page.get_pixmap(matrix=fitz.Matrix(.7, .7), clip=clip * page.rotation_matrix,
                                      colorspace=fitz.csGRAY, alpha=False)
                pixels = pix.samples
                if pixels and max(pixels) - min(pixels) >= 24:
                    candidates.append(dict(page=page.number + 1, bbox=_rect(clip),
                                           kind='raster_body', detail='此区域有可见图像而无对应文字层。核对正文、表单字段或配图，需要时局部 OCR。'))
                    break
        cursor = max(cursor, y1)
    return candidates


def _source_lines(page, clip, fixes):
    """Span text as extracted, with characters recovered from the embedded font."""
    if not fixes:
        flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
        for block in page.get_text('dict', flags=flags, clip=clip)['blocks']:
            yield from block.get('lines', [])
        return
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
    for block in page.get_text('rawdict', flags=flags, clip=clip)['blocks']:
        for line in block.get('lines', []):
            for span in line['spans']:
                span['text'] = ''.join(
                    fixes.get((round(c['origin'][0], 2), round(c['origin'][1], 2)), c['c'])
                    for c in span.pop('chars'))
            yield line


def _glyph_items(spans):
    return [(char, s['size'], s['origin'][1]) for s in sorted(spans, key=lambda s: s['bbox'][0])
            for char in s['text']]


def _fractions(page, source_lines, drawings):
    """Build a displayed equation around a fraction bar with one line above and one below.

    Returns (issues, ids of the spans used). Anything not provably of that shape is
    left to the ordinary line checks.
    """
    spans = [s for line in source_lines if line.get('dir', (1, 0))[0] > .99
             for s in line['spans'] if s['text'].strip()]
    if not any(MATH_FONT.search(s['font']) for s in spans):
        return [], set()
    found, used = [], set()
    for drawing in drawings:
        bar = fitz.Rect(drawing['rect'])
        if bar.height > 1.6 or bar.width < 12:
            continue
        y = (bar.y0 + bar.y1) / 2
        over = [s for s in spans if bar.x0 - 3 <= s['bbox'][0] and s['bbox'][2] <= bar.x1 + 3
                and abs(s['origin'][1] - y) < 26 and id(s) not in used]
        if not over:
            continue
        size = max(s['size'] for s in over)
        top = [s for s in over if .15 * size < y - s['origin'][1] <= 1.3 * size]
        bottom = [s for s in over if .6 * size < s['origin'][1] - y <= 1.9 * size]
        if not top or not bottom or not any(MATH_FONT.search(s['font']) for s in top + bottom):
            continue
        # The host line passes through the bar; follow it outwards while spans stay adjacent.
        row = [s for s in spans if -.3 * size <= s['origin'][1] - y <= .9 * size
               and s not in top and s not in bottom]
        left, edge = [], bar.x0
        for s in sorted((s for s in row if s['bbox'][2] <= bar.x0 + 1), key=lambda s: -s['bbox'][2]):
            if edge - s['bbox'][2] > 1.5 * size:
                break
            left.append(s)
            edge = s['bbox'][0]
        right, edge = [], bar.x1
        for s in sorted((s for s in row if s['bbox'][0] >= bar.x1 - 1), key=lambda s: s['bbox'][0]):
            if s['bbox'][0] - edge > 1.5 * size:
                break
            right.append(s)
            edge = s['bbox'][2]
        members = top + bottom + left + right
        if any(CJK_CHAR.search(s['text']) for s in members):
            continue  # a fraction inside a sentence stays with its paragraph
        parts = [run_latex(_glyph_items(group)) if group else '' for group in (left, top, bottom, right)]
        if None in parts or not parts[1] or not parts[2]:
            continue
        latex = ' '.join(piece for piece in (parts[0], r'\frac{' + parts[1] + '}{' + parts[2] + '}', parts[3]) if piece)
        box = fitz.Rect(bar)
        for s in members:
            box |= _visible_box(s)
        used.update(id(s) for s in members)
        found.append(_issue(page, box, 'Confirm displayed equation against source.', display='block',
                            suggested_latex=latex, source_text=' '.join(s['text'] for s in members)))
    return found, used


def detect_review(page, lines, clip=None, word=False, fixes=None):
    """Return candidate regions; a suggestion requires checking the source crop."""
    # Identify pages before fetching original span geometry; the common prose path
    # needs neither a second text extraction nor rendering.
    candidate_page = any(
        RELATION.search(l['text']) or SPECIAL_MATH.search(l['text']) or TEX_MATH.search(l['text'])
        or MATH_FONT.search(str(l.get('fonts', '')) + ' ' + str(l.get('font', '')))
        or GLYPH_ERROR.search(l['text'])
        for l in lines
    )
    issues = []
    drawings = page.get_cdrawings() if hasattr(page, 'get_cdrawings') else page.get_drawings()
    if candidate_page:
        source_lines = list(_source_lines(page, clip, fixes))
        issues, used = _fractions(page, source_lines, drawings)
        for line in source_lines:
            if used:
                line['spans'] = [s for s in line['spans'] if id(s) not in used]
                if not any(s['text'].strip() for s in line['spans']):
                    continue
            issues.extend(_math_line_items(page, line, word=word))
    # Descriptive, line-wrapped formulas may have a Chinese LHS and ordinary body
    # fonts. Keep them inline and pass their original sentence to the reviewer.
    for i, line in enumerate(lines):
        if re.search(r'(?:公式|方程|表达式)\s*(?:为|是)\s*[：:]', line['text']):
            pair = lines[i:i + 2]
            if any(RELATION.search(l['text']) for l in pair) and not any(
                    fitz.Rect(issue['bbox']).intersects(fitz.Rect(l['bbox']))
                    for l in pair for issue in issues):
                box = fitz.Rect(line['bbox'])
                if not RELATION.search(line['text']) and len(pair) > 1:
                    box |= fitz.Rect(pair[1]['bbox'])
                issues.append(_issue(page, box, 'Inspect inline equation embedded in prose.'))
    images = page.get_image_info()
    if clip is not None:
        drawings = [d for d in drawings if fitz.Rect(d['rect']).y1 > clip.y0]
        images = [{**im, 'bbox': fitz.Rect(im['bbox']) & clip} for im in images
                  if fitz.Rect(im['bbox']).intersects(clip)]
    issues.extend(_visual_equations(page, lines, images, drawings))
    return issues


def _crop(page, item):
    bounds = page.rect * page.derotation_matrix
    rect = fitz.Rect(item.get('bbox') or bounds)
    if item.get('body_top_pt') is not None:
        bounds.y0 = item['body_top_pt']
    if item.get('kind') == 'word_drawing' and rect.width < 65 and rect.height < 65:
        # Include nearby text so the reviewer can check each inline symbol in context.
        rect = rect + (-70, -5, 140, 5)
    # OCR figure coordinates refer to the exact visible review region.
    if item.get('kind') not in {'ocr', 'raster_body'}:
        rect += (-5, -4, 5, 4)
    rect = rect & bounds
    if rect.is_empty or rect.is_infinite:
        rect = bounds
    return rect * page.rotation_matrix


def format_prose_equation(block):
    """Use the explicit sentence cue only for simple, unambiguous inline equations."""
    match = re.search(r'(?:公式|方程|表达式)\s*(?:为|是)\s*[：:]\s*'
                      r'([^。；;！？!?\n$]{3,180})(?=[。；;！？!?]|$)', block['markdown'])
    if not match:
        return
    expression = match[1].strip()
    if len(re.findall(r'[=＝]', expression)) != 1 or not re.search(r'[×÷+−-]', expression):
        return
    tokens = [token.strip() for token in re.split(r'([×÷+−=＝-])', expression)]
    if not all(re.fullmatch(r'[\u3400-\u9fffA-Za-z0-9 ()（）]+', t) for t in tokens[::2]):
        return
    if not all(re.search(r'[\u3400-\u9fff]', t) for t in tokens[::2]):
        return
    operators = {'×': r'\times', '÷': r'\div', '−': '-', '＝': '='}
    latex = ' '.join(r'\text{' + t + '}' if i % 2 == 0 else operators.get(t, t)
                     for i, t in enumerate(tokens))
    pos = block['markdown'].index(expression, match.start(1))
    block['markdown'] = block['markdown'][:pos] + '$' + latex + '$' + block['markdown'][pos+len(expression):]


def zoom_items(pdf_path, run, items):
    """Render only selected unresolved crops together at source-reading resolution."""
    folder = run / 'review'
    files = []
    with fitz.open(pdf_path) as pdf:
        for item in items:
            page = pdf[item['page'] - 1]
            clip = _crop(page, item)
            scale = min(8, 2200 / max(clip.width, clip.height))
            path = folder / (item['id'] + '.png')
            page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip, alpha=False).save(path)
            files.append(str(path))
    return files


def make_sheets(pdf, items, work_dir):
    """Write readable, numbered source crops. Return paths relative to work_dir."""
    work_dir = Path(work_dir)
    folder = work_dir / 'review'
    folder.mkdir(parents=True, exist_ok=True)
    ordered = sorted(enumerate(items, 1), key=lambda entry: (
        0 if entry[1].get('suggested_latex') else 1 if entry[1]['kind'] == 'formula' else 2,
        entry[1]['page'], entry[0]))
    paths = []
    width, margin, gutter, label_h = 592, 10, 12, 23
    panels = {}
    for index, item in ordered:
        key = (item['page'], tuple(item.get('bbox') or ()))
        panels.setdefault(key, []).append((index, item))
    unique = list(panels.values())
    # Use the height of the source crops to fit more short equations on one
    # sheet. Plan with rectangles so pixel buffers are allocated one at a time.
    rows = []
    height = gutter
    sheets = []
    for start in range(0, len(unique), 2):
        row = []
        row_height = 0
        for group in unique[start:start + 2]:
            _, item = group[0]
            page = pdf[item['page'] - 1]
            clip = _crop(page, item)
            scale = min(8, (width - 2 * margin) / clip.width, 430 / clip.height)
            crop_height = (clip * fitz.Matrix(scale, scale)).irect.height
            row_height = max(row_height, crop_height + label_h + 2 * margin)
            row.append((group, clip, scale))
        if rows and height + row_height + gutter > 1500:
            sheets.append((height, rows))
            rows = []
            height = gutter
        rows.append((height, row_height, row))
        height += row_height + gutter
    if rows:
        sheets.append((height, rows))

    for sheet_number, (height, rows) in enumerate(sheets, 1):
        with fitz.open() as sheet:
            page = sheet.new_page(width=2 * width + 3 * gutter, height=height)
            for y, row_height, row in rows:
                for col, (group, clip, scale) in enumerate(row):
                    _, item = group[0]
                    for _, member in group:
                        member['sheet'] = sheet_number
                    source = pdf[item['page'] - 1]
                    matrix = fitz.Matrix(scale, scale)
                    pix = source.get_pixmap(matrix=matrix, clip=clip, alpha=False)
                    ids = ', '.join(member.get('id', str(idx)) for idx, member in group)
                    x = gutter + col * (width + gutter)
                    title = f"{ids}   |   PDF p.{item['page']}   |   {item['kind']}"
                    page.draw_rect((x, y, x + width, y + row_height), color=(.75, .75, .75), width=.7)
                    page.insert_text((x + margin, y + 17), title, fontname='helv', fontsize=13)
                    left = x + (width - pix.width) / 2
                    top = y + label_h + margin
                    page.insert_image((left, top, left + pix.width, top + pix.height), pixmap=pix)
                    if item['kind'] == 'image':
                        frame = fitz.Rect(item['bbox']) * source.rotation_matrix
                        frame = (frame - (clip.x0, clip.y0, clip.x0, clip.y0)) * matrix
                        page.draw_rect(frame + (left, top, left, top), color=(.1, .45, .75), width=.65)
            destination = folder / f'sheet-{sheet_number:03d}.png'
            page.get_pixmap().save(destination)
            paths.append(destination.relative_to(work_dir).as_posix())
    return paths
