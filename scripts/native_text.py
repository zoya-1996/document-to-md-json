"""Recover visual lines and source-attributed Markdown from native PDF text."""

from collections import Counter, defaultdict
from statistics import median
import re
import unicodedata

try:
    import pymupdf as fitz
except ImportError:
    import fitz

from native_math import MATH_FONT, fold_math, inline_math


CJK = r"\u3400-\u9fff\uf900-\ufaff"
CHNUM = "〇零一二三四五六七八九十百千两壹贰叁肆"
CHAPTER = re.compile(r"^(第\s*[%s\d]+\s*(部分|篇|章|节))" % CHNUM)
SECTION = re.compile(r"^[%s]+\s*、" % CHNUM)
SUBSECTION = re.compile(r"^[（(]\s*[%s]+\s*[）)]" % CHNUM)
NUMBERED = re.compile(r"^(?:\d{1,2}[.．](?!\d)|[（(]\s*\d{1,2}\s*[）)])")
REFERENCE = re.compile(r"^[\[［]\s*\d{1,4}\s*[\]］]")
BULLET = re.compile(r"^([•▪●○◦￮∘◆◇·]|[-*](?!>))\s*")
# List markers that Symbol and Wingdings place in the private-use area.
SYMBOL_BULLET = re.compile(r"^[\uf0b7\uf0a7\uf0a8\uf06c\uf06e\uf075\uf076\uf0d8\uf0fc\uf09f]\s*")
CAPTION = re.compile(r"^(?:图|表|Fig(?:ure)?\.?|Table)\s*\d+(?:\s*[-−–.．]\s*\d+)?(?:\b|\s|(?=[\u3400-\u9fff]))", re.I)
LANGUAGES = {"python","solidity","javascript","typescript","sql","bash","shell","java","c","c++","c#","rust","go","ruby","json","yaml","html","css"}
CODE_START = re.compile(r"^(?:struct |class |def |function |import |from |contract |select |const |let |public |#include|#!|\{|\[)",re.I)
LEADER = re.compile(r"(?:\s*[.．·…]){3,}\s*")
FOOT_MARK = re.compile(r"^(?:[①-⑳]|[*†‡]|\[?\d{1,2}\]?\s+)")
END = re.compile(r"[。！？.!?：:；;][”’」』）)]*(?:\[\d+(?:,\d+)*\])?$")
REVIEW = {
    "vertical_text": "核对旋转文字的方向与阅读顺序",
    "columns": "核对跨栏标题和栏内顺序",
    "partial_region": "图表边界穿过视觉行，检查排除区域与正文衔接",
    "text_encoding": "核对替代字符或私用区字形",
    "empty_text": "原页无可提取文字，检查是否空白或需要 OCR",
    "sparse_page": "文字稀疏且位于页边，核对出版标识、图形文字或扫描区域",
    "incomplete_heading": "分部或章号缺字，请与原图及目录对照",
    "aligned_fields": "同页多行标签和值分栏对齐，核对字段顺序",
}


def union(boxes):
    boxes = list(boxes)
    return [round(f(b[i] for b in boxes), 3) for i, f in enumerate((min, min, max, max))]


