#!/usr/bin/env python3
"""Validate a canonical PDF-to-Markdown/JSON bundle and optionally package it.

Uses only the Python standard library. This checks structural consistency and
portable assets, not OCR accuracy, mathematical meaning, or visual fidelity.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile
from html.parser import HTMLParser
import zipfile


def integer(value, minimum=0):
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def file_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def same_file(a, b):
    if a.resolve() == b.resolve():
        return True
    return a.exists() and b.exists() and os.path.samefile(a, b)


class HTMLImages(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.paths = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'img':
            values = dict(attrs)
            self.paths.append(values.get('src', ''))


def image_paths(markdown):
    """Read direct image links; canonical output uses simple relative filenames."""
    markdown = re.sub(r'<!--.*?-->', '', markdown, flags=re.DOTALL)
    visible, fence = [], None
    for line in markdown.splitlines():
        match = re.match(r'^ {0,3}(`{3,}|~{3,})', line)
        if match:
            marker = match.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            continue
        if fence is None:
            visible.append(line)
    markdown = re.sub(r'(`+).*?\1', '', '\n'.join(visible))
    # Parentheses/spaces in image filenames must use <...> destinations. Reference
    # style images are intentionally outside the canonical bundle format.
    starts = list(re.finditer(r'!\[(?:\\.|[^\]\\\n])*\]', markdown))
    pattern = re.compile(
        r'!\[(?:\\.|[^\]\\\n])*\]\(\s*'
        r'(?:<([^>\n]+)>|([^\s()]+))'
        r'(?:\s+["\'][^\n]*?["\'])?\s*\)'
    )
    matches = list(pattern.finditer(markdown))
    paths = [m.group(1) or m.group(2) for m in matches]
    parser = HTMLImages()
    parser.feed(markdown)
    paths.extend(parser.paths)
    return paths, len(starts) - len(matches)


class Validator:
    def __init__(self, data, markdown, root):
        self.data = data
        self.markdown = markdown
        self.root = root.resolve()
        self.errors = []
        self.warnings = []
        self.asset_files = {}
        self.counts = {}
        self.dimensions = {}
        self.page_count = 0

    def error(self, message):
        self.errors.append(message)

    def path(self, value, label):
        if not isinstance(value, str) or not value:
            self.error(f'{label}: a nonempty relative asset path is required')
            return None
        relative = PurePosixPath(value)
        if (relative.is_absolute() or '..' in relative.parts or
                any(c in value for c in ('\\', ':', '?', '#', '\x00')) or
                str(relative) != value or len(relative.parts) < 2 or relative.parts[0] != 'images'):
            self.error(f'{label}: use a normalized images/... relative path')
            return None
        local = self.root.joinpath(*relative.parts)
        try:
            local.resolve().relative_to(self.root)
        except (ValueError, OSError, RuntimeError):
            self.error(f'{label}: path escapes the output directory (possibly through a symlink)')
            return None
        if not local.is_file() or local.stat().st_size == 0:
            self.error(f'{label}: asset is missing, empty, or not a regular file')
            return None
        return local

    def page(self, value, label):
        if not integer(value, 1) or value > self.page_count:
            self.error(f'{label}: page must be within 1..document.page_count')
            return False
        return True

    def bbox(self, value, label, page=None):
        if (not isinstance(value, list) or len(value) != 4 or
                any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in value)):
            self.error(f'{label}: bbox must contain four finite numbers')
            return
        x0, y0, x1, y1 = value
        if x0 < 0 or y0 < 0 or x1 <= x0 or y1 <= y0:
            self.error(f'{label}: bbox must have nonnegative origin and positive width/height')
        if page in self.dimensions:
            width, height = self.dimensions[page]
            if x1 > width + .1 or y1 > height + .1:
                self.error(f'{label}: bbox exceeds the declared page dimensions')

    def table(self, block, label):
        rows = block.get('rows')
        height = block.get('row_count')
        width = block.get('column_count')
        if rows is not None:
            if not isinstance(rows, list) or not rows or any(not isinstance(r, list) for r in rows):
                self.error(f'{label}: rows must be a nonempty array of row arrays')
                return
            actual_width = len(rows[0])
            if actual_width == 0 or any(len(r) != actual_width for r in rows):
                self.error(f'{label}: rows must be rectangular; use null for covered merged cells')
                return
            if height is not None and height != len(rows):
                self.error(f'{label}: row_count does not match rows')
            if width is not None and width != actual_width:
                self.error(f'{label}: column_count does not match rows')
            height, width = len(rows), actual_width
        for name, dimension in [('row_count', height), ('column_count', width)]:
            if dimension is not None and not integer(dimension, 1):
                self.error(f'{label}: {name} must be a positive integer')
        cells = block.get('cells')
        if cells is None:
            return
        if not isinstance(cells, list):
            self.error(f'{label}: cells must be an array')
            return
        occupied = set()
        for i, cell in enumerate(cells):
            cell_label = f'{label}.cells[{i}]'
            if not isinstance(cell, dict):
                self.error(f'{cell_label}: expected an object')
                continue
            row, col = cell.get('row'), cell.get('column')
            rowspan, colspan = cell.get('rowspan', 1), cell.get('colspan', 1)
            if not (integer(row) and integer(col) and integer(rowspan, 1) and integer(colspan, 1)):
                self.error(f'{cell_label}: row/column must be zero-based integers and spans positive integers')
                continue
            if ((integer(height, 1) and row + rowspan > height) or
                    (integer(width, 1) and col + colspan > width)):
                self.error(f'{cell_label}: merged cell extends beyond table dimensions')
                continue
            # Avoid expanding unbounded, malformed spans.
            if rowspan * colspan > 1000000:
                self.error(f'{cell_label}: unreasonable merged-cell area')
                continue
            coverage = {(r, c) for r in range(row, row + rowspan) for c in range(col, col + colspan)}
            if coverage & occupied:
                self.error(f'{cell_label}: overlaps another cell')
            occupied.update(coverage)
            if 'bbox' in cell:
                self.bbox(cell['bbox'], cell_label, block.get('page_start'))

    def run(self):
        if not isinstance(self.data, dict):
            self.error('JSON root must be an object')
            return
        document = self.data.get('document')
        if not isinstance(document, dict) or not integer(document.get('page_count'), 1):
            self.error('document.page_count must be a positive integer')
            return
        self.page_count = document['page_count']
        blocks, assets = self.data.get('blocks'), self.data.get('assets')
        if not isinstance(blocks, list) or not blocks or not isinstance(assets, list):
            self.error('blocks must be a nonempty array and assets an array')
            return
        page_records = self.data.get('pages', [])
        if isinstance(page_records, list):
            for item in page_records:
                if isinstance(item, dict) and integer(item.get('page'), 1):
                    w, h = item.get('width_pt'), item.get('height_pt')
                    if all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0 for v in [w, h]):
                        self.dimensions[item['page']] = (w, h)
        asset_by_id, asset_by_path = {}, {}
        for i, asset in enumerate(assets):
            label = f'assets[{i}]'
            if not isinstance(asset, dict):
                self.error(f'{label}: expected an object')
                continue
            asset_id, relative = asset.get('asset_id'), asset.get('path')
            if not isinstance(asset_id, str) or not asset_id or asset_id in asset_by_id:
                self.error(f'{label}: asset_id must be nonempty and unique')
            else:
                asset_by_id[asset_id] = asset
            path = self.path(relative, label)
            if isinstance(relative, str):
                if relative in asset_by_path:
                    self.error(f'{label}: duplicate asset path')
                asset_by_path[relative] = asset
            if path:
                self.asset_files[relative] = path
                digest = asset.get('sha256')
                if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', digest) or file_hash(path) != digest.lower()):
                    self.error(f'{label}: sha256 is invalid or does not match the file')
            if 'page' in asset:
                self.page(asset['page'], label)
            if 'bbox' in asset:
                self.bbox(asset['bbox'], label, asset.get('page'))
            if asset.get('block_type') == 'formula' or asset.get('kind') == 'formula':
                self.error(f'{label}: formulas must not be delivered as image assets')

        block_ids, used_asset_ids, block_markdown = set(), set(), []
        type_counts = collections.Counter()
        for i, block in enumerate(blocks):
            label = f'blocks[{i}]'
            if not isinstance(block, dict):
                self.error(f'{label}: expected an object')
                continue
            identifier = block.get('id')
            if not isinstance(identifier, str) or not identifier or identifier in block_ids:
                self.error(f'{label}: id must be nonempty and unique')
            else:
                block_ids.add(identifier)
                label = identifier
            kind = block.get('type')
            if not isinstance(kind, str) or not kind:
                self.error(f'{label}: type must be a nonempty string')
                kind = 'invalid'
            type_counts[kind] += 1
            for key in ['text', 'markdown']:
                if not isinstance(block.get(key), str):
                    self.error(f'{label}: {key} must be a string')
            if isinstance(block.get('markdown'), str):
                block_markdown.append(block['markdown'])
            sources = block.get('source')
            source_pages = []
            if not isinstance(sources, list) or not sources:
                self.error(f'{label}: source must contain at least one page location')
            else:
                for j, source in enumerate(sources):
                    source_label = f'{label}.source[{j}]'
                    if not isinstance(source, dict):
                        self.error(f'{source_label}: expected an object')
                        continue
                    if self.page(source.get('page'), source_label):
                        source_pages.append(source['page'])
                    if 'bbox' in source:
                        self.bbox(source['bbox'], source_label, source.get('page'))
            start, end = block.get('page_start'), block.get('page_end')
            self.page(start, f'{label}.page_start')
            self.page(end, f'{label}.page_end')
            if source_pages and (start != min(source_pages) or end != max(source_pages)):
                self.error(f'{label}: page_start/page_end do not match source locations')
            if kind == 'formula':
                latex, display = block.get('latex'), block.get('display')
                if not isinstance(latex, str) or not latex.strip():
                    self.error(f'{label}: formula latex must be nonempty')
                elif display not in ['block', 'inline']:
                    self.error(f'{label}: formula display must be block or inline')
                else:
                    expected = '$$\n' + latex.strip() + '\n$$' if display == 'block' else '$' + latex.strip() + '$'
                    if not isinstance(block.get('markdown'), str) or block['markdown'].strip() != expected:
                        self.error(f'{label}: formula Markdown must render its exact LaTeX using native math delimiters')
                if block.get('asset_id') is not None or block.get('path') is not None:
                    self.error(f'{label}: formula must not have an image asset_id or path')
            elif 'asset_id' in block or 'path' in block or kind == 'image':
                asset = asset_by_id.get(block.get('asset_id')) if isinstance(block.get('asset_id'), str) else None
                if asset is None or block.get('path') != asset.get('path'):
                    self.error(f'{label}: asset_id/path must identify the same declared image asset')
                else:
                    used_asset_ids.add(block['asset_id'])
            if kind == 'table':
                self.table(block, label)
            if kind == 'heading' and (not integer(block.get('level'), 1) or block['level'] > 6):
                self.error(f'{label}: heading level must be within 1..6')
            if kind == 'paragraph' and re.fullmatch(r'\s*(?:第\s*)?\d+(?:\s*页)?\s*', block.get('text', '')):
                self.warnings.append(f'{label}: numeric-only paragraph; inspect whether it is a page number, do not delete automatically')
        expected_markdown = '\n\n'.join(block_markdown).rstrip('\r\n')
        if self.markdown is not None and self.markdown.rstrip('\r\n') != expected_markdown:
            self.error('Markdown does not equal block.markdown values joined in document order with blank lines')
        links, unsupported = image_paths(expected_markdown if self.markdown is None else self.markdown)
        if unsupported:
            self.error('Markdown contains unsupported or malformed image destinations; use direct relative images/... links')
        for relative in links:
            if relative not in asset_by_path:
                self.error(f'Markdown image is absent from assets: {relative}')
                self.path(relative, 'Markdown image')
        for asset_id, asset in asset_by_id.items():
            if asset_id not in used_asset_ids or asset.get('path') not in links:
                self.error(f'{asset_id}: unreferenced asset; remove it or include the corresponding content block and Markdown image')
        if isinstance(page_records, list):
            for item in page_records:
                if isinstance(item, dict) and isinstance(item.get('block_ids'), list):
                    if any(not isinstance(b, str) or b not in block_ids for b in item['block_ids']):
                        self.error('pages contains an unknown block_id')
        self.counts = {'pages': self.page_count, 'blocks': len(blocks),
                       'block_types': dict(type_counts), 'assets': len(assets),
                       'markdown_image_references': len(links)}


def retained_asset_files(paths, validator):
    """Collect the files to copy, without inspecting the preserved page content."""
    files = dict(validator.asset_files)
    for path in paths:
        if isinstance(path, str) and path in files:
            continue
        local = validator.path(path, 'full JSON asset')
        if local is not None:
            files[path] = local
    return files


def full_markdown_errors(body, markdown, delivered):
    """Check that full Markdown keeps the reviewed body in order and links only delivered images."""
    errors = []
    chapter = '\n\n'.join(b['markdown'] for b in body['blocks']).rstrip('\r\n')
    if f'\n\n{chapter}\n\n' not in '\n\n' + markdown.rstrip('\r\n') + '\n\n':
        errors.append('Full Markdown does not contain the body blocks in source order')
    # Raw front and back matter may quote image syntax; only bundle links are ours.
    links, _ = image_paths(markdown)
    for link in links:
        if link.startswith('images/') and link not in delivered:
            errors.append(f'Full Markdown image is not delivered: {link}')
    return errors


def body_scope_errors(body, source):
    """Check the reviewed body index and common provenance without inspecting raw blocks."""
    from native_views import block_in_body

    if not isinstance(source, dict):
        return ['Full JSON requires document metadata']
    errors = []
    document = body['document']
    for key in ('source_filename', 'source_sha256', 'page_count', 'source_format',
                'pagination', 'render_sha256', 'coordinate_system'):
        if document.get(key) != source.get(key):
            errors.append(f'document.{key} differs between body and full JSON')
    count = document['page_count']
    scope = document.get('content_scope', {})
    if not isinstance(scope, dict) or scope.get('mode') not in ('body', 'pages'):
        return errors + ['Body JSON requires a body or explicit page scope']
    first, last = scope.get('first_page'), scope.get('last_page')
    if not (integer(first, 1) and integer(last, first) and last <= count):
        return errors + ['Body JSON has an invalid physical page range']
    top = scope.get('first_page_body_top_pt', 0)
    if (not isinstance(top, (int, float)) or isinstance(top, bool)
            or not math.isfinite(top) or top < 0):
        return errors + ['Body JSON has an invalid first-page boundary']
    pages = body.get('pages')
    if not isinstance(pages, list) or len(pages) != count:
        return errors + ['Body JSON needs one page index per physical page']
    expected_ids = collections.defaultdict(list)
    for block in body['blocks']:
        if not block_in_body(block, scope):
            errors.append(f"Body block {block['id']} lies outside the selected body range")
        for number in {s['page'] for s in block['source']}:
            expected_ids[number].append(block['id'])
    for number, page in enumerate(pages, 1):
        if (not isinstance(page, dict) or page.get('page') != number
                or page.get('block_ids') != expected_ids[number]):
            errors.append(f'Body JSON has an inconsistent block index on page {number}')
            break
        if bool(page.get('excluded')) != (not first <= number <= last):
            errors.append(f'Body JSON has an inconsistent exclusion on page {number}')
            break
    return errors


def atomic_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', prefix='.' + path.name + '.', dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        os.replace(temp, path)
    finally:
        if temp is not None and temp.exists():
            temp.unlink()


def atomic_zip(path, files):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.' + path.name + '.', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for name, source in sorted(files.items()):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                with source.open('rb') as incoming, archive.open(info, 'w') as outgoing:
                    shutil.copyfileobj(incoming, outgoing)
        with zipfile.ZipFile(temporary) as archive:
            if archive.testzip() is not None:
                raise ValueError('ZIP integrity verification failed')
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', required=True, type=Path, dest='json_path')
    parser.add_argument('--full-json', type=Path, help='Full-document companion, defaults to adjacent <stem>.full.json')
    parser.add_argument('--markdown', required=True, type=Path)
    parser.add_argument('--full-markdown', type=Path, help='Full-text Markdown, defaults to adjacent <stem>.full.md')
    parser.add_argument('--scope', choices=['body', 'full'], default='body', help='Scope of the delivered Markdown')
    parser.add_argument('--zip', type=Path, dest='zip_path')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.json_path.read_text(encoding='utf-8'))
        markdown = args.markdown.read_text(encoding='utf-8')
        full_path = args.full_json
        if full_path is None:
            candidate = args.json_path.with_suffix('.full.json')
            if candidate.is_file():
                full_path = candidate
        full_md_path = args.full_markdown
        if full_md_path is None and full_path is not None:
            candidate = args.json_path.with_suffix('.full.md')
            if candidate.is_file():
                full_md_path = candidate
        validator = Validator(data, markdown if not full_path or args.scope == 'body' else None, args.json_path.parent)
        if args.json_path.parent.resolve() != args.markdown.parent.resolve():
            validator.error('Markdown and JSON must share one output directory')
        if same_file(args.json_path, args.markdown):
            validator.error('Markdown and JSON must be separate files')
        validator.run()
        files = {args.json_path.name: args.json_path, args.markdown.name: args.markdown, **validator.asset_files}
        full_counts = None
        if full_md_path is not None and full_path is None:
            validator.error('Full Markdown requires the full JSON companion')
        if full_path is not None:
            full = json.loads(full_path.read_text(encoding='utf-8'))
            if full_path.parent.resolve() != args.json_path.parent.resolve():
                validator.error('Body and full JSON must share one output directory')
            if any(same_file(full_path, path) for path in (args.json_path, args.markdown)):
                validator.error('Full JSON must be separate from body JSON and Markdown')
            if not isinstance(full, dict):
                raise ValueError('Full JSON must be an object')
            paths = [asset['path'] for asset in full['assets']]
            if args.scope == 'full' or full_md_path is not None:
                paths.extend(data.get('markdown_assets', []))
            if args.scope == 'full':
                if not validator.errors:
                    chapter = '\n\n'.join(b['markdown'] for b in data['blocks']).rstrip('\r\n')
                    if f'\n\n{chapter}\n\n' not in '\n\n' + markdown.rstrip('\r\n') + '\n\n':
                        validator.error('Full Markdown does not contain the body blocks in source order')
            retained = retained_asset_files(paths, validator)
            files.update(retained)
            if full_md_path is not None:
                if full_md_path.parent.resolve() != args.json_path.parent.resolve():
                    validator.error('Full Markdown must share the output directory')
                if any(same_file(full_md_path, path) for path in (args.json_path, args.markdown, full_path)):
                    validator.error('Full Markdown must be a separate file')
                if not validator.errors:
                    validator.errors.extend(full_markdown_errors(
                        data, full_md_path.read_text(encoding='utf-8'), retained))
                files[full_md_path.name] = full_md_path
            full_counts = {'pages': full['document']['page_count'], 'blocks': len(full['blocks']),
                           'assets': len(full['assets'])}
            if not validator.errors:
                validator.errors.extend(body_scope_errors(data, full['document']))
            files[full_path.name] = full_path
        protected = [args.json_path, args.markdown, *files.values()]
        safe_report = True
        for label, target in [('ZIP', args.zip_path), ('report', args.report)]:
            if target is not None and any(same_file(target, source) for source in protected):
                validator.error(f'{label} output must not overwrite an input document or asset')
                if label == 'report':
                    safe_report = False
        if args.zip_path and args.report and same_file(args.zip_path, args.report):
            validator.error('ZIP and report must use different output paths')
            safe_report = False
        report = {'ok': not validator.errors, 'counts': validator.counts,
                  'errors': validator.errors, 'warnings': validator.warnings,
                  'scope': 'Structural consistency and asset portability only; visually verify source fidelity, OCR, formulas, and header/footer removal separately.'}
        if full_counts is not None:
            report['full_counts'] = full_counts
        if report['ok'] and args.zip_path:
            atomic_zip(args.zip_path, files)
            report['zip'] = {'filename': args.zip_path.name, 'entries': len(files),
                             'sha256': file_hash(args.zip_path)}
        if args.report and safe_report:
            atomic_json(args.report, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report['ok'] else 1
    except (OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile) as error:
        print(json.dumps({'ok': False, 'errors': [str(error)]}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
