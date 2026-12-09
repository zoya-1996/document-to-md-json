"""Locate captioned illustrations, standalone rasters and ruled tables using PDF objects."""
from collections import Counter
from html import escape
import inspect
from pathlib import Path
import re

from native_images import render_figure, save_figure

try:
    import pymupdf as fitz
except ImportError:
    import fitz

FIGURE = re.compile(r"^\s*(?:图\s*[A-Z]?\s*\d+|Fig(?:ure)?\.?\s+\d+)", re.I)
TABLE = re.compile(r"^\s*(?:表\s*\d+|Table\s+\d+|续\s*表|Table\s*\(continued\))", re.I)
CONTINUED = re.compile(r"^\s*(?:[（(]?续\s*表[)）]?|Table\s*(?:\d+\s*)?\(continued\))\s*$", re.I)
CJK = r"\u3400-\u9fff"


def _box(rect):
    return [round(float(n), 3) for n in rect]


def _contains_center(outer, inner):
    return outer.contains((inner.tl + inner.br) / 2)


def _padded(rect, n):
    return fitz.Rect(rect.x0 - n, rect.y0 - n, rect.x1 + n, rect.y1 + n)


def _source(page, rect):
    return [{"page": page.number + 1, "bbox": _box(rect)}]


def _join(rects):
    result = fitz.Rect(rects[0])
    for r in rects[1:]:
        result |= r
    return result


