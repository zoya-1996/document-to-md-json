#!/usr/bin/env python3
"""Build a reviewable PDF or Word draft, then export checked blocks without reparsing."""
import argparse
import collections
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import pymupdf
from native_decisions import apply_edits, apply_inserts
from formula_evidence import FormulaEvidenceConflict, check_formula_changes
from native_delivery import deliver
from native_front import align_colophon_fields, front_review
from native_glyphs import GlyphRepair
from native_images import render_facsimile
from native_regions import extract_regions, merge_continued_tables
from native_review import detect_review, format_prose_equation, image_body_without_text, make_sheets, zoom_items
from native_scope import CONTENTS, body_clip_top, detect_body, printed_toc
from native_text import CHAPTER, LEADER, build_text_pages, extract_lines, open_sentences, squash
from native_views import block_in_body, in_body
from validate_bundle import Validator, atomic_json, atomic_zip, file_hash, full_markdown_errors


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def markdown_for(doc):
    return "\n\n".join(b["markdown"] for b in doc["blocks"]).rstrip("\n") + "\n"


def full_markdown(run, body):
    context = run/"markdown-context.json"
    if context.is_file():
        edges = read(context)
        prefix, suffix = edges["prefix"], edges["suffix"]
    else:
        # Earlier dual-view runs stored a combined working draft.
        if read(run/"run.json").get("full_retention") == "source":
            raise ValueError("全文 Markdown 的书前书后材料缺失，请重新生成首稿")
        scope = body["document"]["content_scope"]
        blocks = read(run/"output/document.full.json")["blocks"]
        outside = [b for b in blocks if not block_in_body(b, scope)]
        prefix = [b["markdown"] for b in outside if b["page_start"] <= scope["first_page"]]
        suffix = [b["markdown"] for b in outside if b["page_start"] > scope["last_page"]]
    middle = [b["markdown"] for b in body["blocks"]]
    return "\n\n".join([*prefix, *middle, *suffix]).rstrip("\n") + "\n"


def source_box(block, page):
    return next((s["bbox"] for s in block["source"] if s["page"] == page and "bbox" in s), None)


def in_region(box, regions):
    rect = pymupdf.Rect(box)
    return any((rect & pymupdf.Rect(region)).get_area() >= rect.get_area() * .85
               for region in regions) if rect.get_area() else False


def insert_regions(text, regions, page):
    # Keep the text engine's column order. Insert a region before the nearest
    # following text in its column, using the surrounding block as the anchor.
    ordered = list(text)
    for item in sorted(regions, key=lambda b: tuple(reversed(source_box(b, page)[:2]))):
        x0, top, x1, bottom = source_box(item, page)
        following = []
        for i, existing in enumerate(ordered):
            box = source_box(existing, page)
            if box and box[1] >= bottom - 1:
                overlap = min(x1, box[2]) - max(x0, box[0])
                following.append((overlap <= 0, box[1], i))
        index = min(following)[2] if following else len(ordered)
        ordered.insert(index, item)
    return ordered


def assemble_body(pages, exclusions, regions, scope):
    """Reconstruct the chapter text with the original physical page numbers."""
    first, last = scope["first_page"], scope["last_page"]
    body = pages[first-1:last]
    text, marks = build_text_pages(body, exclusions)
    issues = [i for i in marks if not (i["kind"] == "empty_text" and pages[i["page"]-1]["blank"])]
    records = [{"page": pg["page"], "width_pt": pg["width"], "height_pt": pg["height"],
                "rotation_degrees": pg["rotation"], "blank": pg["blank"], "block_ids": [],
                "text_coverage": pg.get("text_coverage", {}),
                **({"excluded":True} if pg.get("excluded") else {})} for pg in pages]
    ordered = []
    for pg in body:
        n = pg["page"]
        ordered.extend(insert_regions(text[n], regions[n], n))
    return merge_continued_tables(ordered), records, issues


def check_structure(doc, md, root):
    validator = Validator(doc, md, root)
    validator.run()
    if validator.errors:
        raise ValueError("交付结构校验失败：" + "; ".join(validator.errors[:5]))
    return validator


def write_text(path, text):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        f.write(text)
    os.replace(f.name, path)


def review_item(page, kind, bbox, detail):
    return {"page": page, "kind": kind, "bbox": list(bbox), "detail": detail}


def drawing_panels(item):
    # The location of an anchor paragraph alone cannot establish where an image was painted.
    for occurrence in item.get("occurrences", []):
        if occurrence.get("page") and occurrence.get("bbox"):
            yield {"id":f"{item['id']}.{occurrence['drawing_index']}", "kind":"word_drawing",
                   "page":occurrence["page"], "bbox":occurrence["bbox"]}


def review_sheets(pdf, issues, run):
    panels = [i for i in issues if i.get("page") is not None and i["kind"] != "ocr"]
    drawings = []
    for item in issues:
        if item.get("occurrences"):
            copies = list(drawing_panels(item))
            drawings.append((item, copies))
            panels.extend(copies)
    paths = make_sheets(pdf, panels, run)
    for item, copies in drawings:
        for copy in copies:
            index = int(copy["id"].split(".")[-1])
            occurrence = next(o for o in item["occurrences"] if o["drawing_index"] == index)
            occurrence["sheet"] = copy["sheet"]
        if copies and len(copies) == len(item["occurrences"]):
            item["required_sheets"] = sorted({c["sheet"] for c in copies})
    return paths


def preserve_source(page, bounds, bundle, assets, textpage=None, prefix=False):
    """Copy native text and preserve painted graphics without interpreting either."""
    number = page.number + 1
    blocks = []
    flags = pymupdf.TEXTFLAGS_BLOCKS & ~pymupdf.TEXT_PRESERVE_IMAGES
    for entry in page.get_text("blocks", flags=flags, clip=bounds, textpage=textpage):
        box = pymupdf.Rect(entry[:4]) & bounds
        value = entry[4]
        if entry[6] == 0 and value and not box.is_empty:
            blocks.append({"type":"source_text", "text":value, "markdown":value.rstrip("\n"),
                           "page_start":number, "page_end":number,
                           "source":[{"page":number, "bbox":list(box)}]})
    if hasattr(page, "get_bboxlog"):
        paints = {"fill-image", "fill-path", "stroke-path", "fill-shade"}
        if not blocks:
            paints.update(("fill-text", "stroke-text"))
        graphics = any(kind in paints and pymupdf.Rect(box).intersects(bounds)
                       for kind, box, *_ in page.get_bboxlog())
    else:
        graphics = (any(pymupdf.Rect(im["bbox"]).intersects(bounds) for im in page.get_image_info())
                    or any((pymupdf.Rect(d["rect"]) + (-.1,-.1,.1,.1)).intersects(bounds)
                           for d in page.get_drawings()))
    if not graphics and not any(a.rect.intersects(bounds) for a in page.annots() or ()) and not any(
            w.rect.intersects(bounds) for w in page.widgets() or ()):
        return blocks
    key = f"p{number:04d}_prefix" if prefix else f"p{number:04d}_facsimile"
    relative = f"images/{key}.png" if prefix else f"images/source/{key}.png"
    (bundle/relative).parent.mkdir(parents=True, exist_ok=True)
    pix = render_facsimile(page, bounds)
    if not pix.width or not pix.height:
        return blocks
    pix.save(bundle/relative)
    asset = {"asset_id":key, "path":relative, "kind":"page_facsimile", "page":number,
             "bbox":list(bounds), "width_px":pix.width, "height_px":pix.height}
    block = {"type":"image", "asset_id":key, "path":relative, "text":"",
             "markdown":f"![第 {number} 页原貌]({relative})", "page_start":number, "page_end":number,
             "source":[{"page":number,"bbox":list(bounds)}]}
    assets.append(asset)
    blocks.append(block)
    return blocks


