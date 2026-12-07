"""Retain pictures from an OCR region using its frozen, oriented source image."""

import math
import os
from pathlib import Path
import tempfile

import pymupdf as fitz


def _relative_box(values):
    if (not isinstance(values, list) or len(values) != 4
            or any(type(v) not in {int, float} or not math.isfinite(v) for v in values)
            or not (0 <= values[0] < values[2] <= 1 and 0 <= values[1] < values[3] <= 1)):
        raise ValueError("插图的 normalized_bbox 须为原图内 0–1 的 [左,上,右,下]；边界不清时省略此字段。")
    return fitz.Rect(values)


def scan_image_block(doc, item, spec, page_images, bundle):
    """Map coordinates in the upright review crop to the archived page and PDF."""
    page = item["page"]
    image = next((a for a in page_images if a.get("page") == page and a.get("kind") == "page_facsimile"), None)
    if not image:
        raise ValueError(f"{item['id']} 缺少源页原貌图，请从原文件重新生成首稿。")
    full = fitz.Rect(image["bbox"])
    region = full & fitz.Rect(item["bbox"])
    scope = doc["document"]["content_scope"]
    if page == scope["first_page"] and scope.get("first_page_body_top_pt") is not None:
        region.y0 = max(region.y0, scope["first_page_body_top_pt"])
    if region.is_empty or not scope["first_page"] <= page <= scope["last_page"]:
        raise ValueError(f"{item['id']} 的插图在正文范围外")
    rotation = fitz.Matrix(doc["pages"][page - 1].get("rotation_degrees", 0))
    source = region
    if "normalized_bbox" in spec:
        norm = _relative_box(spec["normalized_bbox"])
        view = region * rotation
        source = norm * fitz.Rect(0, 0, 1, 1).torect(view) * ~rotation & region
    if source == full:
        asset = {**image, "asset_id": image["asset_id"] + "_body"}
    else:
        if bundle is None:
            raise ValueError("输出目录缺失，无法保存 OCR 插图")
        root = Path(bundle).resolve()
        original = (root / image["path"]).resolve()
        if root not in original.parents or not original.is_file():
            raise ValueError(f"{item['id']} 的原貌图路径无效")
        # The retained PNG is upright. The source boxes are unrotated PDF points.
        pixels = fitz.Pixmap(str(original))
        target = (source * rotation) * (full * rotation).torect(pixels.irect)
        # Restrict rounding to pixels inside the approved source region.
        allowed = (region * rotation) * (full * rotation).torect(pixels.irect)
        clip = target.irect & fitz.IRect(math.ceil(allowed.x0 - .001), math.ceil(allowed.y0 - .001),
                                        math.floor(allowed.x1 + .001), math.floor(allowed.y1 + .001))
        clip &= pixels.irect
        if clip.is_empty:
            raise ValueError(f"{item['id']} 的插图范围小于一个像素")
        aid = f"p{page:04d}_scan_" + "_".join(str(n) for n in clip)
        path = f"images/{aid}.png"
        crop = fitz.Pixmap(pixels.colorspace, clip, pixels.alpha)
        crop.copy(pixels, clip)
        crop.set_dpi(pixels.xres, pixels.yres)
        # A rejected or interrupted submission must leave existing assets intact.
        with tempfile.NamedTemporaryFile(dir=(root / path).parent, suffix=".png", delete=False) as tmp:
            temp_path = Path(tmp.name)
        try:
            crop.save(str(temp_path))
            os.replace(temp_path, root / path)
        finally:
            temp_path.unlink(missing_ok=True)
        asset = {"asset_id": aid, "path": path, "kind": "figure", "page": page,
                 "bbox": list(source), "width_px": crop.width, "height_px": crop.height}
    if not any(a["asset_id"] == asset["asset_id"] for a in doc["assets"]):
        doc["assets"].append(asset)
    label = f"第 {page} 页插图" if "normalized_bbox" in spec else f"第 {page} 页原貌"
    return dict(type="image", asset_id=asset["asset_id"], path=asset["path"], text="",
                markdown=f"![{label}]({asset['path']})", source=[{"page": page, "bbox": list(source)}])
