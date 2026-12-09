"""Render deliverable figures from the source page, retaining text and image overlays.

Vector artwork has no resolution of its own and is rendered sharply as PNG. A
figure that is an embedded raster carries no more detail than that raster: it
is rendered at the raster's own resolution, and kept as JPEG when the raster
was stored lossily, since rendering a photo as an enlarged PNG multiplies its
size without adding detail.
"""

from math import hypot, sqrt

try:
    import pymupdf
except ImportError:
    import fitz as pymupdf


FIGURE_SCALE = 8  # 576 pixels per inch in PDF points
RASTER_FLOOR = 2  # keeps overlaid text legible on low-resolution rasters
RASTER_COVERAGE = .9
JPEG_QUALITY = 90
LOSSY_FILTERS = ("/DCTDecode", "/JPXDecode")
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


def _lossy(page, image):
    xref = image.get("xref")
    if not xref:
        return False
    try:
        kind, value = page.parent.xref_get_key(xref, "Filter")
    except (RuntimeError, ValueError):
        return False
    return kind in ("name", "array") and any(name in value for name in LOSSY_FILTERS)


def render_figure(page, box, images):
    """Return the figure pixmap and the file extension to save it under.

    ``images`` come from ``get_image_info``; pass ``xrefs=True`` there so lossy
    rasters can be recognised, otherwise such figures stay PNG.
    """
    area = box.get_area()
    rasters = [im for im in images if (pymupdf.Rect(im["bbox"]) & box).get_area() >= .05 * area]
    covered = sum((pymupdf.Rect(im["bbox"]) & box).get_area() for im in rasters)
    if rasters and covered >= RASTER_COVERAGE * area:
        scale = max(RASTER_FLOOR, _native_scale(rasters, box, .05))
        jpeg = all(_lossy(page, im) for im in rasters)
        return _render(page, box, scale), "jpg" if jpeg else "png"
    return _render(page, box, max(FIGURE_SCALE, _native_scale(images, box, .25))), "png"


def save_figure(pix, path):
    """Write a pixmap from ``render_figure``; the path suffix selects the format."""
    pix.save(str(path), jpg_quality=JPEG_QUALITY)


def render_facsimile(page, box):
    baseline = min(2, 1800 / max(box.width, box.height))
    native = _native_scale(page.get_image_info(), box, .65)
    return _render(page, box, max(baseline, native))