def squash(text):
    """Normalize for matching only, never for transcription."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


def _compact(text):
    text = re.sub(r"[ \t\r\n]+", " ", text).strip()
    text = re.sub(f"(?<=[{CJK}]) +(?=[{CJK}])", "", text)
    text = re.sub(r" +([，。；、？！：,;:!?）】》\]])", r"\1", text)
    return re.sub(r"([（【《\[]) +", r"\1", text)


def _join_text(a, b):
    if not a or not b:
        return a+b
    if a[-1].isascii() and a[-1].isalnum() and b[0].isascii() and b[0].isalnum():
        return a + " " + b
    return a+b


def _visual_line(pieces, column=None):
    # Glyphs are (text, x0, y0, x1, y1). An original PDF span can overlap another
    # span horizontally, e.g. a reference fitted between two body fragments.
    native = all("word_line" in p for p in pieces)
    if native:
        # The Word renderer encodes a line in reading order, including overlapping
        # glyphs such as em dashes. Only separate objects need geometric ordering.
        groups = defaultdict(list)
        for p in pieces:
            groups[p["word_line"]].append(p)
        pieces = [p for group in sorted(groups.values(), key=lambda group: min(p["box"][0] for p in group))
                  for p in sorted(group, key=lambda p: p["word_span"])]
    glyphs = [g for p in pieces for g in p["glyphs"]]
    # Glyphs set in a mathematical font keep their size and baseline for scripts.
    owner = ({id(g): p for p in pieces for g in p["glyphs"]}
             if any(p.get("math") for p in pieces) else None)
    if not native and all(not p["vertical"] for p in pieces):
        glyphs.sort(key=lambda g:g[1])
    text = []
    prev = None
    sizes, fonts = Counter(), Counter()
    for p in pieces:
        sizes[p["size"]] += len(p["glyphs"])
        fonts[p["font"]] += len(p["glyphs"])
    size = sizes.most_common(1)[0][0]
    cells = []
    for g in glyphs:
        gap = ""
        if prev and g[1]-prev[3] > size*.18 and not (g[0].isspace() or prev[0].isspace()):
            # Wide layout gaps between CJK runs (e.g. chapter number and title)
            # also carry information. Most justified CJK has much smaller gaps.
            if g[0][0].isascii() or prev[0][-1].isascii() or g[1]-prev[3] > size*.7:
                gap = "　" if g[1]-prev[3] > size*.8 and not (g[0][0].isascii() or prev[0][-1].isascii()) else " "
                text.append(gap)
        text.append(g[0])
        if owner is not None:
            piece = owner[id(g)]
            cells.append((gap, g[0], piece["size"], piece.get("y", piece["baseline"]), bool(piece.get("math"))))
        prev = g
    raw_text="".join(text).strip()
    line = dict(text=_compact(raw_text), _raw=raw_text, bbox=union(g[1:] for g in glyphs if g[0].strip()),
                size=size, font=fonts.most_common(1)[0][0], fonts=list(fonts),
                sizes=sorted(sizes), baseline=round(median(p["baseline"] for p in pieces), 2),
                column=column, vertical=any(p["vertical"] for p in pieces),
                _glyphs=glyphs, _word_order=native)
    formula = inline_math(cells) if cells else None
    if formula:
        markdown = _compact(formula[0].replace("　", " "))
        # Full-width punctuation already separates a formula from the prose.
        markdown = re.sub(r"(?<=[：，。；、（）“”]) (?=\$)|(?<=\$) (?=[：，。；、（）“”])", "", markdown)
        line.update(md=markdown, _math_head=formula[1], _math_tail=formula[2])
    return line


def _gutter(rows, width, size):
    """Look for a persistent central blank strip flanked by substantial lines."""
    gaps = []
    extents = []
    for row in rows:
        spans = sorted((p["box"][0], p["box"][2]) for p in row)
        left, right = spans[0][0], spans[0][1]
        for x0, x1 in spans[1:]:
            if x0-right > size*1.45 and right-left > width*.11 and spans[-1][1]-x0 > width*.11:
                gaps.append((right, x0))
            right = max(right, x1)
        extents.append((left, right, row[0]["baseline"]))

    def supported_gutter():
        required = max(4, len(rows)*.32)
        if len(gaps) >= required:
            best = max((sum(x0 < width*i/100 < x1 for x0, x1 in gaps), -abs(i-50), i)
                       for i in range(28, 73))
            if best[0] >= required:
                return width*best[2]/100
        return None

    gutter = supported_gutter()
    if gutter is not None:
        return gutter
    # Independent columns often use different baselines. Two adjacent substantial
    # rows can also bound the gutter when they are close in y and disjoint in x.
    # Count each row once so isolated labels cannot supply repeated evidence.
    aligned_gaps = len(gaps)
    previous = None
    for current in extents:
        if previous is not None and current[2]-previous[2] <= size*1.6:
            left, right = sorted((previous, current))
            if (right[0]-left[1] > size*1.45 and left[1]-left[0] > width*.17
                    and right[1]-right[0] > width*.17):
                gaps.append((left[1], right[0]))
                previous = None
                continue
        previous = current
    return supported_gutter() if len(gaps) > aligned_gaps else None


def _order_rows(rows, gutter):
    if gutter is None:
        return [_visual_line(row) for row in rows]
    lines, left, right = [], [], []
    for group in rows:
        if any(p["box"][0] < gutter-1 and p["box"][2] > gutter+1 for p in group):
            lines.extend(left + right)
            left, right = [], []
            lines.append(_visual_line(group))
        else:
            for side, queue in ((0, left), (1, right)):
                parts = [p for p in group if int((p["box"][0]+p["box"][2])/2 > gutter) == side]
                if parts:
                    queue.append(_visual_line(parts, side))
    return lines + left + right


def _origin(char):
    return round(char["origin"][0], 2), round(char["origin"][1], 2)


def extract_lines(page, clip=None, textpage=None, word=False, fixes=None):
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
    raw = page.get_text("rawdict", flags=flags, clip=clip, textpage=textpage)
    pieces, vertical = [], []
    word_line = 0
    for block in raw["blocks"]:
        for line in block.get("lines", []):
            tilted = abs(line.get("dir", (1, 0))[1]) > .05 or line.get("dir", (1, 0))[0] < 0
            line_start = len(pieces)
            for index, span in enumerate(line["spans"]):
                if fixes:
                    glyphs = [(fixes.get(_origin(c), c["c"]), *[round(v, 3) for v in c["bbox"]])
                              for c in span["chars"] if c["c"]]
                else:
                    glyphs = [(c["c"], *[round(v, 3) for v in c["bbox"]]) for c in span["chars"] if c["c"]]
                printed = [g for g in glyphs if g[0].strip()]
                if not printed:
                    continue
                piece = dict(box=union(g[1:] for g in printed), glyphs=glyphs,
                             baseline=span["origin"][1], size=round(span["size"], 2),
                             font=span["font"], vertical=tilted)
                if not tilted and MATH_FONT.search(span["font"]):
                    piece.update(math=True, y=span["origin"][1],
                                 glyphs=[(fold_math(g[0]), *g[1:]) for g in glyphs])
                if word and not tilted:
                    piece.update(word_line=word_line, word_span=index)
                (vertical if tilted else pieces).append(piece)
            if word and not tilted and len(pieces) > line_start:
                # A raised reference or a shifted initial belongs to this line.
                # Use the longest run for grouping, keeping original glyph boxes.
                members = pieces[line_start:]
                baseline = max(members, key=lambda p: len(p["glyphs"]))["baseline"]
                for p in members:
                    p["baseline"] = baseline
            word_line += 1
    if not pieces:
        return [_visual_line([p]) for p in vertical]
    font_hist = Counter()
    for p in pieces:
        font_hist[p["size"]] += len(p["glyphs"])
    size = font_hist.most_common(1)[0][0]
    rows, small = [], []
    for p in sorted(pieces, key=lambda p:p["baseline"]):
        if p["size"] < size*.74:
            small.append(p)
            continue
        if not rows or p["baseline"]-rows[-1][0] > min(size*.52, p["size"]*.52):
            rows.append((p["baseline"], [p]))
        else:
            rows[-1][1].append(p)
    # Attach raised citations to their nearest physically overlapping regular line.
    for p in small:
        candidates = [r for r in rows if abs(r[0]-p["baseline"]) < size*.87]
        if candidates:
            row = min(candidates, key=lambda r: abs(r[0]-p["baseline"]))
            row[1].append(p)
        else:
            rows.append((p["baseline"], [p]))
    groups = [r[1] for r in sorted(rows,key=lambda r:r[0])]
    # TOC leaders and table rows also contain whitespace columns.
    if any("...." in "".join(g[0] for g in p["glyphs"]) for p in pieces):
        gutter = None
    else:
        gutter = _gutter(groups, page.cropbox.width, size)
    lines = _order_rows(groups, gutter)
    for p in vertical:
        # Insert next to the nearest same-height row while preserving column order.
        j = next((i for i,l in enumerate(lines) if l["bbox"][1] > p["box"][1]), len(lines))
        lines.insert(j, _visual_line([p]))
    return lines


def _margin_key(page, line):
    box, text = line["bbox"], line["text"]
    y = (box[1]+box[3])/(2*page["height"])
    if .12 < y < .88 or len(text)>110:
        return None
    signature = re.sub(r"\d+", "#", squash(text))
    return ("top" if y <= .12 else "bottom", signature)


def _margins(pages):
    seen = defaultdict(list)
    for p in pages:
        for l in p["lines"]:
            key = _margin_key(p,l)
            if key:
                seen[key].append((p["page"], (l["bbox"][1]+l["bbox"][3])/(2*p["height"])))
    repeated={k:[y for _,y in vals] for k,vals in seen.items() if len({n for n,_ in vals})>=2}
    # A chapter header can lose a tiny border ornament on one page. Accept
    # its unadorned form only at matching heights on nearby recurring pages.
    for key,vals in seen.items():
        side,title=key
        if key in repeated or side!="top" or len(title)<10 or not CHAPTER.match(title):
            continue
        for other in tuple(repeated):
            if other[0]!=side or not other[1].startswith(title) or not 1<=len(other[1])-len(title)<=4:
                continue
            if len({n for n,_ in seen[other]})<2:
                continue
            matches=[y for n,y in seen[other] if any(abs(n-m)<=4 and abs(y-v)<.008 for m,v in vals)]
            if len(matches)>=2:
                repeated[key]=matches
                break
    return repeated


def _is_margin(page,line,locations):
    key = _margin_key(page,line)
    if key not in locations:
        return False
    y = (line["bbox"][1]+line["bbox"][3])/(2*page["height"])
    return sum(abs(v-y)<.008 for v in locations[key])>=2


def _clip_regions(line, boxes):
    """Split only when an excluded rectangle actually covers part of a row."""
    b = line["bbox"]
    intersect = [r for r in boxes if min(r[2], b[2])>max(r[0], b[0]) and min(r[3], b[3])>max(r[1],b[1])]
    if not intersect:
        return [line], 0
    glyphs = line["_glyphs"]
    runs, group, removed = [], [], 0
    for g in glyphs:
        x, y = (g[1]+g[3])/2, (g[2]+g[4])/2
        if any(r[0]<=x<=r[2] and r[1]<=y<=r[3] for r in intersect):
            if group:
                runs.append(group)
                group=[]
            removed += len(g[0].strip())
        else:
            group.append(g)
    if not removed:
        return [line], 0
    if group:
        runs.append(group)
    result = []
    for run in runs:
        if not any(g[0].strip() for g in run):
            continue
        part = dict(line)
        piece = dict(glyphs=run, baseline=line["baseline"], size=line["size"],
                     font=line["font"], vertical=line["vertical"])
        if line.get("_word_order"):
            piece.update(word_line=0, word_span=0, box=line["bbox"])
        partial=_visual_line([piece], line["column"])
        for key in ("md", "_math_head", "_math_tail"):
            part.pop(key, None)
        part.update(text=partial["text"], _raw=partial["_raw"], bbox=partial["bbox"], _glyphs=run)
        result.append(part)
    return result, removed


def _glyph_count(line):
    return sum(len(g[0].strip()) for g in line["_glyphs"])


def _symbol_bullet(line):
    # Office suites draw list markers with a symbol font whose name varies
    # (Symbol, Wingdings, KingsoftSign). The marker precedes the item's own text.
    mark = SYMBOL_BULLET.match(line["text"])
    return bool(mark and line["text"][mark.end():].strip())


def _block(page,line,kind,level=0):
    text=line["text"]
    source=line.get("md",text)
    if kind=="heading":
        md="#"*level+" "+source
    elif kind=="toc_entry":
        md="- "+LEADER.sub("　",source)
    elif kind=="list_item":
        md=(SYMBOL_BULLET if _symbol_bullet(line) else BULLET).sub("- ", source, count=1)
    else:
        md=source
    block=dict(type=kind, text=text, markdown=md, page_start=page, page_end=page,
               source=[dict(page=page,bbox=list(line["bbox"]))])
    if level:
        block["level"]=level
    if line.get("_math_tail"):
        block["_math_tail"]=True
    return block


def _match_type(line, body, bookmarks, toc, refs, page, section_level):
    t, size = line["text"], line["size"]
    if toc and (LEADER.search(t) or CHAPTER.match(t)):
        return "toc_entry",0
    if squash(t) in bookmarks:
        return "heading",max(1,min(6, bookmarks[squash(t)]))
    if refs and REFERENCE.match(t):
        return "reference",0
    if CAPTION.match(t) and (size < body*.97 or len(t)<38 and not re.search(r"[。？！]",t)):
        return "caption",0
    m=CHAPTER.match(t)
    if m and len(t)<95 and (size>=body*1.06 or m.end()==len(t)):
        return "heading", {"部分":1,"篇":1,"章":1,"节":2}[m[2]]
    if SECTION.match(t) and len(t)<95:
        return "heading",3
    if SUBSECTION.match(t) and len(t)<90:
        if (not END.search(t) or (t.endswith(("?", "？")) and (
                size >= body*1.08 or re.search("Hei|Bold",line["fonts"][0],re.I)))):
            return "heading",min(6,section_level+1)
    if NUMBERED.match(t) and len(t)<75 and (size >=body*1.04 or size<body*.94 or re.search("Hei|Bold",line["font"],re.I)):
        return "heading",5
    if size>body*1.24 and len(t)<90:
        return "heading",1 if size>body*1.6 else 3
    if BULLET.match(t) or _symbol_bullet(line):
        return "list_item",0
    if (line["bbox"][1]>page["height"]*.72 and size<body*.84 and FOOT_MARK.match(t)
        and (t[0] in "①②③④⑤⑥⑦⑧⑨⑩*†‡" or min(line["sizes"])<size*.78)):
        return "footnote",0
    return "paragraph",0


def _wrapped_heading(active, last, line, kind, bookmarks, body, right, gap):
    if active["type"] != "heading" or last["column"] != line["column"]:
        return False
    if abs(last["size"]-line["size"]) > .3 or last["font"] != line["font"]:
        return False
    if not 0 < gap <= line["size"]*2.2:
        return False
    if squash(active["text"] + line["text"]) in bookmarks:
        return True
    # A numbered title can fill a line and wrap to the body margin. Require
    # distinctive title type and an unnumbered continuation to avoid merging
    # an ordinary body paragraph or the next numbered heading.
    return (kind=="paragraph" and line["size"] > body*1.08 and
            bool(SUBSECTION.match(active["text"]) or SECTION.match(active["text"])) and
            last["bbox"][2] >= right-body and
            line["bbox"][0] < last["bbox"][0]-body*.6 and
            not any(p.match(line["text"]) for p in (CHAPTER, SECTION, SUBSECTION, NUMBERED)))


def _text_start(line):
    """Left edge of a list item's own text, where its wrapped lines align."""
    mark=(SYMBOL_BULLET if _symbol_bullet(line) else BULLET).match(line["_raw"])
    skip=len(line["_raw"][:mark.end()].replace(" ","").replace("　","")) if mark else 0
    printed=[g for g in line["_glyphs"] if g[0].strip()]
    return printed[skip][1] if mark and skip < len(printed) else line["bbox"][0]