def group_code_review(issues, by_id):
    """Retain each candidate line, checking it in the surrounding code on its source page."""
    groups, result = {}, []
    for item in issues:
        ids = item.get("block_ids", [])
        if item.get("candidate") != "relation" or len(ids) != 1 or by_id[ids[0]]["type"] != "code":
            result.append(item)
            continue
        block = by_id[ids[0]]
        page, line = item["page"], pymupdf.Rect(item["bbox"])
        # Review boxes are rounded to hundredths of a point; text bounds use thousandths.
        if not any(s["page"] == page and s.get("bbox")
                   and (pymupdf.Rect(s["bbox"]) + (-.01, -.01, .01, .01)).contains(line)
                   for s in block["source"]):
            result.append(item)
            continue
        key = (page, block["id"])
        if key not in groups:
            group = review_item(page, "code", line, "对照原图核对代码中的表达式、运算符和缩进")
            group.update(block_ids=ids, extract=item["extract"], line_boxes=[])
            if "body_top_pt" in item:
                group["body_top_pt"] = item["body_top_pt"]
            result.append(group)
            groups[key] = group
        group = groups[key]
        group["line_boxes"].append(item["bbox"])
        group["bbox"] = list(pymupdf.Rect(group["bbox"]) | line)
    return result


def group_formula_review(issues):
    """Show every formula of one paragraph on a page in a single source crop."""
    groups, result = {}, []
    for item in issues:
        ids = item.get("block_ids", [])
        if (item["kind"] != "formula" or item.get("suggested_latex") or item.get("candidate")
                or len(ids) != 1 or not item.get("bbox")):
            result.append(item)
            continue
        key = (item["page"], ids[0], item.get("detail"))
        if key in groups:
            first = groups[key]
            first["bbox"] = list(pymupdf.Rect(first["bbox"]) | pymupdf.Rect(item["bbox"]))
            if item.get("source_text"):
                first["source_text"] = (first.get("source_text", "") + "\n" + item["source_text"]).lstrip()
        else:
            groups[key] = item
            result.append(item)
    return result


def native_sparse_page(page, record, blocks):
    """Close a Word sparse-text warning only when native paragraphs explain all ink."""
    if not blocks or any(not b.get("word_paragraph") for b in blocks):
        return False
    tally = record.get("text_coverage", {})
    if not tally.get("body") or tally["body"] != tally.get("source"):
        return False
    if not hasattr(page, "get_bboxlog") or any(kind != "fill-text" for kind, *_ in page.get_bboxlog()):
        return False
    if page.first_annot or page.first_widget:
        return False
    # A matched paragraph may span pages. The page's own text must occur in
    # sequence within the matched paragraphs, retaining punctuation and case.
    raw = "".join(page.get_text("text").split())
    matched = "".join("".join(b["text"].split()) for b in blocks)
    return bool(raw) and raw in matched


CLOSEUP_KINDS = {"text_encoding", "numeric_paragraph"}


def needs_sample(issues):
    return not issues or any(item["kind"] in {"ocr", "raster_body"} for item in issues)


def finish_command(run):
    launcher = Path(__file__).resolve().parent / "run_native.sh"
    return f'sh "{launcher}" finish "{run}" --decisions - --deliver . --zip'


def zoom_command(run, source, ids):
    launcher = Path(__file__).resolve().parent / "run_native.sh"
    return f'sh "{launcher}" zoom "{run}" "{source}" --items {",".join(ids)}'


