#!/usr/bin/env python3
"""Inspect PDF layout before conversion. Candidates never authorize deletion."""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        sys.exit("PyMuPDF is required. Install in your chosen environment with: python -m pip install pymupdf")


def rounded_box(box):
    return [round(float(v), 3) for v in box]


def source_safe_target(target, source):
    target = Path(target).expanduser().resolve()
    if target == source:
        raise ValueError("Output must not overwrite the input PDF.")
    if target.exists() and not target.is_file():
        raise ValueError(f"Output is not a regular file: {target}")
    return target


def selected_pages(value, count):
    result = set()
    for token in value.split(','):
        match = re.fullmatch(r'\s*(\d+)(?:\s*-\s*(\d+))?\s*', token)
        if not match:
            raise ValueError(f"Invalid page selection: {token!r}")
        first, last = int(match[1]), int(match[2] or match[1])
        if first < 1 or last < first or last > count:
            raise ValueError(f"Page selection must lie within 1–{count}: {token!r}")
        result.update(range(first, last + 1))
    return sorted(result)


def compact_line(line):
    spans = line.get('spans', [])
    text = ''.join(s.get('text', '') for s in spans)
    return {
        'text': text.strip(), 'bbox': rounded_box(line['bbox']),
        'font_sizes_pt': sorted({round(float(s['size']), 3) for s in spans}),
        'fonts': sorted({s['font'] for s in spans}),
    }


def line_key(text):
    text = re.sub(r'\s+', '', text).casefold()
    return re.sub(r'\d+', '#', text)


def looks_like_page_number(text):
    text = re.sub(r'\s+', '', text)
    text = text.strip('-—–·•|.／/')
    return bool(re.fullmatch(r'(?:第?\d+页?|[ivxlcdmIVXLCDM]{1,10})', text))


def check_blank_render(page):
    # Inspect visible pixels, since an empty text layer alone proves nothing.
    scale = min(1.0, 256 / max(page.rect.width, page.rect.height, 1))
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY,
                         alpha=False, annots=True)
    dark = sum(value < 254 for value in pix.samples)
    return {'render_checked': True, 'thumbnail_size_px': [pix.width, pix.height],
            'pixels_below_254': dark, 'blank_candidate': dark == 0}


def repeated_margins(occurrences, page_count):
    groups = collections.defaultdict(list)
    for occurrence in occurrences:
        groups[(occurrence['region'], line_key(occurrence['text']))].append(occurrence)
    candidates = []
    for (region, key), items in groups.items():
        page_numbers = sorted({item['page'] for item in items})
        repeats = len(page_numbers)
        positions = [item['relative_center_y'] for item in items]
        stable = max(positions)-min(positions) <= .035
        coverage = repeats / (page_numbers[-1]-page_numbers[0]+1)
        numeric = all(looks_like_page_number(item['text']) for item in items)
        minimum = 2 if page_count <= 4 else 3
        # Headers can repeat only within a chapter and only on odd/even pages.
        repeated = repeats >= minimum and stable and coverage >= .25
        if not repeated and not numeric:
            continue
        odd = [p for p in page_numbers if p % 2]
        even = [p for p in page_numbers if not p % 2]
        candidates.append({
            'region': region, 'normalized_text': key,
            'basis': 'page_number_pattern' if numeric else 'repeated_text_and_position',
            'review_required': True, 'automatic_deletion_allowed': False,
            'page_count': repeats, 'pages': page_numbers,
            'odd_pages': odd, 'even_pages': even,
            'coverage_within_page_span': round(coverage, 4),
            'relative_y_range': [round(min(positions), 5), round(max(positions), 5)],
            'instances': items,
        })
    return sorted(candidates, key=lambda c: (c['region'], -c['page_count'], c['pages'][0]))