def _has_math(line):
    return any(MATH_FONT.search(f) for f in line["fonts"])


def _merge(block,line,source_page):
    text=line["text"]
    md=line.get("md",text)
    if (block["type"]=="reference" and re.search(r"[A-Za-z\]\)]\s*[.,]$",block["text"])
            and re.match(r"[A-Za-z]",text)):
        text=" "+text
        md=" "+md
    block["text"]=_join_text(block["text"],text)
    if block.pop("_math_tail",False) and line.get("_math_head"):
        # One formula wrapped over two visual lines.
        block["markdown"]=block["markdown"][:-1]+" "+md[1:]
    else:
        block["markdown"]=_join_text(block["markdown"],md)
    if line.get("_math_tail"):
        block["_math_tail"]=True
    if source_page==block["page_end"]:
        block["source"][-1]["bbox"]=union([block["source"][-1]["bbox"],line["bbox"]])
    else:
        block["source"].append(dict(page=source_page,bbox=list(line["bbox"])))
        block["page_end"]=source_page


def _code_labels(pages, margins):
    """Tag language-labelled listings, retaining visual indentation across pages."""
    rows=[(p,l) for p in pages for l in p["lines"] if not _is_margin(p,l,margins)]
    labels={}
    for i,(p,line) in enumerate(rows[:-1]):
        lang=line["text"].lower()
        if lang not in LANGUAGES or id(line) in labels:
            continue
        next_page,first=rows[i+1]
        if not CODE_START.match(first["text"]) or next_page["page"]!=p["page"]:
            continue
        labels[id(line)]=(lang,i,True)
        for _,entry in rows[i+1:]:
            if abs(entry["size"]-first["size"])>.6 or entry["font"]!=first["font"] or entry["text"].lower() in LANGUAGES:
                break
            labels[id(entry)]=(lang,i,False)
    return labels


