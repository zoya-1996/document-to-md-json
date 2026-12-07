"""Turn a run of mathematical-font glyphs on one visual line into inline LaTeX."""
import re
from statistics import median
import unicodedata


MATH_FONT = re.compile(r'math|symbol|stix|cmmi|cmsy|cmex|mt.?extra', re.I)
CJK = re.compile(r'[\u3400-\u9fff]')
_LETTER = re.compile(r'[A-Za-z\u0391-\u03A9\u03B1-\u03C9]')
GREEK = {
    'α':'alpha', 'β':'beta', 'γ':'gamma', 'δ':'delta', 'ε':'epsilon',
    'ζ':'zeta', 'η':'eta', 'θ':'theta', 'ι':'iota', 'κ':'kappa',
    'λ':'lambda', 'μ':'mu', 'ν':'nu', 'ξ':'xi', 'π':'pi', 'ρ':'rho',
    'σ':'sigma', 'τ':'tau', 'υ':'upsilon', 'φ':'phi', 'χ':'chi',
    'ψ':'psi', 'ω':'omega', 'Γ':'Gamma', 'Δ':'Delta', 'Θ':'Theta',
    'Λ':'Lambda', 'Ξ':'Xi', 'Π':'Pi', 'Σ':'Sigma', 'Φ':'Phi', 'Ψ':'Psi',
    'Ω':'Omega', '∞':'infty', '∂':'partial', '∇':'nabla', '∆':'Delta',
}
# Operators are spaced uniformly; the source spacing of a formula is positional.
OPERATORS = {
    '=':'=', '＝':'=', '+':'+', '-':'-', '−':'-', '×':r'\times', '÷':r'\div',
    '·':r'\cdot', '⋅':r'\cdot', '≈':r'\approx', '≠':r'\ne', '≤':r'\le', '≥':r'\ge',
    '→':r'\to', '∝':r'\propto', '∈':r'\in', '<':'<', '>':'>',
}
PREFIX = {'∑':r'\sum', '∏':r'\prod'}
_SAFE = re.compile(r'[A-Za-z0-9()\[\].,/:|!\' ]')


def fold_math(char):
    """Italic mathematical letters (𝑉, 𝜌, ℎ) are the plain letter in a formula."""
    code = ord(char) if len(char) == 1 else 0
    if 0x1D434 <= code <= 0x1D467 or 0x1D6E2 <= code <= 0x1D71B or code == 0x210E:
        return unicodedata.normalize('NFKC', char)
    return char


def has_variable(text):
    """A lone arrow or number set in a mathematical font stays ordinary text."""
    return bool(_LETTER.search(text))


def _tokens(text):
    out = []
    for chunk in re.findall(r'[\u3400-\u9fff]+|.', text):
        if CJK.match(chunk):
            out.append(('ord', r'\text{' + chunk + '}'))
        elif chunk in GREEK:
            out.append(('cmd', '\\' + GREEK[chunk]))
        elif chunk in OPERATORS:
            out.append(('op', OPERATORS[chunk]))
        elif chunk in PREFIX:
            out.append(('big', PREFIX[chunk]))
        elif chunk == '%':
            out.append(('ord', r'\%'))
        elif chunk.isspace():
            continue
        elif _SAFE.fullmatch(chunk):
            out.append(('ord', chunk))
        else:
            return None
    return out


def _join(tokens):
    parts = []
    previous = None
    for kind, value in tokens:
        if kind == 'op':
            # A sign that opens the expression or follows another operator is unary.
            unary = value in ('+', '-') and (previous is None or previous[0] in ('op', 'big')
                                             or previous[1] in ('(', '['))
            parts.append(value if unary else ' ' + value + ' ')
        elif kind == 'script':
            parts.append(value)
        else:
            if previous and previous[0] in ('cmd', 'big'):
                parts.append(' ')  # ends the preceding command name
            parts.append(value)
        previous = (kind, value)
    return re.sub(r' {2,}', ' ', ''.join(parts)).strip()


def run_latex(glyphs):
    """glyphs: [(char, size, baseline)] in reading order. None when not provably linear."""
    chars = [g for g in glyphs if g[0].strip()]
    if not chars:
        return None
    base_size = max(g[1] for g in chars)
    normal = [g for g in chars if g[1] >= .82 * base_size]
    baseline = median(g[2] for g in normal)
    segments = []
    for char, size, y in chars:
        small = size < .82 * base_size
        dy = y - baseline
        if small and (abs(dy) < .065 * base_size or not segments):
            return None
        # An operator typed after a subscript can stay on the subscript's baseline.
        if not small and abs(dy) > (.5 if char in OPERATORS else .33) * base_size:
            return None
        role = ('sub' if dy > 0 else 'sup') if small else 'main'
        if segments and segments[-1][0] == role:
            segments[-1][1] += char
        else:
            segments.append([role, char])
    tokens = []
    for role, value in segments:
        encoded = _tokens(value)
        if encoded is None:
            return None
        if role == 'main':
            tokens.extend(encoded)
        else:
            tokens.append(('script', ('_' if role == 'sub' else '^') + '{' + _join(encoded) + '}'))
    return _join(tokens) or None


_BRIDGE = re.compile(r'[=＝+\-−×÷·⋅/()\[\]0-9.,%<>≈≤≥ ]')
_TAIL = re.compile(r'[=＝≈≤≥<>×÷+\-−]\s*[-+−]?\d[\d.,]*\s*%?')


def inline_math(cells):
    """cells: [(gap, char, size, baseline, is_math)] for one visual line in reading order.

    Returns (markdown, starts_with_formula, ends_with_formula), or None when the
    line has no formula. Operators and numbers set in the text font between two
    mathematical runs belong to the same formula.
    """
    out, flags = [], []
    run, plain, pending = [], [], []

    def emit(cell):
        out.append(cell[0] + cell[1])
        flags.append(False)

    def close():
        if not run:
            return
        tail = pending[:]
        taken = 0
        depth = sum(c[0] == '(' for c in run) - sum(c[0] == ')' for c in run)
        while taken < len(tail) and depth > 0 and tail[taken][1] == ')':
            taken, depth = taken + 1, depth - 1
        rest = ''.join(c[0] + c[1] for c in tail[taken:]).strip()
        if rest and _TAIL.fullmatch(rest):
            taken = len(tail)
        for cell in tail[:taken]:
            run.append((cell[1], cell[2], cell[3]))
            plain.append(cell[0] + cell[1])
        text = ''.join(c[0] for c in run)
        latex = run_latex(run) if has_variable(text) else None
        out.append('$' + latex + '$' if latex else ''.join(plain).strip())
        flags.append(bool(latex))
        run.clear()
        plain.clear()
        pending.clear()
        for cell in tail[taken:]:
            emit(cell)

    for cell in cells:
        gap, char, size, baseline, is_math = cell
        if is_math:
            if run:
                for held in pending:
                    run.append((held[1], held[2], held[3]))
                    plain.append(held[0] + held[1])
                pending.clear()
                plain.append(gap + char)
            else:
                if gap:
                    out.append(' ')
                    flags.append(False)
                plain.append(char)
            run.append((char, size, baseline))
        elif run and (char.isspace() or _BRIDGE.fullmatch(char)):
            pending.append(cell)
        else:
            had_formula = bool(run)
            close()
            if had_formula and gap:
                cell = (' ', *cell[1:])
            emit(cell)
    close()
    if not any(flags):
        return None
    solid = [f for f, piece in zip(flags, out) if piece.strip()]
    return ''.join(out).strip(), solid[0], solid[-1]
