"""Pair a bounded sample of the candidate body with independently read source evidence."""
import hashlib
from collections import defaultdict
import json
import os
import tempfile
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import pymupdf

from native_views import block_in_body
from validate_bundle import atomic_json, file_hash


TEXT_LIMIT = 3200
BLOCK_LIMIT = 32
EDGE_LIMIT = 1700


def _spread(items, preferred=()):
    if not items:
        raise ValueError("正文中没有能与原文件对应的抽检位置")
    middle = items[len(items) // 2]
    selected = {items[0], middle, items[-1]}
    priority = set(preferred).intersection(items)
    if priority and not selected.intersection(priority):
        selected.remove(middle)
        selected.add(min(priority, key=lambda n: (abs(n - middle), n)))
    return sorted(selected)


def _image(page, clip, path):
    if clip.is_empty or clip.is_infinite:
        raise ValueError("抽检位置超出原页可见区域")
    scale = min(2.5, (EDGE_LIMIT - 2) / max(clip.width, clip.height))
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".jpg", delete=False) as f:
        temp_path = Path(f.name)
    try:
        pixmap.save(str(temp_path), jpg_quality=88)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)
    return str(path)


def _page_sample(pdf, number, blocks, scope, bundle, folder):
    page = pdf[number - 1]
    bounds = page.rect * page.derotation_matrix
    if number == scope["first_page"]:
        bounds.y0 = max(bounds.y0, scope.get("first_page_body_top_pt") or bounds.y0)
    # A complete, reasonably short page lets the reviewer also spot omissions.
    local = [b for b in blocks if b["page_start"] == b["page_end"]]
    selected = local
    coverage = "本页完整正文，忽略页眉、页脚和页码"
    clip = bounds
    page_chars = sum(len(b["markdown"]) + (len(b.get("text", "")) if b.get("text") != b["markdown"] else 0)
                     for b in local)
    if len(local) != len(blocks) or len(local) > BLOCK_LIMIT or page_chars > TEXT_LIMIT:
        # For denser pages or continuing paragraphs, send a labelled excerpt
        # with its source region. Never present a truncated page as complete.
        aligned = [b for b in blocks if number in (b["page_start"], b["page_end"])]
        recognized = [b for b in aligned if b.get("ocr_method") or b.get("review_item")]
        candidates = recognized or local or aligned
        block = max(candidates, key=lambda b: min(len(b["markdown"]), TEXT_LIMIT))
        selected = [block]
        box = pymupdf.Rect()
        for location in block["source"]:
            if location["page"] == number:
                box |= pymupdf.Rect(location["bbox"])
        clip = (box + (-5, -5, 5, 5)) & bounds
        coverage = "局部抽检，仅核对图中与以下摘录重合的内容，忽略旁边其他块和截断边缘"
    output = []
    for block in selected:
        excerpt = slice(None, TEXT_LIMIT)
        if block["page_start"] != block["page_end"]:
            tail = number == block["page_end"]
            excerpt = slice(-240, None) if tail else slice(None, 240)
            coverage += "；本段跨页，此处仅对照" + ("结尾" if tail else "开头")
        elif max(len(block["markdown"]), len(block.get("text", ""))) > TEXT_LIMIT:
            coverage += "；只提供块的开头"
        record = {"id": block["id"], "type": block["type"], "markdown": block["markdown"][excerpt]}
        plain = block.get("text", "")[excerpt]
        if plain and plain != record["markdown"]:
            record["text"] = plain
        output.append(record)
    label = f"p{number}"
    content = {"id": label, "对照范围": coverage, "待交付正文": output,
               "原图": _image(page, clip * page.rotation_matrix, folder / (label + ".jpg"))}
    # A Markdown image path alone cannot establish that the correct diagram was exported.
    figure = next((b for b in selected if b["type"] == "image"), None)
    if figure:
        asset = (bundle / figure["path"]).resolve()
        if bundle not in asset.parents or not asset.is_file():
            raise ValueError(f"抽检图片 {figure['id']} 缺少可读的交付文件")
        with pymupdf.open(asset) as picture:
            content["配图块"] = figure["id"]
            content["实际交付配图"] = _image(picture[0], picture[0].rect, folder / (label + "-figure.jpg"))
    return label, content


