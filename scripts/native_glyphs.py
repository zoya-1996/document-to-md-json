"""Recover characters whose PDF ToUnicode entry is missing or truncated.

Some producers (notably macOS Quartz) write a ToUnicode CMap that maps glyphs
outside the Basic Multilingual Plane to U+FFFD, U+0000 or to the low 16 bits of
the real code point. The embedded font program still carries its own ``cmap``
table, which states exactly which character each glyph draws. Only glyphs whose
extracted value is provably unusable are replaced, and only with the character
the embedded font itself assigns to that glyph.
"""
try:
    import pymupdf as fitz
except ImportError:
    import fitz

from native_math import fold_math


UNKNOWN = '\uFFFD'


class GlyphRepair:
    """Per-document cache of embedded font tables, queried one page at a time."""

    def __init__(self, pdf):
        self.pdf = pdf
        self.tables = {}
        self.repaired = 0
        self.unresolved = 0
        self.fonts = set()

    def _table(self, xref):
        if xref not in self.tables:
            table = None
            try:
                name, _, _, content = self.pdf.extract_font(xref)
                if content:
                    font = fitz.Font(fontbuffer=content)
                    table = {}
                    for code in sorted(font.valid_codepoints()):
                        glyph = font.has_glyph(code)
                        if glyph and not 0xE000 <= code <= 0xF8FF:
                            # Keep the first (lowest) character for a shared glyph.
                            table.setdefault(glyph, code)
            except (RuntimeError, ValueError, TypeError, AttributeError):
                table = None
            self.tables[xref] = table
        return self.tables[xref]

    def _font_xrefs(self, page):
        names = {}
        for xref, _, _, base, *_ in page.get_fonts(full=True):
            names.setdefault(base.split('+')[-1], set()).add(xref)
        return names

    def page_fixes(self, page):
        """Return {(x, y): character} for glyph origins whose text must be replaced."""
        try:
            trace = page.get_texttrace()
        except (RuntimeError, ValueError, AttributeError):
            return {}
        suspects = [span for span in trace
                    if any(c[0] == 0xFFFD or 0xD400 <= c[0] <= 0xDFFF for c in span['chars'])]
        if not suspects:
            return {}
        names = self._font_xrefs(page)
        fixes = {}
        for span in suspects:
            # The trace reports a font name that can be cut short; require one candidate.
            label = span['font']
            xrefs = set()
            for name, found in names.items():
                if name == label or (len(label) >= 20 and name.startswith(label)):
                    xrefs |= found
            table = self._table(next(iter(xrefs))) if len(xrefs) == 1 else None
            for code, glyph, origin, _ in span['chars']:
                broken = code == 0xFFFD
                actual = table.get(glyph) if table else None
                if not broken:
                    # A truncated supplementary-plane value keeps its low 16 bits.
                    if actual is None or actual <= 0xFFFF or actual & 0xFFFF != code:
                        continue
                key = (round(origin[0], 2), round(origin[1], 2))
                if actual is None:
                    # The text layer would otherwise show the glyph number as a letter.
                    fixes[key] = UNKNOWN
                    self.unresolved += 1
                    continue
                fixes[key] = fold_math(chr(actual))
                self.repaired += 1
                self.fonts.add(label)
        return fixes

    def summary(self):
        if not self.repaired and not self.unresolved:
            return None
        return {'repaired_glyphs': self.repaired, 'unresolved_glyphs': self.unresolved,
                'fonts': sorted(self.fonts)}