def _append_code(block,line,n,left,prev_indent):
    indent=round(max(0,line["bbox"][0]-left)/max(1,line["size"]*.5))
    raw=line.get("_raw",line["text"]).strip()
    # A long assignment split by typesetting can restart at the left margin.
    wrapped=indent<prev_indent and bool(re.search(r"(?<![=<>!])=$",block["text"]))
    sep=" " if wrapped else "\n"+" "*indent
    block["text"]+=sep+raw
    block["markdown"]=block["markdown"][:-4]+sep+raw+"\n```"
    if block["page_end"]==n:
        block["source"][-1]["bbox"]=union([block["source"][-1]["bbox"],line["bbox"]])
    else:
        block["source"].append(dict(page=n,bbox=list(line["bbox"])))
        block["page_end"]=n
    return indent


def build_text_pages(pages, exclusions):
    """Return blocks once at their starting page, plus page-specific review locations."""
    margins=_margins(pages)
    code_labels=_code_labels(pages,margins)
    code_blocks={}
    sizes=Counter()
    for p in pages:
        for l in p["lines"]:
            sizes[l["size"]] += len(l["text"])
    body=sizes.most_common(1)[0][0] if sizes else 12
    by_page, issues = {}, []
    refs=False
    tail=None
    section_level=3
    for p in pages:
        n=p["page"]
        blocks=[]
        by_page[n]=blocks
        lines=[]
        exclusions_here=exclusions.get(n, [])
        tally=Counter(source=0, margin=0, region=0, body=0)
        bookmarks={squash(b["title"]):b["level"] for b in p.get("bookmarks",[])}
        marks={}
        for l in p["lines"]:
            cnt=_glyph_count(l)
            tally["source"]+=cnt
            if _is_margin(p,l,margins):
                tally["margin"]+=cnt
                continue
            kept,removed=_clip_regions(l,exclusions_here)
            tally["region"]+=removed
            if removed and kept:
                marks.setdefault("partial_region",l["bbox"])
            for part in kept:
                if part["vertical"]:
                    marks.setdefault("vertical_text",part["bbox"])
                if part["column"] is not None:
                    marks.setdefault("columns",part["bbox"])
                visible=SYMBOL_BULLET.sub("",part["text"],count=1) if _symbol_bullet(part) else part["text"]
                if re.search("[\uFFFD\uE000-\uF8FF]",visible):
                    marks.setdefault("text_encoding",part["bbox"])
                lines.append(part)
        if not lines and not tally["source"]:
            marks["empty_text"]=[0,0,p["width"],p["height"]]
        if not lines:
            tail=None
        if lines and sum(_glyph_count(l) for l in lines)<30 and all(l["bbox"][3]<p["height"]*.15 for l in lines):
            marks["sparse_page"]=union(l["bbox"] for l in lines)
        # Large intra-line gaps repeated across rows also occur in a copyright
        # colophon with aligned fields. Preserve each row for verification.
        # The gap after a list marker is not a field separator.
        form = len(lines)>5 and sum("　" in (SYMBOL_BULLET if _symbol_bullet(l) else BULLET).sub("",l["text"],count=1)
                                    and len(l["text"])<55 for l in lines)>len(lines)*.4
        if form:
            marks["aligned_fields"]=union(l["bbox"] for l in lines)
        comparable=[l for l in lines if body*.87 <= l["size"] <= body*1.15 and len(l["text"])>=10]
        lefts=[l["bbox"][0] for l in comparable]
        rights=sorted(l["bbox"][2] for l in comparable)
        left=sorted(lefts)[len(lefts)//10] if lefts else 0
        right=rights[max(0,int(len(rights)*.85)-1)] if rights else p["width"]
        steps=[b["baseline"]-a["baseline"] for a,b in zip(comparable,comparable[1:])
               if body*.9 < b["baseline"]-a["baseline"] < body*2.7]
        typical=sorted(steps)[len(steps)//3] if steps else 1.55*body
        last=None
        active=None
        hang=None
        marker_line=None
        for line in lines:
            tally["body"]+=_glyph_count(line)
            t=line["text"]
            code=code_labels.get(id(line))
            if code:
                lang,key,is_label=code
                if is_label:
                    active=_block(n,line,"code")
                    active["markdown"]="```"+lang+"\n```"
                    code_blocks[key]=[active,line["bbox"][0],0]
                    blocks.append(active)
                elif key in code_blocks:
                    active,edge,indent=code_blocks[key]
                    code_blocks[key][2]=_append_code(active,line,n,edge,indent)
                else:
                    active=_block(n,line,"paragraph")
                    blocks.append(active)
                last=line
                continue
            if squash(t) in ("参考文献","references","bibliography"):
                refs=True
            toc = p.get("printed_toc", False) or line["bbox"][3] <= (p.get("toc_end") or 0) + .01
            kind,level=_match_type(line,body,bookmarks,toc,refs,p,section_level)
            if kind=="heading":
                if CHAPTER.match(t):
                    section_level=3
                elif SECTION.match(t):
                    section_level=level
            if kind=="heading" and re.match(r"^第\s*(?:部分|篇|章|节)",t):
                marks["incomplete_heading"]=line["bbox"]
            x,y,r,b=line["bbox"]
            join=False
            if (last and active and active["type"]=="heading" and
                (CHAPTER.fullmatch(active["text"]) or active["text"] in ("序章","绪章")) and
                kind in ("heading","paragraph") and not CHAPTER.match(t) and
                abs(last["size"]-line["size"]) < body*.14 and x > p["width"]*.18):
                active["text"]+="　"
                active["markdown"]+="　"
                join=True
            elif (last and active and kind in ("paragraph","heading") and
                  _wrapped_heading(active,last,line,kind,bookmarks,body,right,line["baseline"]-last["baseline"])):
                join=True
            elif last and active and kind=="paragraph" and last["column"]==line["column"]:
                gap=line["baseline"]-last["baseline"]
                align=x<=left+body*.8 or (active["type"] in ("list_item","reference","footnote") and x<last["bbox"][0]+body*.4)
                full=last["bbox"][2] >= right-body*2
                open_end=full and not END.search(last["text"])
                if (open_end and active["type"]=="list_item" and hang is not None and abs(x-hang)<=body*.8
                        and (last is marker_line or abs(last["bbox"][0]-hang)<=body*.8)):
                    # Wrapped lines of an item align with its text, right of the marker.
                    # A finished sentence, or an item whose earlier lines wrap to the
                    # margin, may instead be followed by an indented paragraph.
                    align=True
                # A taller glyph widens the pitch of its own line only: a formula
                # anywhere, or the marker on the first line of a list item.
                reach=typical*1.23
                if open_end and (_has_math(last) or _has_math(line)):
                    reach=typical*1.9
                elif open_end and active["type"]=="list_item" and last is marker_line:
                    reach=typical*1.36
                near=0 < gap < (max(typical*1.23,body*2.2) if active["type"]=="reference" else reach)
                font_match=abs(last["size"]-line["size"])<max(.9,body*.12)
                if not font_match and _has_math(line):
                    # Subscripts can outnumber the full-size letters of a wrapped formula.
                    font_match=any(abs(size-last["size"]) < .4 for size in line["sizes"])
                if not font_match and re.search(r"[\[［]\s*\d[\d\s,，–-]*[\]］][。，.!?：:；;]?$",t):
                    # A superscript citation can outnumber the body glyphs on
                    # the last line, making its small font the nominal size.
                    font_match=any(abs(size-last["size"]) < .4 for size in line["sizes"])
                cross_object=any(last["bbox"][3]<= (q[1]+q[3])/2 <= y for q in exclusions_here)
                join=not form and near and not cross_object and font_match and align and (full or active["type"]=="reference" or not END.search(last["text"])) and active["type"] in ("paragraph","reference","list_item","footnote")
                if join and not full and active["type"]=="paragraph" and x>last["bbox"][0]+body*1.5:
                    # A short line followed by a deeper indent starts a new paragraph,
                    # even where a list-heavy page hides the true left margin.
                    join=False
                if (not join and not form and 0 < gap < typical*1.5 and not cross_object and font_match and open_end
                        and active["type"] in ("paragraph","list_item") and x<=left+body*3.2
                        and re.search(r"[\u3400-\u9fffA-Za-z，、,]$",last["text"])):
                    # Possibly a hard return typed inside a sentence. Typography cannot
                    # tell it from two adjacent items, so the reviewer decides by reading.
                    active["_open_end"]=True
                if (active["type"]=="footnote" and 0 < gap < typical*1.5
                        and re.fullmatch(r"——\s*[\u3400-\u9fff]{1,8}注",t)):
                    join=True
                if (not cross_object and near and active["type"] in ("paragraph","list_item") and
                    re.fullmatch(r"[\[［][\d,，– \-]+[\]］][。，.!?；;]?",t)):
                    join=True
                if active["type"]=="heading" and CHAPTER.fullmatch(active["text"]) and font_match and x>p["width"]*.22:
                    join=True
            elif last is None and tail and (kind=="paragraph" or (
                kind=="heading" and abs(line["size"]-body)<.4 and len(t)>30 and
                re.search(r"[,，]",t) and not any(pat.match(t) for pat in (CHAPTER, SECTION, SUBSECTION, NUMBERED)))):
                prev,prevline,prev_right,prev_page,prev_hang=tail
                if (prev_page["page"]+1==n and prev["type"] in ("paragraph","reference","list_item") and
                    line["column"] is None and prevline["column"] is None and
                    not END.search(prevline["text"]) and
                    (x<left+body*.55 or (prev["type"]=="list_item" and (
                        x<prevline["bbox"][0]+body*.4 or prev_hang is not None and abs(x-prev_hang)<=body*.8))) and
                    prevline["bbox"][2]>=prev_right-body*1.35 and
                    prevline["bbox"][3]>prev_page["height"]*.77 and y<p["height"]*.21 and
                    abs(prevline["size"]-line["size"])<body*.12 and
                    not any(q[1]<y for q in exclusions_here) and
                    not any(q[3]>prevline["bbox"][3] for q in exclusions.get(prev_page["page"],[]))):
                    active=prev
                    hang=prev_hang
                    join=True
            if join:
                active.pop("_open_end",None)
                _merge(active,line,n)
            else:
                if active is not None and kind!="paragraph":
                    active.pop("_open_end",None)
                active=_block(n,line,kind,level)
                hang=_text_start(line) if kind=="list_item" else None
                marker_line=line if kind=="list_item" else None
                blocks.append(active)
            last=line
        if last:
            tail=(active,last,right,p,hang)
        if tally["source"]!=tally["margin"]+tally["region"]+tally["body"]:
            raise ValueError(f"Page {n}: inconsistent text ownership {dict(tally)}")
        p["text_coverage"]=dict(tally)
        for kind,bbox in marks.items():
            issues.append(dict(page=n,kind=kind,bbox=list(bbox),detail=REVIEW[kind]))
    for blocks in by_page.values():
        for block in blocks:
            block.pop("_math_tail",None)
    return by_page,issues


def open_sentences(blocks):
    """Adjacent block pairs where a full line stops mid-phrase; clears the private marker."""
    pairs=[]
    for first,second in zip(blocks,blocks[1:]):
        if first.pop("_open_end",False) and second["type"]=="paragraph" and second["page_start"]==first["page_end"]:
            pairs.append((first,second))
    if blocks:
        blocks[-1].pop("_open_end",None)
    return pairs
