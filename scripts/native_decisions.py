"""Apply reviewed corrections to draft blocks, preserving their original locations."""


def _joined(a, b):
    # Same rule the draft uses between visual lines: Latin words keep a space.
    if a and b and a[-1].isascii() and a[-1].isalnum() and b[0].isascii() and b[0].isalnum():
        return a + " " + b
    return a + b


def apply_edits(doc, edits):
    index = {block["id"]: i for i, block in enumerate(doc["blocks"])}
    removed = set()
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("edits 中每项必须为对象")
        if set(edit) == {"join"}:
            # Continue a sentence that the source split into consecutive blocks.
            ids = edit["join"]
            if (not isinstance(ids, list) or len(ids) < 2
                    or any(not isinstance(k, str) or k not in index or k in removed for k in ids)):
                raise ValueError(f"未知或重复使用的修订块 {ids}")
            positions = [index[k] for k in ids]
            pieces = [doc["blocks"][i] for i in positions]
            if (positions != list(range(positions[0], positions[0] + len(ids)))
                    or pieces[0]["type"] not in {"paragraph", "list_item", "footnote", "reference", "caption"}
                    or any(b["type"] != "paragraph" for b in pieces[1:])):
                raise ValueError(f"join 需要按文档顺序相邻的块，续接部分须为普通段落 {ids}")
            head = pieces[0]
            for part in pieces[1:]:
                head["text"] = _joined(head["text"], part["text"])
                head["markdown"] = _joined(head["markdown"], part["markdown"])
            head["source"] = [s for b in pieces for s in b["source"]]
            pages = [s["page"] for s in head["source"]]
            head.update(page_start=min(pages), page_end=max(pages))
            removed.update(ids[1:])
            continue
        ids = edit.get("blocks", [edit.get("block")])
        if ("blocks" in edit and "block" in edit or not isinstance(ids, list) or not ids
                or any(not isinstance(k, str) or k not in index or k in removed for k in ids)):
            raise ValueError(f"未知或重复使用的修订块 {ids}")
        positions = [index[k] for k in ids]
        if positions != list(range(positions[0], positions[0] + len(ids))):
            raise ValueError(f"合并时须按文档顺序指定相邻的块 {ids}")
        pieces = [doc["blocks"][i] for i in positions]
        head = pieces[0]
        fields = set(edit) - {"blocks", "block"}
        plain_types = {"paragraph", "heading", "minor_heading", "caption"}
        if fields == {"omit"} and edit["omit"] is True and all(b["type"] in plain_types for b in pieces):
            removed.update(ids)
            continue
        if len(ids) == 1 and fields == {"latex"} and head["type"] == "formula":
            latex = edit["latex"]
            if not isinstance(latex, str) or not latex.strip():
                raise ValueError("需要非空 LaTeX")
            latex = latex.strip()
            head.update(latex=latex, text=latex, markdown=(
                "$$\n" + latex + "\n$$" if head["display"] == "block" else "$" + latex + "$"))
            continue
        if len(ids) == 1 and fields == {"find", "inline_latex"}:
            find, latex = edit["find"], edit["inline_latex"]
            if (head["type"] not in plain_types | {"list_item", "footnote"}
                    or not isinstance(latex, str) or not latex.strip() or not isinstance(find, str)
                    or not find or head["markdown"].count(find) != 1):
                raise ValueError(f"无法唯一定位行内公式 {ids[0]}。请用 show 查看原块，将 find 改为唯一片段，"
                                 "或用 replace 提交完整且一致的 text 和 markdown。")
            from inline_plain import replace_inline
            replace_inline(head, find, latex.strip())
            continue
        if (not fields or not fields <= {"text", "level"} or
                any(b["type"] not in plain_types for b in pieces)
                or (len(ids) > 1 and "text" not in edit)):
            raise ValueError(f"无效的文本修订 {ids}，合并需要完整 text，其他类型可用 replace")
        value = edit.get("text", head["text"])
        level = edit.get("level", head.get("level", 0))
        if not isinstance(value, str) or not value.strip() or type(level) is not int or not 0 <= level <= 6:
            raise ValueError(f"无效的文本或标题级别 {ids}")
        # The review brief abbreviates long blocks. A correction copied from an
        # excerpt would silently drop the rest of the paragraph.
        before = sum(len("".join(b["text"].split())) for b in pieces)
        after = len("".join(value.split()))
        if "text" in edit and before >= 40 and after < before * .6:
            raise ValueError(f"{ids} 的修订文字只有 {after} 字，原文共 {before} 字，疑似按截断的摘录重抄。"
                             "只是续接相邻块请用 {\"join\":[...]}；需要全文时先用 show 取得完整原文；"
                             "确需大幅删减时用 replace 提交完整的 text 和 markdown。")
        if level:
            head.update(type="heading", level=level)
        elif "level" in edit:
            head["type"] = "paragraph"
            head.pop("level", None)
        head["text"] = value
        head["markdown"] = ("#" * level + " " if level else "") + value
        if len(pieces) > 1:
            head["source"] = [s for b in pieces for s in b["source"]]
            pages = [s["page"] for s in head["source"]]
            head.update(page_start=min(pages), page_end=max(pages))
            removed.update(ids[1:])
    if removed:
        doc["blocks"] = [b for b in doc["blocks"] if b["id"] not in removed]


