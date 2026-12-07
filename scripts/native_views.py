"""Locate body blocks from their physical pages and mixed-page boundaries."""


def in_body(page, bbox, scope):
    if not scope["first_page"] <= page <= scope["last_page"]:
        return False
    top = scope.get("first_page_body_top_pt") if page == scope["first_page"] else None
    if top is None:
        return True
    if bbox is None:
        raise ValueError(f"第 {page} 页由目录与正文共用，内容块需要 bbox 才能判定归属")
    # Extracted boxes can be rounded to thousandths of a point.
    return bbox[3] > top + .001


def block_in_body(block, scope):
    sides = {in_body(s["page"], s.get("bbox"), scope) for s in block["source"]}
    if len(sides) != 1:
        raise ValueError(f"内容块 {block.get('id', '')} 跨越正文边界，请按原文分成独立内容块")
    return sides.pop()