def review_brief(run, body, issues, checks=None, joins=(), sheets=(), source=None):
    counts = collections.Counter(b["type"] for b in body["blocks"])
    coverage = collections.Counter()
    for page in body["pages"]:
        coverage.update(page["text_coverage"])
    scope = body["document"]["content_scope"]
    basis = "Word 本次渲染" if body["document"].get("pagination") == "rendered_word" else "原 PDF"
    by_id = {b["id"]: b for b in body["blocks"]}
    individual = [i["id"] for i in issues if i["kind"] in {"raster_body", "ocr"}]
    lines = ["# 复核单：按下面三步一次完成",
             f'{basis}共 {len(body["pages"])} 页，全文 JSON 原样留存，正文取物理页 {scope["first_page"]}–{scope["last_page"]}。'
             + "仅复核正文：" + " / ".join(f"{k} {v}" for k, v in counts.items()),
             "",
             "## 脚本已完成，无需重复",
             "下列检查已由首稿脚本完成并记录。不要为此另写脚本扫描 document.json，不要自行渲染整页，不要阅读技能源码。",
             "- 字形归属 " + " / ".join(f"{k} {v}" for k, v in coverage.items())
             + "：每个字形都已归入正文、页眉页脚或图表区域。"]
    lines.extend("- " + note for note in (checks or []))
    lines.append("- 正文 JSON 与 Markdown 逐块一致，finish 会再次做结构校验并报告结果。")
    lines.extend(["", "## 你要做的",
                  f"1. 查看联系表，共 {len(sheets)} 张（在同一次回复里并行读取）："
                  + "、".join(str(s) for s in sheets) if sheets else "1. 本次没有需要看图的项。",
                  "2. 逐项对照下方摘录与图中原文。formula 项的摘录已是脚本转写的 LaTeX，核对字母、上下标和运算符；"
                  "形近变量优先对照原文字层，只有原图明确支持时才改写。"
                  "table 核对行列；image 核对蓝框裁边。整张无误记入 verified_sheets，有误的写入 edits。"
                  "裁图只覆盖该项的坐标范围，边缘被裁掉的相邻文字不算差异；较长的摘录中间以 … 省略，"
                  "修订时不要把摘录当作全文。无编码字形、只含数字的段落或图中看不清的项，先 zoom 放大并用 show 看相邻正文。",
                  "3. 运行一次 finish（见文末命令）。返回 reviewed 即完成，直接交付，不再复查输出。"])
    unread = [i for i in issues if i["kind"] in {"raster_body", "ocr"}]
    if unread:
        ids = [i["id"] for i in unread]
        lines.extend(["", f"## 需要模型识别（{len(unread)} 项，文字层里没有这些内容）",
                      "、".join(f'{i["id"]}（p{i["page"]}{" 整页" if i["kind"] == "ocr" else " 局部"}）' for i in unread[:60])
                      + (" 等" if len(unread) > 60 else ""),
                      "1. 用 zoom 取得原图，一次最多十项，再读取返回的图片：",
                      "```sh", zoom_command(run, source or "$INPUT", ids[:10]), "```",
                      "2. 按阅读顺序转写图中确有的文字，写进提交 JSON 的 inserts，每项一条。忽略页眉、页脚和页码，"
                      "自然段内不保留换行，看不清的字写 □，不改写、不补全：",
                      '   {"item":"' + ids[0] + '","blocks":[{"type":"heading","level":2,"text":"…"},{"type":"paragraph","text":"…"},'
                      '{"type":"list_item","text":"…"},{"type":"table","rows":[["表头","表头"],["值","值"]]},{"type":"formula","latex":"…"}]}',
                      '   本页开头一段若是上一页未完段落的续文，给该块加 "continued": true，脚本会把它接到上一段后面。',
                      '3. 图文混排在 blocks 中按阅读顺序加入 {"type":"image","normalized_bbox":[左,上,右,下]}，'
                      '范围为本次 zoom 图内的 0 到 1。拿不准图框时省略坐标，保留该区域原貌；'
                      '确认全是已转写的文字、表格或公式时在该项上写 "visual_content":"text_only"。',
                      '4. 只有一幅图时写 {"item":"' + ids[0] + '","picture":true}；'
                      "局部项确认只是装饰底图时把项 ID 写进 verified。补录过的项自动视为已确认。",
                      "有多处识别项时，用 zoom 批量取图，在当前对话中按项转写。"])
    proof = body["processing"].get("word_paragraphs")
    if proof:
        lines.append(f"Word 原生段落已逐字对齐 {proof['matched_paragraphs']} 段（匹配时忽略排版空白）。"
                     "源段号已写入正文块的 word_paragraph。按下列项核对余下问题，用 show 按页查询；"
                     "仅在发现新的错漏时，扩大到相应段落。")
    if body["blocks"]:
        lines.append("")
        lines.append("正文首块：" + body["blocks"][0]["markdown"][:120])
        lines.append("正文末块：" + body["blocks"][-1]["markdown"][-120:])
    if joins:
        lines.extend(["", "## 疑似句中断段（只读文字判断，无需看图）",
                      "上一块最后一行排满且未结句，下一块另起一段。下面只摘录断点两侧的几个字。"
                      "确属同一句被硬回车断开时，把该行末尾的 join 原样放进 edits，脚本会续接两块的完整原文；"
                      "本来就是两段则不处理。不要用 blocks 加 text 重抄，摘录不是全文。"])
        for a, b in joins:
            lines.append(f'…{by_id[a]["text"][-24:]} ⏎ {by_id[b]["text"][:24]}…　→　'
                         + json.dumps({"join": [a, b]}, ensure_ascii=False))
    shown = {}
    for item in issues:
        if item.get("page") is None:
            lines.append(f'\n{item["id"]} · {item["detail"]}')
            for value in (item.get("drawing_text"), " / ".join(item.get("alt_text", []))):
                if value:
                    lines.append("原对象文字 " + value[:240])
            for media in item.get("media", []):
                if media.get("preview"):
                    lines.append("底图 " + media["preview"])
            for o in item.get("occurrences", []):
                if o.get("sheet"):
                    lines.append(f'绘图 {o["drawing_index"]} · p{o["page"]} · 图 {o["sheet"]}')
                else:
                    anchor = f' · 段落见 p{o["anchor_page"]}' if o.get("anchor_page") else ""
                    lines.append(f'绘图 {o["drawing_index"]} · 原 Word 正文结构位置 {o["body_index"]}{anchor} · {o.get("anchor_text", "")}')
    sheet_ids = {i["sheet"] for i in issues if "sheet" in i}
    sheet_ids.update(o["sheet"] for i in issues for o in i.get("occurrences", []) if "sheet" in o)
    for sheet in sorted(sheet_ids):
        lines.append(f"\n## review/sheet-{sheet:03}.png")
        for i in sorted((i for i in issues if i.get("sheet") == sheet), key=lambda i: (i["page"], i["id"])):
            lines.append(f'\n{i["id"]} · p{i["page"]} · {i["kind"]} · {i.get("detail", "")}')
            if i.get("suggested_latex") and i.get("source_text"):
                lines.append("原文字层 " + i["source_text"][:250])
            for key in i.get("block_ids", []):
                if key in shown:
                    lines.append(f"{key}（见 {shown[key]}）")
                    continue
                b = by_id[key]
                snippet = b["markdown"]
                if b["type"] == "table":
                    snippet = "\n".join(" | ".join("↳" if x is None else x for x in row) for row in b["rows"])
                elif len(snippet) > 650 and i["kind"] not in {"formula", "code"}:
                    snippet = snippet[:420] + " … " + snippet[-180:]
                if snippet == b["markdown"] or b["type"] == "table":
                    shown[key] = i["id"]
                native_ref = f'（Word 段 {b["word_paragraph"]}）' if b.get("word_paragraph") else ""
                lines.append(f'{key}{native_ref} {snippet}')
    closeups = [i["id"] for i in issues if i["kind"] in CLOSEUP_KINDS]
    if closeups:
        lines.extend(["", "## 需要放大并单项确认",
                      "看过原图、核对前后正文后，将能确认的项 ID 单独填入 verified。",
                      zoom_command(run, source or "$INPUT", closeups)])
    if needs_sample(issues):
        lines.extend(["", "## 交付前正文抽检",
                      "运行 sample RUN INPUT；有识别或修订时同时传 --decisions 文件或 -。",
                      "打开每个样本原图逐一对照，提交时将 sample_id 和 verified_samples 加入同一份复核单。"])
    verified = sorted(sheet_ids)
    lines.extend(["", "## 提交",
                  "全部核对后运行（verified_sheets 填实际看过且无误的图号，edits 填修订；没有修订就留空数组）：",
                  "```sh", finish_command(run) + " <<'JSON'",
                  json.dumps({"run_id": run.name, "verified_sheets": verified, "verified": [],
                              **({"inserts": []} if unread else {}), "edits": []}, ensure_ascii=False),
                  "JSON", "```"])
    write_text(run / "review.md", "\n".join(lines) + "\n")


def show_pages(run, selection, view=None):
    report = read(run/"run.json")
    if view is None:
        view = "full" if "markdown_scope" in report and "full_retention" not in report else "body"
    if view == "full" and "markdown_scope" not in report:
        raise ValueError("旧首稿只有一个视图；请从原文件重新生成全文留存")
    doc = read(run/"output"/("document.full.json" if view == "full" else "document.json"))
    numbers = set()
    for entry in selection.split(","):
        lo, split, hi = entry.partition("-")
        start, end = int(lo), int(hi) if split else int(lo)
        if not 1 <= start <= end <= doc["document"]["page_count"]:
            raise ValueError("页码超出范围")
        numbers.update(range(start, end+1))
    return [{"id": b["id"], "type": b["type"], "pages": [b["page_start"], b["page_end"]],
             **({"word_paragraph": b["word_paragraph"]} if "word_paragraph" in b else {}),
             "markdown": b["markdown"]} for b in doc["blocks"] if any(s["page"] in numbers for s in b["source"])]