import re

_TEXT_BLOCKS = {"paragraph", "heading", "list_item", "caption", "footnote", "code"}
_SENTENCE_END = re.compile(r"[。！？.!?：:；;][”’」』）)]*$")


def _table_markdown(rows):
    def row(values):
        return "| " + " | ".join(str(v).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ") for v in values) + " |"
    return "\n".join([row(rows[0]), row(["---"] * len(rows[0]))] + [row(r) for r in rows[1:]])


def _transcribed(spec, label):
    """One block of a page transcription, in the same shape the draft produces."""
    if not isinstance(spec, dict):
        raise ValueError(f"{label}: 每个补录块必须为对象")
    kind = spec.get("type", "paragraph")
    if kind == "table":
        rows = spec.get("rows")
        if (not isinstance(rows, list) or len(rows) < 2 or any(not isinstance(r, list) or not r for r in rows)
                or any(len(r) != len(rows[0]) for r in rows)
                or any(not isinstance(v, str) for r in rows for v in r)):
            raise ValueError(f"{label}: table 需要行列整齐的 rows，单元格为字符串，至少含表头和一行")
        return dict(type="table", rows=rows, text="\n".join(" | ".join(r) for r in rows),
                    markdown=_table_markdown(rows))
    if kind == "formula":
        latex = spec.get("latex")
        if not isinstance(latex, str) or not latex.strip():
            raise ValueError(f"{label}: formula 需要非空 latex")
        latex = latex.strip()
        return dict(type="formula", text=latex, latex=latex, display="block", markdown="$$\n" + latex + "\n$$")
    text = spec.get("text")
    if kind not in _TEXT_BLOCKS or not isinstance(text, str) or not text.strip():
        raise ValueError(f"{label}: 需要 type（{'、'.join(sorted(_TEXT_BLOCKS | {'table', 'formula'}))}）和非空 text")
    text = text.strip()
    block = dict(type=kind, text=text, markdown=text)
    if kind == "heading":
        level = spec.get("level", 2)
        if type(level) is not int or not 1 <= level <= 6:
            raise ValueError(f"{label}: 标题级别须为 1 到 6")
        block.update(level=level, markdown="#" * level + " " + text)
    elif kind == "list_item":
        block["markdown"] = "- " + text
    elif kind == "code":
        block["markdown"] = "```\n" + text + "\n```"
    return block


def apply_inserts(doc, issues, inserts, page_images=(), method="vision transcription", *, bundle=None):
    """Add reviewer- or model-transcribed blocks for regions the text layer does not cover.

    Each entry names the review item it settles. The new blocks take that item's
    page and box as their source and are placed in reading order. Returns the item IDs.
    """
    lookup = {i["id"]: i for i in issues}
    settled = []

    def position(entry):
        item = lookup.get(entry.get("item")) if isinstance(entry, dict) else None
        return (item["page"], item["bbox"][1]) if item and item.get("page") and item.get("bbox") else (0, 0)

    # Pages in reading order, so a paragraph can run on from one recognised page to the next.
    for entry in sorted(inserts, key=position):
        key = entry.get("item") if isinstance(entry, dict) else None
        item = lookup.get(key)
        if item is None or item.get("page") is None or not item.get("bbox") or key in settled:
            raise ValueError(f"inserts 需要指向一个带页码和坐标的复核项，且每项只补录一次：{key}")
        page, box = item["page"], list(item["bbox"])
        source = [{"page": page, "bbox": box}]
        visual_item = item.get("kind") in {"ocr", "raster_body"}
        visual = entry.get("visual_content")
        if visual not in (None, "text_only", "uncertain"):
            raise ValueError(f"{key}: visual_content 只接受 text_only 或 uncertain")
        specs = entry.get("blocks", [])
        if not isinstance(specs, list):
            raise ValueError(f"{key}: blocks 须为数组")
        if entry.get("picture") is True:
            if not visual_item:
                raise ValueError(f"{key}: picture 只用于扫描页或无文字层的图片区域")
            specs = [*specs, {"type": "image"}]
        if not specs:
            raise ValueError(f"{key}: 需要非空的 blocks，或 picture: true")
        figures = [s for s in specs if isinstance(s, dict) and s.get("type") == "image"]
        if visual == "text_only" and figures:
            raise ValueError(f"{key}: text_only 与插图块矛盾")
        if visual_item and visual != "text_only" and (not figures or
                visual == "uncertain" and all("normalized_bbox" in s for s in figures)):
            # Legacy transcriptions describe only the words and give no evidence
            # about figures. Keep the region alongside the machine-readable text.
            specs = [*specs, {"type": "image"}]
        new = []
        for n, spec in enumerate(specs, 1):
            if visual_item and isinstance(spec, dict) and spec.get("type") == "image":
                from scan_figures import scan_image_block
                new.append(scan_image_block(doc, item, spec, page_images, bundle))
            else:
                new.append(_transcribed(spec, f"{key} 第 {n} 块"))
        for n, block in enumerate(new, 1):
            block.update(id=f"o{key[1:]}_{n:03d}", page_start=page, page_end=page,
                         review_item=key)
            block.setdefault("source", [dict(s) for s in source])
            if block["type"] != "image":
                block["ocr_method"] = method
        # After the last block that starts at or above this region.
        at = 0
        for index, existing in enumerate(doc["blocks"]):
            first = existing["source"][0]
            top = first["bbox"][1] if first.get("bbox") else 0
            if (existing["page_start"], top) <= (page, box[1]):
                at = index + 1
        # The page opens in the middle of a paragraph that the previous page left unfinished.
        specs = entry.get("blocks") or [{}]
        if (isinstance(specs[0], dict) and specs[0].get("continued") is True and at and new[0]["type"] == "paragraph"):
            previous = doc["blocks"][at - 1]
            if (previous["type"] in {"paragraph", "list_item"} and previous["page_end"] in (page - 1, page)
                    and not _SENTENCE_END.search(previous["text"])):
                previous["text"] = _joined(previous["text"], new[0]["text"])
                previous["markdown"] = _joined(previous["markdown"], new[0]["markdown"])
                previous["source"].append(dict(source[0]))
                previous["page_end"] = page
                new = new[1:]
                for n, block in enumerate(new, 1):
                    block["id"] = f"o{key[1:]}_{n:03d}"
        doc["blocks"][at:at] = new
        settled.append(key)
    return settled