def _flat_text_background(page, rect, lines):
    # A sparse diagram may be mostly white. Only accept a panel when several
    # substantial text lines overlay a uniformly colored central area.
    if sum(fitz.Rect(line["bbox"]).width >= rect.width * .45 for line in lines) < 3:
        return False
    try:
        matches = [im for im in page.get_images(full=True)
                   if all(abs(a-b) < .01 for a,b in zip(page.get_image_bbox(im), rect))]
        if len(matches) != 1:
            return False
        xref, mask, width, height = matches[0][:4]
        if not xref or width * height > 1_000_000:
            return False
        for ref in (xref, mask):
            if not ref:
                continue
            pix = fitz.Pixmap(page.parent, ref)
            w, h = pix.width, pix.height
            center = fitz.IRect(w // 10, h // 10, w - w // 10, h - h // 10)
            if pix.color_topusage(center)[0] < 1 or pix.color_topusage()[0] < .9:
                return False
    except (AttributeError, RuntimeError, ValueError):
        return False
    return True


def _figure_area(cap, lines, objects, body_size, bounds):
    """Find a vertical band next to a caption; include graphics AND detached labels."""
    r = fitz.Rect(cap["bbox"])
    # Try the customary position above the caption first; permit a figure below.
    for above in (True, False):
        edge = r.y0 if above else r.y1
        limit = bounds.y0 if above else bounds.y1
        labels = []
        for line in lines:
            b = fitz.Rect(line["bbox"])
            gap = edge - b.y1 if above else b.y0 - edge
            if gap < -0.3:
                continue
            if (line["size"] >= body_size * .945 or FIGURE.match(line["text"])
                    or TABLE.match(line["text"])):
                limit = max(limit, b.y1) if above else min(limit, b.y0)
            else:
                labels.append(b)
        low, high = sorted([edge, limit])
        def in_band(q):
            return q.y0 >= low - 1 and q.y1 <= high + 1
        graphics = [q for q in objects if in_band(q)]
        if not graphics:
            continue
        candidates = [(q, True) for q in graphics]
        candidates.extend((q, False) for q in labels if in_band(q))
        candidates.sort(key=lambda item: -item[0].y1 if above else item[0].y0)
        used, has_graphic, last = [], False, edge
        for q, is_graphic in candidates:
            gap = last - q.y1 if above else q.y0 - last
            if gap > max(16, body_size * (3.6 if not used else 1.8)):
                break
            used.append(q)
            has_graphic |= is_graphic
            last = min(last, q.y0) if above else max(last, q.y1)
        if has_graphic and used:
            area = _padded(_join(used), 2) & bounds
            area.y0, area.y1 = max(area.y0, low+.3), min(area.y1, high-.3)
            if area.width >= 22 and area.height >= 16:
                return area
    return None


def _rule_grid(paths):
    horizontal, vertical, fills = set(), set(), 0
    for path in paths:
        for item in path.get("items", []):
            if item[0] == "l":
                a, b = item[1:3]
                if abs(a.y-b.y) < 1.4 and abs(a.x-b.x) >= 16:
                    horizontal.add(round((a.y+b.y)/2))
                if abs(a.x-b.x) < 1.4 and abs(a.y-b.y) >= 8:
                    vertical.add(round((a.x+b.x)/2))
            elif item[0] == "re":
                r = item[1]
                if r.width > 16 and r.height > 6:
                    fills += 1
                    horizontal.update([round(r.y0),round(r.y1)])
                    vertical.update([round(r.x0),round(r.x1)])
                elif r.width >= 16:
                    horizontal.add(round(r.y0))
                elif r.height >= 8:
                    vertical.add(round(r.x0))
    return len(horizontal) >= 3 and (len(vertical) >= 2 or fills >= 3)


def _cell_text(value):
    text = str(value or "").strip()
    text = re.sub(fr"(?<=[{CJK}])\s*\n\s*(?=[{CJK}])", "", text)
    return re.sub(r"\s+", " ", text)


def _md_table(rows):
    def row(values):
        # "<" and "&" could open markup inside a cell; ">" cannot.
        return "| " + " | ".join(escape(str(v or ""), quote=False).replace("&gt;", ">").replace("\\", "\\\\").replace("|", "\\|") for v in values) + " |"
    return "\n".join([row(rows[0]),row(["---"] * len(rows[0]))] + [row(r) for r in rows[1:]])


def _table_block(page, table):
    raw = table.extract()
    rows = [[None if v is None else _cell_text(v) for v in row] for row in raw]
    if len(rows) < 2 or len(rows[0]) < 2 or not any(v for row in rows for v in row):
        return None
    rect = fitz.Rect(table.bbox)
    block = dict(type="table", rows=rows, source=_source(page, rect), page_start=page.number+1,
                 page_end=page.number+1, text="\n".join(" | ".join(v or "" for v in row) for row in rows))
    if all(v is not None for row in rows for v in row):
        block["markdown"] = _md_table(rows)
        return block
    # Tabular cell rectangles represent real merged regions in page coordinates.
    cell_rows = [r.cells for r in table.rows]
    x_edges = [min(r[i][0] for r in cell_rows if r[i] is not None) for i in range(table.col_count)]
    y_edges = [min(v[1] for v in r if v is not None) for r in cell_rows]
    html_rows, cells, occupied = [], [], set()
    for i, row_rects in enumerate(cell_rows):
        html_cells = []
        for j, rr in enumerate(row_rects):
            if rr is None:
                continue
            height = sum(y < rr[3] - .5 for y in y_edges[i:])
            width = sum(x < rr[2] - .5 for x in x_edges[j:])
            span = {(iy, ix) for iy in range(i,i+height) for ix in range(j,j+width)}
            if not span or span.intersection(occupied):
                raise ValueError("overlapping table cells")
            occupied.update(span)
            value = rows[i][j] or ""
            cells.append(dict(row=i,column=j,rowspan=height,colspan=width,text=value))
            attrs = (f' rowspan="{height}"' if height > 1 else '') + (f' colspan="{width}"' if width > 1 else '')
            tag = 'th' if i == 0 else 'td'
            html_cells.append(f"<{tag}{attrs}>{escape(value)}</{tag}>")
        html_rows.append("<tr>" + "".join(html_cells) + "</tr>")
    if len(occupied) != len(rows)*len(rows[0]):
        raise ValueError("incomplete merged table grid")
    block["cells"] = cells
    block["html"] = block["markdown"] = "<table>\n" + "\n".join(html_rows) + "\n</table>"
    return block


def extract_regions(page, lines, output_dir, clip=None):
    """Return blocks, assets, exclusion rectangles, and review regions for a page."""
    p = page.number+1
    bounds = clip if clip is not None else page.rect * page.derotation_matrix
    blocks, assets, exclusions, issues = [], [], [], []
    def issue(kind, rect):
        issues.append(dict(page=p, kind=kind, bbox=_box(rect)))
    paths = page.get_drawings()
    if clip is not None:
        paths = [d for d in paths if d['rect'].y1 > clip.y0]
    image_info = page.get_image_info(xrefs=True)
    rasters = [box for im in image_info if not (box := fitz.Rect(im["bbox"]) & bounds).is_empty]
    raster_area = bounds.get_area()
    font_weights = Counter()
    for line in lines:
        if len(line['text'].strip()) >= 15:
            font_weights[round(line["size"], 1)] += len(line['text'])
    body_size = font_weights.most_common(1)[0][0] if font_weights else 11.
    objects = [_padded(fitz.Rect(d['rect']),.3) for d in paths]
    objects += [r for r in rasters if r.get_area() < .65 * raster_area]
    def image_block(rect, cap=None):
        # Captions remain ordinary source text for reading order and auditing.
        idx = len(assets)+1
        aid = f"p{p:04d}_fig_{idx:02d}"
        pix, ext = render_figure(page, rect, image_info)
        path = f"images/{aid}.{ext}"
        dst = Path(output_dir)/path
        dst.parent.mkdir(parents=True, exist_ok=True)
        save_figure(pix, dst)
        label = (cap or {}).get("text", "").strip()
        alt = label.replace("\\","\\\\").replace("[","\\[").replace("]","\\]")
        indexed = [ln["text"] for ln in lines if _contains_center(rect,fitz.Rect(ln["bbox"]))]
        assets.append(dict(asset_id=aid,path=path,kind="figure",page=p,bbox=_box(rect),
                           width_px=pix.width,height_px=pix.height))
        blocks.append(dict(type="image",text="\n".join(indexed),markdown=f"![{alt}]({path})",
                           page_start=p,page_end=p,source=_source(page,rect),asset_id=aid,path=path,caption=label))
        exclusions.append(_box(rect))
    for cap in lines:
        t = cap["text"].strip()
        # Exclude narrative references such as "图 1-1 shows ...。".
        if not FIGURE.match(t) or len(t) > 100 or t.endswith(("。","；")):
            continue
        rect = _figure_area(cap, lines, objects, max(body_size, cap["size"] / .94), bounds)
        if rect and rect.y0 >= cap['bbox'][3]:
            issue('figure_below_caption',rect)
        if rect and not any(_contains_center(fitz.Rect(b),rect) for b in exclusions):
            image_block(rect,cap)
        elif not rect and cap['size'] <= body_size:
            issue('figure_caption_without_region',fitz.Rect(cap['bbox']))
    if _rule_grid(paths):
        try:
            kwargs = {"paths":paths} if "paths" in inspect.signature(page.find_tables).parameters else {}
            if clip is not None:
                kwargs['clip'] = clip
            tables = page.find_tables(**kwargs).tables
        except (AttributeError, TypeError, ValueError, RuntimeError):
            issue('table_detection',bounds)
            tables = []
        for table in tables:
            rect = fitz.Rect(table.bbox)
            if any(_contains_center(fitz.Rect(b),rect) for b in exclusions):
                continue
            try:
                block = _table_block(page,table)
            except (ValueError, IndexError, TypeError):
                issue('table_grid',rect)
                continue
            if block:
                blocks.append(block)
                exclusions.append(_box(rect))
    for line in lines:
        if (TABLE.match(line["text"]) and not line["text"].endswith(("。","；"))
                and not any(b["type"] == "table" for b in blocks)):
            issue("table_caption_without_region", fitz.Rect(line["bbox"]))
    # Unlabelled vector diagrams may carry all meaning in paths. Distinguish
    # complex connected objects from individual rules, shaded boxes and margins.
    substantial = [d for d in paths if max(d["rect"].width, d["rect"].height) > 8
                   and not any(_contains_center(fitz.Rect(b), d["rect"]) for b in exclusions)]
    if substantial and hasattr(page,"cluster_drawings"):
        try:
            clusters = page.cluster_drawings(drawings=substantial)
        except TypeError:  # Older PyMuPDF releases have no drawings argument.
            clusters = page.cluster_drawings()
        for cluster in clusters:
            if (cluster.width < bounds.width*.12 or cluster.height < 26 or
                    any(_contains_center(fitz.Rect(b),cluster) for b in exclusions)):
                continue
            members = [d for d in substantial if _contains_center(_padded(cluster,1),d["rect"])]
            if sum(len(d["items"]) for d in members) < 6:
                continue
            if len(members) >= 4 and all(d["rect"].width < 2 or d["rect"].height < 2 for d in members):
                # Rectangular borders alone can be layout containers. Keep the
                # text and flag likely grids the table parser could not recover.
                if not _rule_grid(members):
                    continue
            issue("unlabelled_vector_region",cluster & bounds)
    for rect in sorted(rasters,key=lambda r:-r.get_area()):
        if rect.get_area() >= .65*raster_area:
            if sum(len(ln['text'].strip()) for ln in lines) < 60:
                issue('scan_or_image_backed_title',rect)
            continue
        if rect.width < 28 or rect.height < 16 or rect.get_area() < raster_area*.005:
            continue
        if any(_contains_center(fitz.Rect(b),rect) for b in exclusions):
            continue
        if any(bg.get_area() >= .65*raster_area and bg.contains(rect) for bg in rasters):
            continue
        overlay = [ln for ln in lines if _contains_center(rect,fitz.Rect(ln['bbox']))]
        if overlay:
            # A raster behind several body lines is often a decorative text-box
            # background; keep the real text and queue a visual check.
            if not _flat_text_background(page, rect, overlay):
                issue('unlabelled_raster_with_text',rect)
            continue
        image_block(rect)
        issue("unlabelled_illustration",rect)
    return blocks,assets,exclusions,issues


def merge_continued_tables(blocks):
    """Merge adjacent simple table fragments only on an explicit continuation cue."""
    out = []
    for block in blocks:
        if block['type']=='table' and len(out)>=2:
            cue, prior = out[-1], out[-2]
            if (CONTINUED.fullmatch(cue['text'].strip()) and prior['type']=='table'
                    and prior['page_end']+1==block['page_start']==cue['page_start']
                    and prior['rows'][0]==block['rows'][0]
                    and 'cells' not in prior and 'cells' not in block):
                combined = dict(prior)
                combined['rows'] = prior['rows'] + block['rows'][1:]
                combined['source'] = prior['source'] + cue['source'] + block['source']
                combined['page_end'] = block['page_end']
                combined['continuation_label'] = cue['text']
                combined['text'] = "\n".join(" | ".join(r) for r in combined['rows'])
                combined['markdown'] = _md_table(combined['rows'])
                out[-2:] = [combined]
                continue
        out.append(block)
    return out