def _word_samples(source, blocks):
    from word_paragraphs import _story

    # Older structural drafts can have an original OOXML paragraph index even
    # without a trustworthy physical page number. Independently reopen the DOCX.
    _, paragraphs = _story(source)
    original = {p.number: p.text for p in paragraphs.values()}
    indexed = defaultdict(list)
    for block in blocks:
        index = block.get("word_paragraph")
        if index in original:
            indexed[index].append(block["markdown"])
    labels, content = [], []
    for index in _spread(sorted(indexed)):
        label = f"word-paragraph-{index}"
        labels.append(label)
        content.append({"id": label, "Word 原段落": original[index][:TEXT_LIMIT],
                              "待交付正文": "\n".join(indexed[index])[:TEXT_LIMIT],
                              "对照范围": "段落文字，长段仅核对开头，忽略 Markdown 标记和截断边缘"})
    return labels, content


def build_samples(run, report, source, body, folder):
    """Return sample IDs, candidate text and source evidence paths for the DSH host."""
    source = Path(source)
    run = Path(run)
    try:
        scope = body["document"]["content_scope"]
        blocks = [b for b in body["blocks"] if block_in_body(b, scope)]
        if file_hash(source) != report["source_sha256"]:
            raise ValueError("抽检原文件已变化，请用当前文件重新解析")
        visual = source
        if report.get("pagination") == "rendered_word":
            visual = run / "word-render.pdf"
            if file_hash(visual) != report.get("render_sha256"):
                raise ValueError("用于抽检的 Word 渲染副本已变化")
        elif source.suffix.lower() == ".docx":
            return _word_samples(source, blocks)
        elif source.suffix.lower() != ".pdf":
            raise ValueError("缺少与原 Word 对应的分页渲染副本，无法抽检")

        by_page = defaultdict(list)
        sample_pages = set()
        profile = report.get("profile", {})
        recognized = set(profile.get("recognition_pages", [])) | set(profile.get("recognition_regions", []))
        for block in blocks:
            # Only the beginning and end of a spanning paragraph can be located
            # in its unsplit output without guessing the intermediate page text.
            sample_pages.update((block["page_start"], block["page_end"]))
            if block.get("ocr_method") or block.get("review_item"):
                recognized.add(block["page_start"])
            for number in {location["page"] for location in block["source"]}:
                by_page[number].append(block)
        labels, content = [], []
        with pymupdf.open(visual) as pdf:
            for number in _spread(sorted(sample_pages), recognized):
                label, record = _page_sample(pdf, number, by_page[number], scope,
                                            (run / "output").resolve(), folder)
                labels.append(label)
                content.append(record)
        return labels, content
    except (OSError, RuntimeError, LookupError, BadZipFile, ParseError) as error:
        raise ValueError(f"无法读取正文抽检证据：{error}") from error

def sample_id(run, body):
    # Only delivered contents and their origins identify the candidate, so the
    # reviewer can add confirmations without invalidating the data they inspected.
    candidate = [run.name, body["document"], body["blocks"], body["assets"], body["pages"]]
    packed = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(packed).hexdigest()


def export_samples(run, report, source, body):
    identity = sample_id(run, body)
    folder = run / "review" / "samples" / identity
    folder.mkdir(parents=True, exist_ok=True)
    labels, records = build_samples(run, report, source, body, folder)
    receipt = {"sample_id": identity, "samples": labels}
    atomic_json(folder / "sample.json", receipt)
    return {**receipt, "evidence": records, "next": "打开返回的原文证据并与同项正文对照，全部通过后提交 sample_id 和 verified_samples。"}


def verify_samples(run, body, changes):
    identity = sample_id(run, body)
    record = run / "review" / "samples" / identity / "sample.json"
    if changes.get("sample_id") != identity or not record.is_file():
        raise ValueError("当前正文尚未抽检，或抽检后发生了修订。请先运行 sample 并核对原图，再提交本次 sample_id 和 verified_samples。")
    labels = json.loads(record.read_text(encoding="utf-8"))["samples"]
    confirmed = changes.get("verified_samples")
    if not labels or not isinstance(confirmed, list) or any(not isinstance(v, str) for v in confirmed) or sorted(confirmed) != sorted(labels):
        raise ValueError("正文样本尚未逐一确认，请对照原图后在 verified_samples 填入全部经核实的样本：" + "、".join(labels))
    return {"reviewer": "DSH", "validation": "sample", "samples": labels, "sample_id": identity}