def inspect_page(page, number, margins):
    bounds = page.rect * page.derotation_matrix
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    text_dict = page.get_text('dict', flags=flags)
    lines = [compact_line(line) for block in text_dict['blocks']
             for line in block.get('lines', [])]
    lines = [line for line in lines if line['text']]
    # These are inspection snippets, not a definitive multi-column reading order.
    lines.sort(key=lambda line: (line['bbox'][3], line['bbox'][0]))
    count = sum(len(re.sub(r'\s', '', line['text'])) for line in lines)
    fonts = collections.Counter()
    for block in text_dict['blocks']:
        for line in block.get('lines', []):
            for span in line['spans']:
                fonts[(span['font'], round(float(span['size']), 3))] += len(span['text'])
    for line in lines:
        middle = ((line['bbox'][1]+line['bbox'][3])/2-bounds.y0)/max(bounds.height, 1)
        region = 'top' if middle <= .13 else ('bottom' if middle >= .87 else None)
        if region:
            margins.append({'page': number, 'region': region, 'text': line['text'],
                            'bbox': line['bbox'], 'font_sizes_pt': line['font_sizes_pt'],
                            'relative_center_y': round(middle, 5)})
    images = []
    for image in page.get_image_info(hashes=False, xrefs=False):
        box = fitz.Rect(image['bbox'])
        clipped = box & bounds
        fraction = max(0, clipped.width)*max(0, clipped.height)/max(bounds.get_area(), 1)
        images.append({'bbox': rounded_box(box), 'pixel_size': [image['width'], image['height']],
                       'page_area_fraction': round(fraction, 5)})
    drawings = page.get_drawings()
    cluster_method = 'pymupdf_cluster_drawings'
    cluster_warning = None
    try:
        clusters = page.cluster_drawings(drawings=drawings)
    except (AttributeError, TypeError, RuntimeError, ValueError) as exc:
        # Expose unmerged rectangles rather than falsely label them as figures.
        clusters = [drawing['rect'] for drawing in drawings if drawing.get('rect')]
        cluster_method = 'individual_drawing_rectangles'
        cluster_warning = f'Clustering unavailable ({type(exc).__name__}); rectangles are unmerged.'
    clusters = [rounded_box(box) for box in clusters if all(math.isfinite(float(v)) for v in box)]
    blank_check = None
    if count:
        classification = 'text_layer_present'
    elif images or drawings:
        classification = 'visual_only'
    else:
        blank_check = check_blank_render(page)
        classification = 'blank_candidate' if blank_check['blank_candidate'] else 'visual_only'
    largest_raster = max((image['page_area_fraction'] for image in images), default=0)
    sparse_raster = count < 60 and largest_raster >= .65
    record = {
        'page': number, 'width_pt': round(bounds.width, 3), 'height_pt': round(bounds.height, 3),
        'rotation_degrees': page.rotation, 'render_size_pt': [page.rect.width, page.rect.height],
        'classification': classification, 'non_whitespace_characters': count,
        'text_line_count': len(lines), 'ocr_review_candidate': sparse_raster,
        'ocr_candidate_reason': 'Sparse text and a large raster may be a scan, cover or mixed page.' if sparse_raster else None,
        'raster_occurrences': images, 'vector_drawing_count': len(drawings),
        'vector_regions': {'method': cluster_method, 'bboxes': clusters, 'warning': cluster_warning},
        'first_text_lines': lines[:4], 'last_text_lines': lines[-4:],
        'font_summary': [{'font': font, 'size_pt': size, 'characters': amount}
                         for (font, size), amount in fonts.most_common(10)],
    }
    if blank_check:
        record['visible_blank_check'] = blank_check
    return record


def write_json(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.inventory-', suffix='.json', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(content, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--render-dir', type=Path)
    parser.add_argument('--sample-pages', help='Explicit 1-based selections, e.g. 1,3,5-7')
    args = parser.parse_args()
    if bool(args.render_dir) != bool(args.sample_pages):
        parser.error('--render-dir and --sample-pages must be supplied together.')
    source = args.input.expanduser().resolve(strict=True)
    output = source_safe_target(args.output, source)
    with fitz.open(source) as pdf:
        if not pdf.is_pdf:
            raise ValueError('The input must be a PDF.')
        if pdf.needs_pass:
            raise ValueError('The PDF is encrypted. Supply an authorized unlocked working copy.')
        selection = selected_pages(args.sample_pages, len(pdf)) if args.sample_pages else []
        margins, pages, renders = [], [], []
        for number, page in enumerate(pdf, 1):
            pages.append(inspect_page(page, number, margins))
            if number in selection:
                destination = source_safe_target(args.render_dir / f'page_{number:04d}.png', source)
                if destination == output:
                    raise ValueError('Inventory output must not collide with a rendered page.')
                destination.parent.mkdir(parents=True, exist_ok=True)
                page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False).save(destination)
                renders.append({'page': number, 'path': str(destination)})
        counts = collections.Counter(page['classification'] for page in pages)
        result = {
            'schema_version': '1.0.0', 'source_filename': source.name,
            'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'coordinate_system': 'Unrotated PDF page points; origin top-left; bbox=[x0,y0,x1,y1]. Rendering honors page rotation.',
            'limitations': [
                'This is an inventory, not an OCR or conversion result. All classifications are review candidates.',
                'Margin repetition and page-number patterns do not authorize removing text. Preserve footnotes and cover content.',
                'Raster occurrences and vector regions may be decorations, page scans or parts of one figure; they are not final figure crops.',
                'Text snippets are not canonical reading order; text rise, columns and rotated text require layout-aware processing.',
                'Blank candidates were visually sampled at thumbnail resolution and must be reviewed when exact emptiness matters.',
            ],
            'summary': {'page_count': len(pdf), 'classifications': dict(counts),
                        'non_whitespace_characters': sum(p['non_whitespace_characters'] for p in pages),
                        'raster_occurrences': sum(len(p['raster_occurrences']) for p in pages),
                        'vector_drawings': sum(p['vector_drawing_count'] for p in pages),
                        'ocr_review_pages': [p['page'] for p in pages if p['ocr_review_candidate']],
                        'blank_candidate_pages': [p['page'] for p in pages if p['classification'] == 'blank_candidate']},
            'margin_candidates': repeated_margins(margins, len(pdf)),
            'pages': pages, 'sample_renders': renders,
        }
    write_json(output, result)
    print(json.dumps({'output': str(output), 'summary': result['summary'],
                      'margin_candidate_groups': len(result['margin_candidates']),
                      'rendered_pages': selection}, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(f'Inspection failed: {error}', file=sys.stderr)
        sys.exit(1)
