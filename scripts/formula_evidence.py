"""Check proposed formula edits against independently available native text."""
import json
import re
import unicodedata
from collections import defaultdict

from native_math import GREEK, OPERATORS, PREFIX
from native_review import GLYPH_ERROR


# Compare printed glyphs, without treating a Greek letter as its Latin lookalike.
_COMMANDS = {name: char for char, name in GREEK.items()}
_COMMANDS.update({tex[1:]: char for char, tex in {**OPERATORS, **PREFIX}.items()
                  if tex.startswith("\\")})
_COMMANDS.update(Delta="Δ", cdot="·", leq="≤", geq="≥", neq="≠", rightarrow="→",
                 leftarrow="←", infty="∞", pm="±", varepsilon="ϵ", varphi="ϕ")
_LAYOUT = {"left", "right", "text", "mathrm", "mathit", "mathnormal", "displaystyle",
           "operatorname", "textstyle", "quad", "qquad", "thinspace", "big", "bigl", "bigr",
           "Big", "Bigl", "Bigr"}
_FUNCTIONS = {"sin", "cos", "tan", "cot", "sec", "csc", "exp", "log", "ln", "lim", "max",
              "min", "sup", "inf", "det", "gcd"}
_TOKEN = re.compile(r"\\([A-Za-z]+)|\\(.)|(\s+|.)", re.DOTALL)
_INLINE = re.compile(r"(?<![\\$])\$(?!\$)((?:\\.|[^\\$\n])+?)\$(?!\$)")
_UNICODE_SCRIPTS = re.compile(r"[⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ]+|[₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎]+")
_LOOKALIKES = ("νv", "ρp", "οo", "ΟO0", "ΙIl1", "κk", "τt", "χx", "υu",
               "ΒB", "ΕE", "ΖZ", "ΗH", "ΚK", "ΜM", "ΝN", "ΡP", "ΤT", "ΧX")
_RAW_TRANSLATION = str.maketrans({"−": "-", "⋅": "·", "∆": "Δ"})
_OVERRIDE_FIELDS = ("item", "block", "before", "after")


class FormulaEvidenceConflict(ValueError):
    def __init__(self, conflicts):
        self.conflicts = conflicts
        self.issue_ids = list(dict.fromkeys(c["item"] for c in conflicts))
        self.block_ids = list(dict.fromkeys(c["block"] for c in conflicts))
        detail = "；".join(f"p{c['page']} {c['item']} / {c['block']}：原文字层「{c['source_text']}」"
                          f"与首稿一致，拟改为「{c['after']}」" for c in conflicts[:5])
        first = conflicts[0]
        confirmation = {**{k: first[k] for k in _OVERRIDE_FIELDS}, "choice": "use_proposed"}
        super().__init__(f"公式修订与原文有冲突。{detail}。请撤回误改，或用 zoom 局部核对。"
                         "仅当原图确实支持新式时，在 formula_overrides 提交相应条目，例如 "
                         + json.dumps(confirmation, ensure_ascii=False))


def _raw(text):
    return "".join(unicodedata.normalize("NFKC", text).translate(_RAW_TRANSLATION).split())


def _tokens(latex):
    # Preserve Unicode script placement before NFKC reduces ₂ and ² to 2.
    def explicit_script(match):
        value = match.group()
        sub = unicodedata.name(value[0]).startswith("SUBSCRIPT")
        return ("_" if sub else "^") + "{" + unicodedata.normalize("NFKC", value) + "}"

    tokens = []
    explicit = _UNICODE_SCRIPTS.sub(explicit_script, latex)
    for word, escaped, literal in _TOKEN.findall(unicodedata.normalize("NFKC", explicit)):
        if word:
            if word in _FUNCTIONS:
                tokens.extend(word)
            elif word not in _LAYOUT:
                tokens.append(_COMMANDS.get(word, "\\" + word))
        elif escaped:
            if escaped not in ",;!:> ":
                tokens.append(escaped)
        elif not literal.isspace() and literal != "~":
            tokens.append(literal.translate(_RAW_TRANSLATION))
    return tokens


def _protected(token):
    return len(token) == 1 and (token.isalnum() or token in "=<>≠≤≥≈+-×÷∈∝→←±·/∞∇∂∑∏")


def _lookalike_shape(latex):
    """Keep exact TeX structure for edits that may be reverted automatically."""
    shape = []
    for token in re.findall(r"\\[A-Za-z]+|\\.|[^\s]", latex):
        char = _COMMANDS.get(token[1:], token) if token.startswith("\\") else token
        shape.append(next((group for group in _LOOKALIKES if char in group), token))
    return shape


def _scripts(tokens):
    # Positions exclude native whitespace and punctuation, so adding a missing
    # bracket to the printed expression does not appear to move its subscripts.
    count, stack, ends = [0], [], {}
    for index, token in enumerate(tokens):
        count.append(count[-1] + int(_protected(token)))
        if token == "{":
            stack.append(index)
        elif token == "}" and stack:
            ends[stack.pop()] = index
    return [(token, count[index+1], count[ends.get(index+1, index+1)+1])
            for index, token in enumerate(tokens[:-1]) if token in ("_", "^")]