def draft(pdf_path, work, scope="body", selection=None):
    started = time.monotonic()
    if not pdf_path.is_file():
        raise ValueError("找不到输入文件")
    work.mkdir(parents=True, exist_ok=True)
    # Isolated runs avoid mixing assets or a partial draft with earlier outputs.
    run = Path(tempfile.mkdtemp(prefix="pdf-run-", dir=work)).resolve()
    source = pdf_path
    word = source.suffix.lower() in {".docx", ".doc"}
    if word:
        from native_word import render_word
        word_hash = file_hash(source)
        pdf_path = run / "word-render.pdf"
        legacy_structure = run/"word-structure.docx" if source.suffix.lower() == ".doc" else None
        render_word(source, pdf_path, legacy_structure)
        structure = legacy_structure or source
    extraction_start = time.monotonic() if word else started
    bundle = run / "output"
    bundle.mkdir()
    pages, exclusions, region_blocks, assets, issues = [], {}, {}, [], []
    raw_pages, raw_blocks, raw_assets, markdown_assets = [], [], [], []
    with pymupdf.open(pdf_path) as pdf:
        if not pdf.is_pdf or pdf.needs_pass or not len(pdf):
            raise ValueError("需要可读取、已解锁且包含页面的 PDF")
        if selection:
            low, sep, high = selection.partition("-")
            first, last = int(low), int(high) if sep else int(low)
            if not 1 <= first <= last <= len(pdf):
                raise ValueError("指定范围超出源 PDF 物理页数")
        else:
            first, last = detect_body(pdf)
        clip_top = body_clip_top(pdf, first) if not selection else None
        content_scope = {"mode": "pages" if selection else "body", "first_page": first, "last_page": last}
        if clip_top:
            content_scope["first_page_body_top_pt"] = clip_top
        bookmarks = collections.defaultdict(list)
        for level, title, number in pdf.get_toc():
            bookmarks[number].append({"level": level, "title": title})
        continuing_toc = False
        glyphs = GlyphRepair(pdf)
        for number, page in enumerate(pdf, 1):
            bounds = page.rect * page.derotation_matrix
            textpage = page.get_textpage(clip=bounds, flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
            original = preserve_source(page, bounds, bundle, raw_assets, textpage)
            for b in original:
                b["id"] = f"s{len(raw_blocks)+1:06d}"
                raw_blocks.append(b)
            raw_pages.append({"page":number, "width_pt":bounds.width, "height_pt":bounds.height,
                              "rotation_degrees":page.rotation, "blank":not original,
                              "block_ids":[b["id"] for b in original]})
            pg = {"page":number, "width":bounds.width, "height":bounds.height, "rotation":page.rotation}
            pages.append(pg)
            if number < first or number > last:
                pg.update(retained=original, excluded=True, blank=None)
                continue
            top = clip_top if number == first else None
            clip = None
            if top is not None:
                # The full Markdown keeps whatever precedes the body on its first page.
                prefix = pymupdf.Rect(bounds.x0, bounds.y0, bounds.x1, top)
                pg["front"] = preserve_source(page, prefix, bundle, markdown_assets, prefix=True)
                if word:
                    pg["retained"] = [b for b in original if source_box(b, number)[3] <= top + .001]
                clip = pymupdf.Rect(bounds.x0, top, bounds.x1, bounds.y1)
            body_bounds = clip if clip is not None else bounds
            fixes = glyphs.page_fixes(page)
            lines = align_colophon_fields(extract_lines(page, clip, textpage if clip is None else None,
                                                        word=word, fixes=fixes))
            toc_status, toc_end = None, None
            if clip is None and (continuing_toc or any(squash(line["text"]) in CONTENTS for line in lines[:4])
                                 or sum(bool(LEADER.search(line["text"])) for line in lines) >= 3):
                toc_status, toc_end = printed_toc(page, continuing_toc)
            continuing_toc = toc_status == "whole"
            blocks, images, skip, page_issues = extract_regions(page, lines, bundle, clip)
            page_issues.extend(front_review(page, lines))
            if not any(item["kind"] == "scan_or_image_backed_title" for item in page_issues):
                page_issues.extend(item for item in image_body_without_text(page, lines, top)
                                   if not in_region(item["bbox"], skip))
            assets.extend(images)
            issues.extend(page_issues)
            for issue in detect_review(page, lines, clip, word=word, fixes=fixes):
                if issue.get("bbox") and in_region(issue["bbox"], skip):
                    # A standalone raster equation can also be detected as an
                    # uncaptioned image. Keep it in the formula review queue.
                    area = pymupdf.Rect(issue["bbox"]).get_area()
                    same_image = any(b["type"] == "image" and not b.get("caption")
                                     and in_region(issue["bbox"], [source_box(b, number)])
                                     and area >= .8 * pymupdf.Rect(source_box(b, number)).get_area()
                                     for b in blocks)
                    if not same_image or issue.get("suggested_latex"):
                        continue
                issues.append(issue)
                if issue.get("suggested_latex") and issue.get("display") == "block":
                    bbox = issue["bbox"]
                    latex = issue["suggested_latex"]
                    blocks.append({"type": "formula", "text": latex, "latex": latex, "display": "block",
                                   "markdown": "$$\n" + latex + "\n$$", "page_start": number,
                                   "page_end": number, "source": [{"page": number, "bbox": bbox}]})
                    skip.append(bbox)
            visible_blank = False
            if not lines:
                pix = page.get_pixmap(matrix=pymupdf.Matrix(.45, .45), clip=body_bounds * page.rotation_matrix,
                                      colorspace=pymupdf.csGRAY)
                visible_blank = min(pix.samples, default=255) >= 254
                if not visible_blank and not blocks:
                    issues.append(review_item(number, "ocr", body_bounds, "正文区域有内容但没有可用文字，需 OCR"))
            elif (sum(len(line["text"].strip()) for line in lines) < 65
                  and any(pymupdf.Rect(im["bbox"]).intersects(body_bounds) for im in page.get_image_info())
                  and not any(j.get("kind") == "scan_or_image_backed_title" for j in page_issues)):
                issues.append(review_item(number, "sparse_text", body_bounds, "正文文字稀少且有图像，复核篇扉或扫描内容"))
            pg.update(blank=visible_blank, bookmarks=bookmarks[number], printed_toc=continuing_toc,
                      toc_end=toc_end, lines=lines)
            exclusions[number] = skip
            region_blocks[number] = blocks
        if word:
            from word_structure import crosscheck_docx
            located, unlocated = crosscheck_docx(structure, pdf, pages, region_blocks, exclusions, assets, bundle, clip_top)
            issues.extend(located)
            issues.extend({"kind":"word_structure", "page":None,
                           **(note if isinstance(note, dict) else {"detail":note})} for note in unlocated)
        extracted_at = time.monotonic()
        blocks, page_records, text_issues = assemble_body(pages, exclusions, region_blocks, content_scope)
        issues.extend(text_issues)
        open_pairs = open_sentences(blocks)
        if word:
            open_pairs = []  # native Word paragraphs already settle these boundaries
        if word:
            from word_paragraphs import restore_paragraphs
            blocks, word_stats, word_issues = restore_paragraphs(structure, pdf, pages, blocks, content_scope)
            issues.extend(word_issues)
        part_pages = {i["page"] for i in issues if i["kind"] == "scan_or_image_backed_title"}
        for block in blocks:
            if block["type"] == "heading" and block["page_start"] in part_pages:
                prefix = CHAPTER.match(block["text"])
                if prefix and prefix[2] in {"部分", "篇"}:
                    block.update(level=1, markdown="# " + block["text"])
        per_page = collections.defaultdict(list)
        for block in blocks:
            # A glyph box on the last line can reach past the page edge by a
            # fraction of a point. A location is reported within its page.
            for src in block["source"]:
                if "bbox" in src:
                    record = page_records[src["page"]-1]
                    x0, y0, x1, y1 = src["bbox"]
                    inside = [max(0, x0), max(0, y0), min(x1, record["width_pt"]), min(y1, record["height_pt"])]
                    if inside != [x0, y0, x1, y1] and inside[2] > inside[0] and inside[3] > inside[1]:
                        src["bbox"] = inside
        numeric_count = 0
        for ordinal, block in enumerate(blocks, 1):
            block["id"] = f"b{ordinal:06d}"
            for p in sorted({s["page"] for s in block["source"]}):
                page_records[p-1]["block_ids"].append(block["id"])
                if in_body(p, source_box(block, p), content_scope):
                    per_page[p].append(block)
            if (numeric_count < 12 and block["type"] == "paragraph" and
                    re.fullmatch(r"\s*(?:第\s*)?\d+(?:\s*页)?\s*", block["text"])):
                page = block["page_start"]
                box = source_box(block, page)
                if box:
                    issues.append(review_item(page, "numeric_paragraph", box,
                                              "放大并对照前后正文，核对孤立数字的归属。"))
                    numeric_count += 1
            if block["type"] == "table":
                block["logical_table_id"] = "table_" + block["id"]
                if block["page_end"] > block["page_start"]:
                    block["continues_on_pages"] = sorted({s["page"] for s in block["source"] if s["page"] > block["page_start"]})
            if block["type"] in {"table","image"}:
                for s in block["source"]:
                    if in_body(s["page"], s["bbox"], content_scope):
                        issues.append(review_item(s["page"], block["type"], s["bbox"],
                                                  "核对裁边与图题" if block["type"] == "image" else "核对各行列、跨度和续表"))
        if word:
            resolved = {i["page"] for i in issues if i["kind"] == "sparse_page"
                        and native_sparse_page(pdf[i["page"]-1], page_records[i["page"]-1], per_page[i["page"]])}
            issues = [i for i in issues if i["kind"] != "sparse_page" or i["page"] not in resolved]
            word_stats["resolved_sparse_pages"] = len(resolved)
        for pg in page_records[first-1:last]:
            if not pg["blank"] and not per_page[pg["page"]] and not any(i["page"]==pg["page"] for i in issues):
                issues.append(review_item(pg["page"], "empty_output",
                                          [0,0,pg["width_pt"],pg["height_pt"]], "有内容的源页无输出"))
        body_pages = [pg for pg in pages[first-1:last] if len(pg["lines"]) >= 12]
        if body_pages:
            sample = body_pages[len(body_pages)//2]
            if not any(i["page"] == sample["page"] and i["kind"] == "layout" for i in issues):
                issues.append(review_item(sample["page"], "layout", [0,0,sample["width"],sample["height"]],
                                          "抽查正文顺序、段落与标题"))
        if clip_top is not None:
            mixed_body = pymupdf.Rect(0, clip_top, pages[first-1]["width"], pages[first-1]["height"])
            scoped = []
            for item in issues:
                if item["page"] == first:
                    box = pymupdf.Rect(item["bbox"]) & mixed_body
                    if box.is_empty:
                        continue
                    item.update(bbox=list(box), body_top_pt=clip_top)
                scoped.append(item)
            issues = scoped
        list_symbols = set()
        for item in issues:
            if item.get("bbox"):
                rect = pymupdf.Rect(item["bbox"])
                implicated = [b for b in per_page[item["page"]]
                              if any(s["page"] == item["page"] and s.get("bbox")
                                     and not (pymupdf.Rect(s["bbox"]) & rect).is_empty for s in b["source"])]
                item["block_ids"] = [b["id"] for b in implicated]
                if (item.get("candidate") == "word_list_symbol" and len(implicated) == 1
                        and implicated[0].get("word_list_marker") == "\uf0b7"
                        and implicated[0]["page_start"] == item["page"]):
                    box = source_box(implicated[0], item["page"])
                    if abs(box[0] - rect.x0) < 1 and abs(box[1] - rect.y0) < rect.height:
                        list_symbols.add(id(item))
                if (item["kind"] == "formula" and item.get("detail") == "Inspect inline equation embedded in prose."
                        and len(implicated) == 1 and implicated[0]["type"] == "paragraph"):
                    format_prose_equation(implicated[0])
                item["extract"] = "\n".join(b["markdown"] for b in implicated)[:1400]
        if list_symbols:
            issues = [i for i in issues if id(i) not in list_symbols]
        # A page without a usable text layer needs one thing: recognition.
        unread = {i["page"] for i in issues if i["kind"] == "ocr"}
        issues = [i for i in issues if i.get("page") not in unread
                  or i["kind"] not in {"scan_or_image_backed_title", "empty_text", "sparse_text"}]
        issues = group_code_review(issues, {b["id"]: b for b in blocks})
        issues = group_formula_review(issues)
        for i, item in enumerate(issues, 1):
            item["id"] = f"r{i:04d}"
        joins = [[a["id"], b["id"]] for a, b in open_pairs if "id" in a and "id" in b]
        sheets = review_sheets(pdf, issues, run)
        title = (pdf.metadata or {}).get("title") or source.stem
        checks = []
        repaired = glyphs.summary()
        if repaired and repaired["repaired_glyphs"]:
            checks.append(f'字体码表还原：{"、".join(repaired["fonts"])} 的 ToUnicode 缺失或被截断，'
                          f'已按内嵌字体自身的 cmap 还原 {repaired["repaired_glyphs"]} 个字形'
                          + (f'；另有 {repaired["unresolved_glyphs"]} 个无法还原，已标为 \ufffd 并列入 text_encoding 项。'
                             if repaired["unresolved_glyphs"] else "，无未决字形。"))
        elif repaired:
            checks.append(f'文本层有 {repaired["unresolved_glyphs"]} 个字形没有可用编码，内嵌字体也无法确定其字符，'
                          "已标为 \ufffd 并列入 text_encoding 项，需对照原图补字。")
        inline = sum(1 for b in blocks if b["type"] != "formula" and "$" in b["markdown"] and b["markdown"] != b["text"])
        display = sum(1 for b in blocks if b["type"] == "formula")
        if inline or display:
            checks.append(f"公式：{inline} 个块内的数学字体片段已按字号和基线转为行内 LaTeX，"
                          f"{display} 个独立公式已转为公式块，均列在 formula 项里供对照。")
        scanned = sorted({i["page"] for i in issues if i["kind"] == "ocr"})
        regions = sorted({i["page"] for i in issues if i["kind"] == "raster_body"})
        printed = [pg for pg in page_records[first-1:last] if not pg["blank"]]
        profile = {"kind": "text" if not scanned and not regions
                           else "scanned" if len(scanned) >= .8 * max(1, len(printed)) else "mixed",
                   "body_pages": last - first + 1, "text_layer_pages": len(printed) - len(scanned),
                   "recognition_pages": scanned, "recognition_regions": regions}
        if profile["kind"] == "text":
            checks.insert(0, f"方案：正文 {len(printed)} 页都有可用文字层，全部由脚本直读，不需要模型识别文字。")
        else:
            some = "、".join(f"p{n}" for n in (scanned + [n for n in regions if n not in scanned])[:30])
            checks.insert(0, f"方案：正文 {len(printed)} 页中 {profile['text_layer_pages']} 页有文字层，由脚本直读；"
                             f"{len(scanned)} 页整页没有可用文字、{len(regions)} 页有图片里的正文区域（{some}"
                             f"{' 等' if len(scanned) + len(regions) > 30 else ''}），这些需要模型看图识别，"
                             "见复核单“需要模型识别”一节。")
        spanning = sum(1 for b in blocks if b["type"] in {"paragraph", "list_item", "reference"} and b["page_end"] > b["page_start"])
        checks.append(f"段落：跨页续接 {spanning} 处；列表悬挂缩进续行、带公式的行距变化已并入所属段落；"
                      "重复页眉页脚已剔除。")
    source_hash = file_hash(source)
    if word and word_hash != source_hash:
        raise ValueError("Word 原文件在渲染过程中发生了变化，请用保存好的版本重新运行")
    origin = {"title":title, "source_filename":source.name, "source_sha256":source_hash,
              "page_count":len(pages), "coordinate_system":"unrotated PDF points, top-left origin"}
    method = "PyMuPDF native text and geometry"
    if word:
        origin.update(source_format=source.suffix[1:].lower(), pagination="rendered_word",
                      render_sha256=file_hash(pdf_path))
        method = "Word OOXML paragraph alignment, LibreOffice local PDF export and " + method
    full = {"schema_version":"1.0.0",
            "document":{**origin, "content_scope":{"mode":"full","first_page":1,"last_page":len(pages)}},
            "processing":{"method":"Native page text and rendered source graphics",
                          "status":"preserved","review_scope":"none"},
            "pages":raw_pages, "blocks":raw_blocks, "assets":raw_assets}
    body = {"schema_version":"1.0.0", "document":{**origin, "content_scope":content_scope},
            "processing":{"method":method, "status":"draft","review_scope":"body",
                          "unresolved_items":[i["id"] for i in issues]},
            "pages":page_records, "blocks":blocks, "assets":assets}
    if word:
        body["processing"]["word_paragraphs"] = word_stats
    if markdown_assets:
        body["markdown_assets"] = [a["path"] for a in markdown_assets]
    atomic_json(run/"markdown-context.json", {
        "prefix":[b["markdown"] for pg in pages[:first] for b in pg.get("front", pg.get("retained", []))],
        "suffix":[b["markdown"] for pg in pages[last:] for b in pg["retained"]]})
    full_md = full_markdown(run, body)
    md = full_md if scope == "full" else markdown_for(body)
    atomic_json(bundle/"document.full.json", full)
    atomic_json(bundle/"document.json", body)
    write_text(bundle/"document.md", md)
    write_text(bundle/"document.full.md", full_md)
    atomic_json(run/"review.json", issues)
    review_brief(run, body, issues, checks, joins, sheets, Path(source).resolve())
    atomic_json(run/"decisions.json", {"source_sha256":source_hash, "run_id": run.name,
                                       "verified_sheets": [], "verified": [], "edits": []})
    counts = collections.Counter(i["kind"] for i in issues)
    report = {"status":"draft","run":str(run),"run_id":run.name,"source_sha256":source_hash,
              "pages":len(pages),"content_scope":content_scope,"markdown_scope":scope,"review_scope":"body",
              "full_retention":"source",
              "blocks":len(body["blocks"]),"images":len(body["assets"]),
              "full_blocks":len(raw_blocks),"full_images":len(raw_assets),
              "review": dict(counts), "sheets":[str(s) for s in sheets],
              "brief": str(run/"review.md"), "decisions": str(run/"decisions.json"),
              "extraction_seconds":round(extracted_at-extraction_start,2),
              "draft_seconds":round(time.monotonic()-started,2),
              "source": str(Path(source).resolve()), "profile": profile,
              "auto_checks": checks, "join_candidates": len(joins),
              "finish_command": finish_command(run),
              "next": [f"读一次 {run/'review.md'}",
                       *([f"有 {len(scanned) + len(regions)} 页需要模型识别：按复核单用 zoom 取原图，转写后写入 inserts"]
                         if scanned or regions else []),
                       f"并行查看 {len(sheets)} 张联系表，对照复核单里的摘录" if sheets else "本次没有需要对照联系表的项",
                       *(["运行 sample 核对正文样本；交付时附上 sample_id 和 verified_samples"] if needs_sample(issues) else []),
                       "运行 finish_command，提交本次复核结果",
                       "finish 返回 reviewed 后直接交付；脚本已做的检查不要重复，不要另写脚本或渲染整页"]}
    if word:
        report.update(source_format=origin["source_format"], pagination="rendered_word", word_paragraphs=word_stats,
                      render_sha256=origin["render_sha256"],
                      render_seconds=round(extraction_start-started, 2))
    atomic_json(run/"run.json",{**report, "started_at": round(time.time()-(time.monotonic()-started), 2),
                                "retained_assets":[a["path"] for a in raw_assets + markdown_assets]})
    return report


def resolve_formula_edits(run, original, index, issues, changes):
    choices = changes.get("formula_overrides", [])
    if not isinstance(choices, list):
        raise ValueError("formula_overrides 必须是数组")
    formula_ids = {item["id"] for item in issues if item["kind"] == "formula"}
    use_proposed, keep_source = [], []
    for entry in choices:
        if (not isinstance(entry, dict)
                or not all(isinstance(entry.get(k), str) for k in ("item", "block", "before", "after"))
                or entry["item"] not in formula_ids or entry.get("choice") not in ("keep_source", "use_proposed")):
            raise ValueError("公式局部复核须包含 item、block、before、after 和 choice")
        if not (run/"review"/(entry["item"] + ".png")).is_file():
            raise ValueError(f"请先 zoom 核对 {entry['item']} 的原图，再提交公式局部复核结果")
        key = {k: entry[k] for k in ("item", "block", "before", "after")}
        (use_proposed if entry["choice"] == "use_proposed" else keep_source).append(key)
    try:
        check_formula_changes(original, index, issues, use_proposed)
        return []
    except FormulaEvidenceConflict as error:
        conflicts = error.conflicts

    by_block = collections.defaultdict(list)
    for conflict in conflicts:
        by_block[conflict["block"]].append(conflict)
    kept = []
    for key, group in by_block.items():
        # Only undo an isolated formula edit. A whole-block replacement or a
        # second edit on the same block may also correct unrelated content.
        edits = [e for e in changes.get("edits", [])
                 if key in (e.get("join") or e.get("blocks") or [e.get("block")])]
        if key in changes.get("replace", {}) or len(edits) != 1:
            continue
        fields = set(edits[0])
        whole_text_formula = (fields == {"block", "text"} and len(group) == 1
                              and group[0]["before"] == original[key]["text"].strip()
                              and group[0]["after"] == index[key]["text"].strip())
        if fields not in ({"block", "latex"}, {"block", "find", "inline_latex"}) and not whole_text_formula:
            continue
        if not all(c.get("safe_to_keep") or {k: c[k] for k in ("item", "block", "before", "after")} in keep_source
                   for c in group):
            continue
        for field in ("latex", "markdown", "text"):
            if field in original[key]:
                index[key][field] = original[key][field]
        kept.extend({"item": c["item"], "block": key, "page": c["page"]} for c in group)
    check_formula_changes(original, index, issues, use_proposed)
    return kept


def finish(run, make_zip, decisions=None, parent=None, name=None, *, sample_source=None):
    from validate_bundle import retained_asset_files

    bundle = run / "output"
    report = read(run / "run.json")
    dual = "markdown_scope" in report
    body = read(bundle / "document.json")
    all_issues = read(run / "review.json")
    issues = all_issues
    if dual:
        scope = report["content_scope"]
        if not (bundle/"document.full.json").is_file():
            raise ValueError("本次首稿缺少全文 JSON，请从原文件重新运行 draft")
        if body["document"].get("content_scope") != scope or body["document"].get("source_sha256") != report["source_sha256"]:
            raise ValueError("正文 JSON 的来源或页范围与本次首稿不一致")
        if report.get("review_scope") != "body":
            # Previous dual-view drafts also queued material outside the body.
            # Keep original sheet numbers and IDs for outstanding decisions.
            issues = [i for i in all_issues if i["page"] is None or in_body(i["page"], i.get("bbox"), scope)]
    changes = {}
    if decisions:
        changes = read(decisions)
        if not isinstance(changes, dict):
            raise ValueError("复核单须为 JSON 对象")
        if changes.get("source_sha256") != body["document"]["source_sha256"]:
            raise ValueError("复核单与当前源文件的 SHA-256 不一致")
        if "run_id" in changes and changes["run_id"] != run.name:
            raise ValueError("复核单不属于本次首稿")
        # Review attestations and JSON formatting do not change the applied edits.
        content = {k: v for k, v in changes.items() if k not in {"sample_id", "verified_samples"}}
        fingerprint = hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        if body["processing"].get("decisions_sha256") == file_hash(decisions):
            fingerprint = body["processing"]["decisions_sha256"]  # older drafts used the file bytes
        if fingerprint != body["processing"].get("decisions_sha256"):
            body["processing"].pop("model_review", None)
        edits, replacements = changes.get("edits", []), changes.get("replace", {})
        inserts = changes.get("inserts", [])
        if not isinstance(inserts, list):
            raise ValueError("inserts 必须是数组")
        if (edits or replacements or inserts) and body["processing"].get("decisions_sha256") != fingerprint:
            touched = set(replacements)
            for edit in edits:
                if isinstance(edit, dict):
                    ids = edit.get("join", edit.get("blocks", [edit.get("block")]))
                    if isinstance(ids, list):
                        touched.update(k for k in ids if isinstance(k, str))
            original = {b["id"]: b.copy() for b in body["blocks"] if b["id"] in touched}
            if inserts:
                images = read(bundle/"document.full.json")["assets"] if dual else []
                for key in apply_inserts(body, all_issues, inserts, images,
                                         changes.get("ocr_method") or "vision transcription", bundle=bundle):
                    next(i for i in all_issues if i["id"] == key)["status"] = "corrected"
            apply_edits(body, edits)
            index = {b["id"]: b for b in body["blocks"]}
            for key, edit in replacements.items():
                if key not in index or not {"text", "markdown"} <= edit.keys() or "id" in edit:
                    raise ValueError(f"无效的块修订 {key}，需要 text 和 markdown")
                from inline_plain import sync_replaced_formula
                previous = index[key].copy()
                index[key].update(edit)
                sync_replaced_formula(previous, index[key])
            if original:
                kept = resolve_formula_edits(run, original, index, issues, changes)
                if kept:
                    body["processing"]["formula_source_kept"] = kept
        body["processing"]["decisions_sha256"] = fingerprint
        individual_ids = changes.get("verified", [])
        if not isinstance(individual_ids, list) or any(not isinstance(key, str) for key in individual_ids):
            raise ValueError("verified 须为复核项 ID 数组")
        verified = set(individual_ids)
        for item in issues:
            if item["id"] not in verified:
                continue
            if item["kind"] == "ocr" and item.get("status") != "corrected":
                raise ValueError(f'{item["id"]} 需要用 inserts 提交实际转写或原图')
            if item["kind"] in CLOSEUP_KINDS and not (run / "review" / (item["id"] + ".png")).is_file():
                raise ValueError(f'{item["id"]} 须先用 zoom 放大、核对上下文后逐项确认')
        seen = changes.get("verified_sheets", [])
        available = {i["sheet"] for i in all_issues if "sheet" in i}
        available.update(o["sheet"] for i in all_issues for o in i.get("occurrences", []) if "sheet" in o)
        if not isinstance(seen, list) or any(type(n) is not int for n in seen) or not set(seen) <= available:
            raise ValueError("复核单含未知联系表编号")
        # A sheet-wide acknowledgement is insufficient for an image-only
        # region whose text layer contains just a page header/footer.
        individual = ({"raster_body", "ocr"} if dual else {"raster_body"}) | CLOSEUP_KINDS
        verified.update(i["id"] for i in issues if i.get("sheet") in seen and i["kind"] not in individual)
        verified.update(i["id"] for i in issues if i["kind"] not in individual and i.get("required_sheets") and set(i["required_sheets"]) <= set(seen))
        if not verified <= {i["id"] for i in all_issues}:
            raise ValueError("复核单含未知复核项 ID")
        for item in issues:
            if item["id"] in verified and item.get("status") != "corrected":
                item["status"] = "verified"
    open_items = [i for i in issues if i.get("status") not in {"verified", "corrected"}]
    if open_items:
        by_sheet = collections.defaultdict(list)
        for item in open_items:
            by_sheet[item.get("sheet")].append(item["id"])
        parts = []
        for sheet, ids in sorted(by_sheet.items(), key=lambda pair: (pair[0] is None, pair[0] or 0)):
            single = [i["id"] for i in open_items if i["id"] in ids and i["kind"] in {"raster_body", "ocr"}]
            where = f"图 {sheet}" if sheet is not None else "无联系表"
            parts.append(f"{where}：{'、'.join(ids[:12])}{' 等' if len(ids) > 12 else ''}"
                         + (f"（{'、'.join(single[:12])} 没有文字层，需按复核单用 inserts 补录转写；"
                            "确认只是装饰底图的局部项可逐项写入 verified）" if single else ""))
        raise ValueError(f"还有 {len(open_items)} 项未确认。看过对应联系表后把图号写入 verified_sheets，"
                         f"或把项 ID 写入 verified，然后重新运行同一条 finish。" + "；".join(parts) + "。草稿已保留。")
    # The reviewer may have replaced, joined, or split blocks in the draft.
    for pg in body["pages"]:
        pg["block_ids"] = []
    for block in body["blocks"]:
        if dual and not block_in_body(block, scope):
            raise ValueError(f"正文块 {block['id']} 的来源超出正文范围")
        for p in sorted({s["page"] for s in block["source"]}):
            if type(p) is not int or not 1 <= p <= len(body["pages"]):
                raise ValueError(f"正文块 {block['id']} 的来源页码无效")
            body["pages"][p-1]["block_ids"].append(block["id"])
    body["processing"].update(status="reviewed", unresolved_items=[])
    for pg in body["pages"]:
        if pg.get("excluded") and pg["block_ids"]:
            raise ValueError(f"第 {pg['page']} 页在交付范围外，却仍有内容块")
        if not pg.get("excluded") and not pg["blank"] and not pg["block_ids"]:
            raise ValueError(f"第 {pg['page']} 页的交付范围内仍没有输出块")
    body_md = markdown_for(body)
    validator = check_structure(body, body_md, bundle)
    for entry in body["processing"].get("formula_source_kept", []):
        validator.warnings.append(f"第 {entry['page']} 页 {entry['item']}（{entry['block']}）"
                                  "的公式改写与原文字符冲突，已保留原式。")
    full_assets = None
    if dual:
        if report.get("full_retention") == "source":
            paths = report["retained_assets"]
        else:
            # Legacy drafts did not retain raw body text separately. Freeze their
            # existing full JSON and keep subsequent decisions in the body files.
            legacy = read(bundle/"document.full.json")
            paths = [asset["path"] for asset in legacy["assets"]] + body.get("markdown_assets", [])
            validator.warnings.append("此工作目录的全文 JSON 来自旧版首稿。需要逐页原文留存时，请用原文件重新运行 draft。")
        full_assets = retained_asset_files(paths, validator)
        if validator.errors:
            raise ValueError("无法收集交付图片：" + "；".join(validator.errors[:5]))
    full_md = None
    if dual:
        try:
            full_md = full_markdown(run, body)
        except ValueError:
            if report.get("markdown_scope") == "full":
                raise
            validator.warnings.append("此首稿由旧版生成，缺少书前书后材料，未输出全文 Markdown。需要时请用原文件重新运行 draft。")
        if full_md is not None:
            problems = full_markdown_errors(body, full_md, full_assets)
            if problems:
                raise ValueError("全文 Markdown 校验失败：" + "；".join(problems[:5]))
    if sample_source is not None:
        from body_sample import export_samples
        return export_samples(run, report, sample_source, body)
    if needs_sample(issues) or "sample_id" in changes:
        from body_sample import verify_samples
        body["processing"]["model_review"] = verify_samples(run, body, changes)
    else:
        body["processing"]["model_review"] = {"reviewer": "DSH", "validation": "flagged", "items": len(issues)}
    md = full_md if report.get("markdown_scope") == "full" else body_md
    atomic_json(bundle/"document.json",body)
    write_text(bundle/"document.md",md)
    if full_md is not None:
        write_text(bundle/"document.full.md", full_md)
    result = {"status":"reviewed", "markdown":str(bundle/"document.md"), "json":str(bundle/"document.json"),
              "counts":validator.counts, "warnings":validator.warnings}
    if dual:
        result.update(full_json=str(bundle/"document.full.json"),
                      full_counts={"pages":report["pages"], "blocks":report["full_blocks"], "assets":report["full_images"]})
    if full_md is not None:
        result["full_markdown"] = str(bundle/"document.full.md")
    if parent is not None:
        result.update(deliver(run, body, validator, parent, make_zip, name, full_assets=full_assets,
                              full_markdown=full_md is not None))
    elif make_zip:
        zip_file = run/"document.zip"
        files = {p.name:p for p in (bundle/"document.json", bundle/"document.md")}
        files.update(validator.asset_files)
        if dual:
            files["document.full.json"] = bundle/"document.full.json"
            files.update(full_assets)
        if full_md is not None:
            files["document.full.md"] = bundle/"document.full.md"
        atomic_zip(zip_file, files)
        result["zip"] = str(zip_file)
    atomic_json(run/"review.json", all_issues)
    if report.get("started_at"):
        result["elapsed_seconds"] = round(time.time() - report["started_at"])
    result["next"] = "已通过结构校验并交付。返回上述文件路径，并告知 warnings 中列出的情况。"
    return result


def finish_from_stdin(run, make_zip, parent, name, *, sample_source=None):
    changes = json.load(sys.stdin)
    if not isinstance(changes, dict) or changes.get("run_id") != run.name:
        raise ValueError("提交复核结果时请附上对应首稿的 run_id")
    changes.setdefault("source_sha256", read(run/"run.json")["source_sha256"])
    # Keep the normal decision-file checks and retry semantics for both input modes.
    with tempfile.TemporaryDirectory(dir=run) as temp:
        path = Path(temp)/"decisions.json"
        atomic_json(path, changes)
        result = finish(run, make_zip, path, parent, name, sample_source=sample_source)
        if sample_source is None:
            os.replace(path, run/"submitted-decisions.json")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    start = modes.add_parser("draft")
    start.add_argument("inputs", metavar="FILE", type=Path, nargs="+", help="PDF、DOCX 或 DOC")
    start.add_argument("--scope", choices=["body", "full"], default="body",
                       help="全文 Markdown 总会另存为 .full.md；full 时 .md 也改为全文（兼容旧用法）")
    start.add_argument("--pages", help="指定正文 JSON 的物理页范围（起页-止页），默认 Markdown 与其一致")
    start.add_argument("--work", type=Path, default=Path("pdf-work"))
    end = modes.add_parser("finish")
    end.add_argument("run", type=Path)
    end.add_argument("--zip", action="store_true")
    end.add_argument("--decisions", type=Path, help="复核单路径；用 - 从标准输入提交含 run_id 的复核结果")
    end.add_argument("--deliver", type=Path, help="交付父目录，自动创建同名子目录")
    end.add_argument("--name", help="指定交付名，默认取源 PDF 文件名")
    show = modes.add_parser("show")
    show.add_argument("run", type=Path)
    show.add_argument("--view", choices=["body","full"], help="正文复核视图或未经校对的全文留存")
    show.add_argument("--pages", required=True, help="物理页码，以逗号分隔，连续范围写为起页-止页")
    zoom = modes.add_parser("zoom")
    zoom.add_argument("run", type=Path)
    zoom.add_argument("source", type=Path, help="本次输入的原 PDF 或 Word 文件")
    zoom.add_argument("--items", required=True, help="需要放大的复核项 ID，逗号分隔")
    sample = modes.add_parser("sample", help="提供待交付正文样本及对应原图，交给当前模型逐项核对")
    sample.add_argument("run", type=Path)
    sample.add_argument("source", type=Path)
    sample.add_argument("--decisions", type=Path, help="本次复核与补录结果；用 - 读取标准输入")
    args = parser.parse_args()
    try:
        if args.action == "draft":
            if len(args.inputs) > 1 and args.pages:
                raise ValueError("--pages 仅适用于单份文件，多文件请分别指定或使用自动识别")
            if len(args.inputs) == 1:
                output = draft(args.inputs[0], args.work, args.scope, args.pages)
            else:
                output = []
                failed = False
                for path in args.inputs:
                    try:
                        report = draft(path, args.work, args.scope)
                        output.append({"source": str(path), **report})
                    except (OSError, ValueError, RuntimeError) as error:
                        output.append({"source": str(path), "error": str(error)})
                        failed = True
                if failed:
                    print(json.dumps(output, ensure_ascii=False))
                    return 1
        elif args.action == "finish":
            if args.name and not args.deliver:
                raise ValueError("--name 需要与 --deliver 一起使用")
            if args.decisions == Path("-"):
                output = finish_from_stdin(args.run.resolve(), args.zip, args.deliver, args.name)
            else:
                output = finish(args.run.resolve(), args.zip, args.decisions, args.deliver, args.name)
        elif args.action == "sample":
            if args.decisions == Path("-"):
                output = finish_from_stdin(args.run.resolve(), False, None, None, sample_source=args.source)
            else:
                output = finish(args.run.resolve(), False, args.decisions, sample_source=args.source)
        elif args.action == "show":
            output = show_pages(args.run, args.pages, args.view)
        else:
            report = read(args.run/"run.json")
            if file_hash(args.source) != report["source_sha256"]:
                raise ValueError("原文件与首稿不匹配")
            visual_source = args.source
            if report.get("pagination") == "rendered_word":
                visual_source = args.run/"word-render.pdf"
                if not visual_source.is_file() or file_hash(visual_source) != report["render_sha256"]:
                    raise ValueError("本次 Word 渲染副本缺失或发生变化，请从原文件重新生成首稿")
            lookup = {i["id"]: i for i in read(args.run/"review.json")}
            ids = args.items.split(",")
            if any(k not in lookup for k in ids):
                raise ValueError("未知复核项 ID")
            selected = []
            previews = []
            for key in ids:
                item = lookup[key]
                if item.get("page") is not None:
                    selected.append(item)
                    continue
                copies = list(drawing_panels(item))
                selected.extend(copies)
                for media in item.get("media", []):
                    if media.get("preview"):
                        previews.append(str(args.run / media["preview"]))
                if not copies and not any(m.get("preview") for m in item.get("media", [])):
                    raise ValueError(f"{key} 缺少渲染位置，请按 review.md 里的结构位置核对原 Word")
            output = zoom_items(visual_source, args.run, selected) + list(dict.fromkeys(previews))
        print(json.dumps(output, ensure_ascii=False))
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    sys.exit(main())
