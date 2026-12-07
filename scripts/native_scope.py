"""Conservative, page-based boundaries for the main text of a book."""
import re
import unicodedata
from functools import lru_cache
from typing import NamedTuple

import pymupdf


class Row(NamedTuple):
    text: str
    top: float
    bottom: float


def _key(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()


CONTENTS = {"目录", "目次", "contents", "tableofcontents"}
ORDINAL = r"[零〇一二三四五六七八九十百千万两\d]+"
BODY = re.compile(rf"^(?:第{ORDINAL}(?:章|部分|篇|卷)|绪章|绪论|导论|引言|序章|楔子|正文|附录|appendix\b|prologue\b|introduction\b|(?:chapter|part|book)\s+(?:\d+|[ivxlcdm]+|one|two)\b)", re.I)
PREFACE = re.compile(r"^(?:前言|序言|出版说明|编者的话|编者按|preface|foreword)(?:$|[\s:：—-])", re.I)
BACK = re.compile(r"^(?:参考文献|后记|跋|致谢|鸣谢|索引|后序|references|bibliography|afterword|acknowledg[e]?ments?|index)(?:$|[\s:：—-])", re.I)
COPYRIGHT = re.compile(r"图书在版编目|版权所有|版权页|allrightsreserved|copyright©|©\d{4}", re.I)
LEADER = re.compile(r"(?:[.．·…‥]\s*){2,}\s*(?:\d+|[ivxlcdm]+)\s*$", re.I)
PAGE_NUMBER = re.compile(r"\s(?:\d{1,4}|[ivxlcdm]{1,6})\s*$", re.I)


def _rows(page):
    # Join spans printed at one height, including spaced Chinese labels and
    # TOC page numbers which some producers put in separate text objects.
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    pieces = []
    for block in page.get_text("dict", flags=flags)["blocks"]:
        for line in block.get("lines", []):
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                x, top, _, bottom = line["bbox"]
                pieces.append(((top+bottom)/2, x, top, bottom, text))
    groups = []
    for part in sorted(pieces):
        if groups and abs(part[0]-groups[-1][0][0]) <= 2:
            groups[-1].append(part)
        else:
            groups.append([part])
    return [Row(" ".join(v[4] for v in sorted(group, key=lambda v: v[1])),
                min(v[2] for v in group), max(v[3] for v in group)) for group in groups]


def _body_title(text):
    return len(text)<110 and bool(BODY.match(text.strip()) or re.match(r"^第\s*部分\b", text.strip()))


def _prose(text):
    compact = _key(text)
    return (len(compact) >= 23 and bool(re.search(r"[。！？.!?,，；;]", text))
            or len(compact)>=7 and bool(re.search(r"[。！？]$", text)))


def _cover(rows, metadata):
    words = [r.text for r in rows]
    text = " ".join(words)
    if not words or len(words)>10 or len(_key(text))>180 or any(_prose(t) for t in words):
        return False
    title = _key(metadata.get("title") or "")
    author = _key(metadata.get("author") or "")
    if len(words)==1:
        return len(title)>=2 and title==_key(words[0])
    credit = re.compile(r"^(?:主编|编著|著者|作者)\s*[:：]?\s*\S|(?:出版社|出版集团|合著|编著|主编|著)$"
                        r"|^(?:by\s+|authors?\s*:\s*)\S|\b(?:publishing|press)$", re.I)
    # A report or form can share its metadata title with its first line.
    # Require the rest of the page to consist of attributable credits before
    # excluding it; leave any unrecognised fields and instructions in scope.
    return all((len(author)>=2 and _key(t)==author) or credit.search(t.strip())
               for t in words[1:])


def _back_cover(rows):
    if not rows or len(rows)>12 or any(_prose(r.text) for r in rows):
        return False
    text = _key(" ".join(r.text for r in rows))
    return (len(text)<210 and bool(re.search(r"isbn(?:-1[03])?:?(?:97[89])?[\d-]{9,18}[\dx]",text))
            and bool(re.search(r"定价|售价|出版社|price|publisher|press",text)))


def _content_rows(rows):
    return [row for row in rows if not re.fullmatch(r"[\d.\s–—-]+", row.text)]


def _linked_contents(pdf, number, leaders):
    """Corroborate unlabelled dot leaders with actual navigation or headings."""
    page = pdf[number-1]
    destinations = {link["page"] for link in page.get_links()
                    if link["kind"] == pymupdf.LINK_GOTO and link.get("page", -1) >= number
                    and any(row.top <= (link["from"].y0 + link["from"].y1)/2 <= row.bottom
                            for row in leaders)}
    if len(destinations)>=2:
        return True
    labels = {}
    for row in leaders:
        match = LEADER.search(row.text)
        title = _key(row.text[:match.start()])
        folio = re.search(r"\d+\s*$", match[0])
        if title and folio:
            labels[title] = int(folio[0])
    if len(labels)<2:
        return False
    # Printed numbering often restarts after preliminary pages. A second
    # title must land on its predicted page using the same numbering offset.
    @lru_cache(maxsize=64)
    def headings(n):
        return {_key(r.text) for r in _content_rows(_rows(pdf[n-1]))[:5]}

    first_title, first_folio = next(iter(labels.items()))
    candidates = {p for _, t, p in pdf.get_toc() if _key(t)==first_title and number<p<=len(pdf)}
    candidates.update(range(number+1, min(number+8, len(pdf))+1))
    if number<first_folio<=len(pdf):
        candidates.add(first_folio)
    for n in candidates:
        if first_title not in headings(n):
            continue
        for title, folio in labels.items():
            destination = n + folio - first_folio
            if n < destination <= len(pdf) and title in headings(destination):
                return True
    return False


def _toc(pdf, number, rows, continuing=False):
    """Return 'whole', 'mixed', or None plus a safe top crop on mixed pages."""
    rows = _content_rows(rows)
    named = next((i for i,r in enumerate(rows[:3]) if _key(r.text) in CONTENTS), None)
    if named is not None and any(_prose(r.text) or _body_title(r.text) for r in rows[:named]):
        return None, None
    leaders = [i for i,r in enumerate(rows) if LEADER.search(r.text)]
    if named is None and not continuing:
        if (len(leaders)<3 or any(_prose(r.text) for r in rows[:leaders[0]])
                or not _linked_contents(pdf, number, [rows[i] for i in leaders])):
            return None, None
    entries = [i for i,r in enumerate(rows) if i in leaders or (
        (named is not None or continuing) and PAGE_NUMBER.search(r.text) and len(r.text)<170
        and not _prose(r.text))]
    if not entries:
        return ("whole", None) if named is not None and len(rows)==1 else (None, None)
    if named is None and len(entries)<2 and not (continuing and leaders):
        return None, None
    last = entries[-1]
    # A heading repeated without a page number, or regular prose following the
    # final entry, can begin body text on this same page. Preserve ambiguous tails.
    after = rows[last+1:]
    if after:
        if any(_prose(r.text) or _body_title(r.text) for r in after):
            if all(not _prose(r.text) or LEADER.search(r.text) for r in rows[:last+1]):
                return "mixed", rows[last].bottom
            return "mixed", None
        return "mixed", None
    return "whole", None


def printed_toc(page, continuing=False):
    """Classify a potential printed contents page and locate any body below it."""
    return _toc(page.parent, page.number+1, _rows(page), continuing)


def body_clip_top(pdf, first):
    """Bottom y of an identifiable printed TOC prefix on the first body page."""
    continuing = first>1 and printed_toc(pdf[first-2])[0]=="whole"
    return printed_toc(pdf[first-1],continuing)[1]


def _front(pdf, rows):
    # Unlabelled sparse pages before a verified front section can be covers.
    # Dense unclassified text or the first body heading immediately stops this search.
    start = 1
    preface = False
    toc = False
    for n in range(1, len(pdf)+1):
        group = _content_rows(rows(n))
        contents, _ = _toc(pdf,n,group,toc)
        if contents=="mixed":
            return n
        if contents=="whole":
            start, preface, toc = n+1, False, True
            continue
        top = [r.text for r in group[:3]]
        if any(_body_title(t) and not _prose(t) for t in top):
            return n if (preface or toc or n==start) else start
        if any(PREFACE.match(t) for t in top):
            preface = True
            continue
        if n==1 and _cover(rows(n),pdf.metadata or {}):
            start=2
            continue
        catalogue = any("图书在版编目" in _key(t) for t in top)
        copyright_page = (any(COPYRIGHT.search(_key(t)) for t in top)
                          and not any(_key(r.text) in ("abstract","摘要") for r in group)
                          and (catalogue or not any(_prose(r.text) for r in group)))
        if copyright_page and not preface:
            start=n+1
            continue
        if toc and group:
            return n
        if preface:
            continue
        if sum(len(_key(r.text)) for r in group)>145 or any(_prose(r.text) for r in group):
            return start
        if not group and n==start and start!=1:
            # This can be an image-only chapter opener. Keep it until further
            # evidence, e.g. a later verified TOC, identifies it as preliminaries.
            return start
    return min(start, len(pdf)) if start<=len(pdf) else 1


def _back(pdf, rows, start):
    # The last explicitly bookmarked chapter or appendix protects intervening
    # chapter-local reference sections. Only trust bookmarks present on the page.
    outline = [(title, page) for _,title,page in pdf.get_toc() if start<=page<=len(pdf)]
    hits = {}
    for title, page in outline:
        if BACK.match(title.strip()):
            hits.setdefault(page, []).append(title)
    floor = start+1
    for title, page in reversed(outline):
        if _body_title(title) and not LEADER.search(title):
            glimpse = _key(" ".join(r.text for r in _content_rows(rows(page))[:5]))
            if _key(title) in glimpse:
                floor=max(floor, page+1)
                break

    # Walk the trailing pages backwards. A later substantive chapter or appendix
    # protects any earlier 'References' heading. Retain unverified boundaries.
    end = len(pdf)
    if end>start and _back_cover(_content_rows(rows(end))):
        end-=1
    for n in range(end,floor-1,-1):
        r = _content_rows(rows(n))
        if not r:
            continue
        for i, row in enumerate(r[:3]):
            text = row.text.strip()
            marker = BACK.match(text)
            # 'Index of refraction' and 'References in Python' can be chapter
            # titles. A descriptive suffix is accepted only for a labelled
            # afterword, with a matching outline entry or explicit punctuation.
            exact = marker and BACK.fullmatch(text)
            afterword = re.match(r"^(?:后记|跋|后序|afterword)(?:[\s:：—-])", text, re.I)
            titled = afterword and (any(_key(t)==_key(text) for t in hits.get(n,[]))
                                     or re.match(r"^(?:后记|跋|后序|afterword)\s*[:：—-]",text,re.I)
                                     or len(text)<=32 and not _prose(text))
            if exact or titled:
                preceding = r[:i]
                if not preceding or (all(x.bottom < pdf[n-1].rect.height*.12 and len(x.text)<65 and not _prose(x.text) for x in preceding)
                                     and row.top >= pdf[n-1].rect.height*.10):
                    # A bibliography at a chapter end may be followed by
                    # ordinary prose with no chapter number or bookmark.
                    if _key(text) in {"参考文献","references","bibliography"} and any(
                        not _reference_page(rows(page)) for page in range(n+1,end+1)
                    ):
                        continue
                    end=n-1
                    break
            if _body_title(text) and not _prose(text):
                return end
    return end


def _reference_page(rows):
    if not _content_rows(rows):
        return True
    text="\n".join(r.text for r in rows)
    return bool(re.search(r"(?:^|\n)\s*(?:[\[［]\s*\d{1,4}\s*[\]］]|\d{1,3}[.)]\s)"
                          r"|\bdoi\s*[:.]|doi\.org|\(\s*(?:19|20)\d{2}\s*\)",text,re.I))


def detect_body(pdf):
    """Return inclusive physical page numbers, keeping uncertain material."""
    if len(pdf)<=1:
        return 1, len(pdf)
    rows = lru_cache(maxsize=12)(lambda number: _rows(pdf[number-1]))
    first = _front(pdf, rows)
    return first, max(first, _back(pdf, rows, first))
