"""Restore horizontal colophon fields whose label glyphs use vertical writing mode."""

from statistics import median
import re


# Common publishing field labels serve as evidence that vertical glyph columns
# are meant to be read across. Vertical prose must retain its original order.
_LABELS = frozenset("印刷 开本 印张 字数 版次 印次 书号 定价 装订 发行 经销 出版 制版 编辑 主编 地址 社址 邮编 电话 传真 网址 书名".split())


def _label_rows(lines):
    singles = sorted((i for i, line in enumerate(lines)
                      if line["vertical"] and len(line["text"]) == 1
                      and "\u3400" <= line["text"] <= "\u9fff"),
                     key=lambda i: lines[i]["bbox"][1])
    rows = []
    for i in singles:
        line = lines[i]
        if not rows or line["bbox"][1] - lines[rows[-1][0]]["bbox"][1] > .4 * line["size"]:
            rows.append([])
        rows[-1].append(i)

    for row in rows:
        if len(row) != 2:
            continue
        a, b = sorted(row, key=lambda i: lines[i]["bbox"][0])
        first, second = lines[a], lines[b]
        spacing = (second["bbox"][0] - first["bbox"][0]) / first["size"]
        if (1 <= spacing <= 6 and abs(first["size"] - second["size"]) < .5
                and first["text"] + second["text"] in _LABELS):
            yield a, b


def _adjacent(lines, previous, current):
    first = lines[current[0]]
    step = first["bbox"][1] - lines[previous[0]]["bbox"][1]
    return (.85 * first["size"] < step < 3.5 * first["size"]
            and all(abs(lines[a]["bbox"][0] - lines[b]["bbox"][0]) < .5 * first["size"]
                    for a, b in zip(previous, current)))


def _row_values(lines, rows):
    values = []
    offsets = []
    for a, b in rows:
        first, last = lines[a], lines[b]
        size = first["size"]
        candidates = [i for i, line in enumerate(lines) if not line["vertical"]
                      and line["column"] is None and abs(line["size"] - size) < .25 * size
                      and 0 <= line["bbox"][0] - last["bbox"][2] <= 3.5 * size
                      and -.45 * size <= line["baseline"] - first["bbox"][1] <= 1.15 * size]
        if len(candidates) > 1:
            return None
        value = candidates[0] if candidates else None
        values.append(value)
        if value is not None:
            offsets.append(lines[value]["baseline"] - first["bbox"][1])

    if len(offsets) < 2 or len(set(i for i in values if i is not None)) != len(offsets):
        return None
    size = lines[rows[0][0]]["size"]
    margin = .5 * size
    starts = [lines[i]["bbox"][0] for i in values if i is not None]
    if (max(abs(v - median(offsets)) for v in offsets) > margin
            or max(starts) - min(starts) > margin):
        return None
    return values


def _field(parts):
    line = dict(parts[0])
    for key in ("md", "_math_head", "_math_tail"):
        line.pop(key, None)
    text = parts[0]["text"] + parts[1]["text"]
    if len(parts) == 3:
        text += "　" + parts[2]["text"]
    line.update(text=text, _raw=text, vertical=False, column=None,
                baseline=parts[-1]["baseline"] if len(parts) == 3 else parts[0]["bbox"][1],
                bbox=[f(p["bbox"][i] for p in parts) for i, f in enumerate((min, min, max, max))],
                fonts=list(dict.fromkeys(font for p in parts for font in p["fonts"])),
                sizes=sorted({s for p in parts for s in p["sizes"]}),
                _glyphs=[g for p in parts for g in p["_glyphs"]])
    return line


def align_colophon_fields(lines):
    """Return visually ordered rows when repeated two-glyph field labels align with values."""
    groups = []
    for row in _label_rows(lines):
        if not groups or not _adjacent(lines, groups[-1][-1], row):
            groups.append([])
        groups[-1].append(row)
    replacements = {}
    consumed = set()
    for rows in groups:
        if len({lines[a]["text"] + lines[b]["text"] for a, b in rows}) < 3:
            continue
        values = _row_values(lines, rows)
        if values is None:
            continue
        for (a, b), value in zip(rows, values):
            indices = [a, b] if value is None else [a, b, value]
            replacements[min(indices)] = _field([lines[i] for i in indices])
            consumed.update(indices)
    if not consumed:
        return lines
    return [replacements.get(i, line) for i, line in enumerate(lines)
            if i not in consumed or i in replacements]


_PUBLISHER = re.compile(r"^(?:出版发行|出版|发行|印刷|责任编辑|主编)")
_PART_TITLE = re.compile(r"^第[〇零一二三四五六七八九十百千\d]*(?:部分|篇|章|节)")


def _contains(box, x, y):
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def front_review(page, lines):
    """Locate mixed image/text fields and possibly obscured marginal title-page text."""
    number = page.number + 1
    issues = []
    fields = [line for line in lines if len(line["text"]) < 65 and
              _PUBLISHER.match(re.sub(r"\s+", "", line["text"]))]
    if fields:
        images = page.get_image_info()
        for line in fields:
            box = line["bbox"]
            size = line["size"]
            for image in images:
                x0, y0, x1, y1 = image["bbox"]
                if (size < x1-x0 < 12*size and .5*size < y1-y0 < 2.5*size
                        and _contains(box, (x0+x1)/2, (y0+y1)/2)
                        and box[0]+size < x0 and x1 < box[2]-size):
                    issues.append(dict(page=number, kind="inline_raster_text",
                                       bbox=[box[0], min(box[1], y0), box[2], max(box[3], y1)],
                                       detail="该字段的标签和值之间嵌有位图。对照整行补录图中文字。"))
                    break

    if not 2 <= len(lines) <= 8:
        return issues
    bounds = page.rect * page.derotation_matrix
    titles = [line for line in lines if _PART_TITLE.match(re.sub(r"\s+", "", line["text"]))
              and .2*bounds.height < line["baseline"] < .8*bounds.height]
    if not titles:
        return issues
    title_size = max(line["size"] for line in titles)
    marginal = [line for line in lines if len(line["text"]) <= 12 and line["size"] < .75*title_size
                and (line["baseline"] < .15*bounds.height or line["baseline"] > .85*bounds.height)]
    if not marginal or not hasattr(page, "get_bboxlog"):
        return issues
    paint = page.get_bboxlog()
    backgrounds = [i for i, (kind, box, *_) in enumerate(paint)
                   if kind == "fill-image" and box[2]-box[0] >= .9*bounds.width
                   and box[3]-box[1] >= .9*bounds.height]
    for line in marginal:
        centers = [((x0+x1)/2, (y0+y1)/2) for char, x0, y0, x1, y1 in line["_glyphs"] if char.strip()]
        for idx in reversed(backgrounds):
            background = paint[idx][1]
            if not all(_contains(background, x, y) for x, y in centers):
                continue
            before = [box for kind, box, *_ in paint[:idx] if kind in ("fill-text", "stroke-text")]
            after = [box for kind, box, *_ in paint[idx+1:] if kind in ("fill-text", "stroke-text")]
            if (centers and all(any(_contains(box, x, y) for box in before) for x, y in centers)
                    and not any(_contains(box, x, y) for x, y in centers for box in after)):
                issues.append(dict(page=number, kind="possibly_hidden_text", bbox=list(line["bbox"]),
                                   detail="页边文字先于整页位图绘制。查看此处原页，只有确实不可见时才从正文移除。"))
                break
    return issues
