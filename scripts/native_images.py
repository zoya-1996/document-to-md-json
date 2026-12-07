"""Render deliverable PNGs from the source page, retaining text and image overlays."""

from math import hypot, sqrt

try:
    import pymupdf
except ImportError:
    import fitz as pymupdf


FIGURE_SCALE = 8  # 576 pixels per inch in PDF points
MAX_EDGE = 4096
MAX_PIXELS = 12_000_000


def _native_scale(images, box, min_coverage):
    """Estimate pixels per point from placed image axes, including rotated placements."""
    minimum_area = box.get_area() * min_coverage
    scale = 0
    for image in images:
        if (pymupdf.Rect(image["bbox"]) & box).get_area() < minimum_area:
            continue
        a, b, c, d = image["transform"][:4]
        width, height = hypot(a, b), hypot(c, d)
        if width > 0 and height > 0:
            scale = max(scale, image["width"] / width, image["height"] / height)
    return scale


def _render(page, box, target):
    clip = box * page.rotation_matrix
    scale = min(target, MAX_EDGE / max(clip.width, clip.height), sqrt(MAX_PIXELS / clip.get_area()))
    # Fractional clip origins can acquire an extra row/column on the pixel grid.
    pixels = (clip * pymupdf.Matrix(scale, scale)).irect
    if max(pixels.width, pixels.height) > MAX_EDGE or pixels.width * pixels.height > MAX_PIXELS:
        scale *= min(MAX_EDGE / max(pixels.width, pixels.height),
                     sqrt(MAX_PIXELS / (pixels.width * pixels.height))) * (1 - 2 / MAX_EDGE)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip, alpha=False)
    dpi = max(1, round(scale * 72))
    pix.set_dpi(dpi, dpi)
    return pix


def render_figure(page, box, images):
    return _render(page, box, max(FIGURE_SCALE, _native_scale(images, box, .25)))


def render_facsimile(page, box):
    baseline = min(2, 1800 / max(box.width, box.height))
    native = _native_scale(page.get_image_info(), box, .65)
    return _render(page, box, max(baseline, native))
