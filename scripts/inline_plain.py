"""Apply one reviewed inline formula to both views of a native text block."""
import re
from difflib import SequenceMatcher
from itertools import accumulate

from native_math import GREEK, OPERATORS, PREFIX, fold_math


_INLINE = re.compile(r'(?<![\\$])\$(?![\s$])((?:\\.|[^\\$\n])+?)(?<!\s)\$(?!\$)')
_TOKEN = re.compile(r'\\[A-Za-z]+|\\.|.', re.DOTALL)
_SYMBOLS = {'\\' + name: char for char, name in GREEK.items()}
_SYMBOLS.update({token: char for char, token in (OPERATORS | PREFIX).items() if token.startswith('\\')})
_SYMBOLS.update({r'\Delta': 'Δ', r'\cdot': '·', r'\leq': '≤', r'\geq': '≥',
                 r'\neq': '≠', r'\rightarrow': '→', r'\left': '', r'\right': ''})
_SYMBOLS.update({'\\' + char: char for char in '%$#_&{}'})


def _plain_formula(latex, match_glyphs=False):
    """Read back simple symbols. Keep structured or unknown TeX lossless in text."""
    if match_glyphs:
        # Native PDF text commonly has baseline order, e.g. x2 for x^{2}.
        latex = re.sub(r'[_^]\{([^{}]+)\}', r'\1', latex)
    parts = []
    for token in _TOKEN.findall(latex):
        if token in _SYMBOLS:
            parts.append(_SYMBOLS[token])
        elif token.startswith('\\') or token in '{}_^$&#':
            return '$' + latex + '$'
        else:
            parts.append(token)
    return ''.join(parts)


def _compact(value):
    return ''.join(fold_math(c) for c in value if not c.isspace())


def _text_span(block, begin, end, match_glyphs=True):
    markdown, text = block['markdown'], block['text']
    if text == markdown:
        return begin, end
    old = markdown[begin:end]
    offsets = [i for i, c in enumerate(text) if not c.isspace()]
    compact = _compact(text)
    # Keep Markdown formatting out of the prose anchors, e.g. the heading marker.
    left = re.sub(r'^(?:#{1,6}|-)\s+', '', markdown[:begin]).rsplit('$', 1)[-1]
    right = markdown[end:].split('$', 1)[0]
    left, right = _compact(left)[-12:], _compact(right)[:12]
    forms = [old, _INLINE.sub(lambda m: _plain_formula(m[1], match_glyphs), old)]
    locations = set()
    for needle in {_compact(form) for form in forms} - {''}:
        at = compact.find(needle)
        while at >= 0:
            stop = at + len(needle)
            if compact.endswith(left, 0, at) and compact.startswith(right, stop):
                locations.add((offsets[at], offsets[stop - 1] + 1))
            at = compact.find(needle, at + 1)
    if len(locations) != 1:
        raise ValueError(f"{block['id']} 无法在 text 中唯一匹配该公式；请用 show 查看整块，"
                         "再用 replace 提交完整且一致的 text 和 markdown。")
    return locations.pop()


def replace_inline(block, find, latex):
    """A find may cover full spans and plain text, or part of a single formula."""
    markdown = block['markdown']
    if block.get('inline_math'):
        raise ValueError(f"{block['id']} 含显式 inline_math 区间，请用 replace 一并校正 "
                         "text、markdown 和 inline_math，保留公式区间与正文的对应关系。")
    start = markdown.index(find)
    stop = start + len(find)
    for match in _INLINE.finditer(markdown):
        if match.end() <= start or stop <= match.start():
            continue
        if start <= match.start() and match.end() <= stop:
            continue
        if match.start(1) <= start and stop <= match.end(1):
            latex = markdown[match.start(1):start] + latex + markdown[stop:match.end(1)]
            start, stop = match.span()
            break
        raise ValueError(f"{block['id']} 的 find 跨越了部分公式，请把两侧的 $ 一起包含在 find 中。")
    a, b = _text_span(block, start, stop)
    text = block['text']
    block.update(text=text[:a] + _plain_formula(latex) + text[b:],
                 markdown=markdown[:start] + '$' + latex + '$' + markdown[stop:])


_MD_TOKEN = re.compile(_INLINE.pattern + r'|.', re.DOTALL)


def sync_replaced_formula(before, after):
    """Mirror formula-only replacements when the caller supplied the old text."""
    if before['text'] != after['text'] or before['type'] != after['type']:
        return
    if after['type'] == 'formula':
        if before['text'] == before.get('latex') and after.get('latex'):
            after['text'] = after['latex']
        return
    if after['type'] not in {'paragraph', 'heading', 'minor_heading', 'caption', 'list_item', 'footnote', 'reference'}:
        return
    old_md, new_md = before['markdown'], after['markdown']
    if not isinstance(new_md, str) or new_md == old_md or '$' not in new_md:
        return
    old, new = ([m[0] for m in _MD_TOKEN.finditer(md)] for md in (old_md, new_md))
    old_pos, new_pos = (list(accumulate(map(len, tokens), initial=0)) for tokens in (old, new))
    # Most replacements change just one formula in a long, otherwise identical block.
    begin = 0
    old_end, new_end = len(old), len(new)
    while begin < min(old_end, new_end) and old[begin] == new[begin]:
        begin += 1
    while old_end > begin and new_end > begin and old[old_end - 1] == new[new_end - 1]:
        old_end -= 1
        new_end -= 1
    changes = []
    diff = SequenceMatcher(None, old[begin:old_end], new[begin:new_end], autojunk=False)
    for op, i, j, k, l in diff.get_opcodes():
        if op == 'equal':
            continue
        formula = _INLINE.fullmatch(new[begin + k]) if l == k + 1 else None
        if op != 'replace' or not formula:
            # General replace also supports independent prose and formatting edits.
            return
        changes.append((old_pos[begin + i], old_pos[begin + j],
                        new_pos[begin + k], new_pos[begin + l], formula[1]))
    updates = []
    for start, stop, new_start, new_stop, latex in changes:
        old_display = _INLINE.sub(lambda m: _plain_formula(m[1]), old_md[start:stop])
        plain = _plain_formula(latex)
        if _compact(plain) == _compact(old_display):
            continue  # A notation-only change needs no rewrite of native text.
        try:
            _text_span(after, new_start, new_stop, match_glyphs=False)
        except ValueError:
            pass
        else:
            continue  # The supplied text already contains the corrected formula.
        try:
            a, b = _text_span(before, start, stop)
        except ValueError:
            # A caller may supply a correct independent rendering of complex TeX,
            # e.g. a stacked fraction as a/b. Only correct a demonstrably old span.
            if plain.startswith('$') and _compact(old_display) not in _compact(before['text']):
                continue
            raise ValueError(f"{after['id']} 的 replace 修改了行内公式，但无法在旧 text 中定位；"
                             "请看原页，将修改后的整块 text 与 markdown 一起提交。") from None
        updates.append((a, b, plain))
    text = after['text']
    boundary = len(text)
    for a, b, plain in sorted(updates, reverse=True):
        if b > boundary:
            raise ValueError(f"{after['id']} 的修订公式在 text 中相互重叠，请提交同步修订后的完整 text。")
        text = text[:a] + plain + text[b:]
        boundary = a
    after['text'] = text