def _compare(issue, key, before, after, source, *, inline=False):
    """Return a conflict only when the native layer corroborates this exact span."""
    if not source or GLYPH_ERROR.search(source):
        return None
    old, new = _tokens(before), _tokens(after)
    old_flat = "".join(t for t in old if t not in {"^", "_", "{", "}"})
    raw = _raw(source)
    if inline:
        if (not old_flat or (len(old_flat) == 1 and old_flat not in GREEK)
                or raw.count(old_flat) != 1):
            return None
    elif not old_flat or raw != old_flat:
        return None
    # Native glyphs can omit drawn brackets. Preserve readable punctuation, while
    # permitting a reviewer to add a missing delimiter from the page image.
    punctuation = ".,;:()[]%|!"
    new_print = iter(t for t in new if _protected(t) or t in punctuation)
    keeps_sequence = all(t in new_print for t in old if _protected(t) or t in punctuation)
    if (keeps_sequence and _scripts(old) == _scripts(new)
            and [t for t in old if t.startswith("\\")] == [t for t in new if t.startswith("\\")]
            and [t for t in old if _protected(t)] == [t for t in new if _protected(t)]):
        return None
    # Only pure lookalike substitutions qualify for automatic retention. A change
    # that also moves a subscript, for instance, deserves a view of the source.
    substitutions_only = _lookalike_shape(before) == _lookalike_shape(after)
    return {"item": issue["id"], "page": issue.get("page"), "block": key,
            "before": before, "after": after, "source_text": old_flat if inline else source,
            "safe_to_keep": substitutions_only}


def _by_id(blocks):
    return blocks if isinstance(blocks, dict) else {block["id"]: block for block in blocks}


def _plain_conflict(issue, key, before, after):
    """Protect a native equation printed as ordinary text, including within a heading."""
    source = issue.get("source_text") or ""
    for line in source.splitlines():
        chars = "".join(line.split())
        if (not 3 <= len(chars) <= 512 or not re.search(r"[=＝≈≠≤≥<>∈≡∝]", chars)
                or re.search(r"[\u3400-\u9fff。；！？：]|://", line)
                or any(word not in _FUNCTIONS for word in re.findall(r"[A-Za-z]{3,}", line))):
            continue
        # Match only a whole, uniquely positioned span. Surrounding prose must stay
        # intact to tell what text, if any, the reviewer substituted for the equation.
        pattern = r"(?<![A-Za-z0-9Α-ω])" + r"\s*".join(map(re.escape, chars)) + r"(?![A-Za-z0-9Α-ω])"
        matches = list(re.finditer(pattern, before))
        if len(matches) != 1:
            continue
        match = matches[0]
        prefix, suffix = before[:match.start()], before[match.end():]
        if not after.startswith(prefix) or not after.endswith(suffix) or len(after) < len(prefix) + len(suffix):
            continue
        proposed = after[len(prefix):len(after)-len(suffix)].strip()
        wrapped = _INLINE.fullmatch(proposed)
        if wrapped:
            proposed = wrapped.group(1)
        conflict = _compare(issue, key, match.group(), proposed, line)
        if conflict:
            return conflict
    return None


def _without_heading(block):
    markdown = block["markdown"]
    if block["type"] in ("heading", "minor_heading"):
        return re.sub(r"^#{1,6}\s+", "", markdown)
    return markdown


def check_formula_changes(before_blocks, after_blocks, issues, visual_overrides=()):
    """Check only changed mathematical spans. Callers supply separately verified overrides."""
    before_by_id, after_by_id = _by_id(before_blocks), _by_id(after_blocks)
    by_block = defaultdict(list)
    for issue in issues:
        if issue.get("kind") == "formula":
            for key in issue.get("block_ids", []):
                by_block[key].append(issue)
    allowed = {tuple(o.get(k) for k in _OVERRIDE_FIELDS) for o in visual_overrides
               if isinstance(o, dict) and all(isinstance(o.get(k), str) for k in _OVERRIDE_FIELDS)}
    conflicts = []
    for key, evidence in by_block.items():
        before, after = before_by_id.get(key), after_by_id.get(key)
        if not before or not after or (before["markdown"] == after["markdown"] and before["text"] == after["text"]):
            continue
        if before["type"] == "formula":
            proposed = after["latex"] if after["type"] == "formula" else after["text"]
            wrapped = _INLINE.fullmatch(proposed)
            if wrapped:
                proposed = wrapped.group(1)
            for issue in evidence:
                c = _compare(issue, key, before["latex"], proposed, issue.get("source_text"))
                if c:
                    conflicts.append(c)
                    break
        elif not _INLINE.search(before["markdown"]) and before["type"] in {
                "paragraph", "heading", "minor_heading", "list_item", "footnote", "caption"}:
            fields = ((before["text"], after["text"]), (_without_heading(before), _without_heading(after)))
            for issue in evidence:
                for src, dst in dict.fromkeys(fields):
                    if src != dst and (c := _plain_conflict(issue, key, src, dst)):
                        conflicts.append(c)
                        break
        elif len(evidence) == 1:
            # Match the surrounding prose too. A correction which moves plain
            # digits into math mode cannot be compared span-for-span this way.
            src, dst = _without_heading(before), _without_heading(after)
            if _INLINE.sub("$", src) != _INLINE.sub("$", dst):
                continue
            for old, new in zip(_INLINE.findall(src), _INLINE.findall(dst)):
                if old != new:
                    issue = evidence[0]
                    c = _compare(issue, key, old, new, issue.get("source_text"), inline=True)
                    if c:
                        conflicts.append(c)
    pending = [c for c in conflicts if tuple(c[k] for k in _OVERRIDE_FIELDS) not in allowed]
    if pending:
        raise FormulaEvidenceConflict(pending)
