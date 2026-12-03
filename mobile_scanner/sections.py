"""Accessibility evidence for opening a chapter or episode and identifying its reader."""

import re
import unicodedata

from .android import short_id

PREFIX = re.compile(r"^(?:회차명|장 제목|chapter title|episode title|section title)\s*[:：]?\s+", re.I)
NUMBERED = re.compile(
    r"^(?:(?:chapter|episode|section)\s+\d+\b|(?:\d+부\s*)?제?\d+\s*[화장회](?:\s|$))", re.I
)
RESTRICTED = re.compile(
    r"(?:^|[^a-z])(?:paid|locked|lock|coin|purchase|paywall|preview|ticket|unlock|claim|rent|"
    r"subscription|reward|advertisement)(?:[^a-z]|$)|미리\s*보기|살짝\s*보기|유료|이용권|잠금|이용안내|"
    r"쿠키|결제|광고|대여|구매|충전|무료로\s*받|소장하기",
    re.I,
)
CANVAS = re.compile(
    r"(?:scrollviewer|reader_canvas|reading_surface|document_view|pdf_view|page_canvas|"
    r"reader_page|comic_page|episode_canvas)",
    re.I,
)
READER = re.compile(r"reader|viewer|document|reading", re.I)
TITLE = re.compile(r"(?:^|_)(?:title|heading)(?:_|$)", re.I)


def text_key(value):
    clean = unicodedata.normalize("NFC", value).replace("\u200b", "").replace("\u00ad", "")
    return short_id(" ".join(clean.split()))


def section_title(node):
    if not node.inside_scroll:
        return None
    # A separate title inside a row excludes changing read markers, ratings and dates.
    for value in node.own:
        meta = PREFIX.match(value)
        if meta:
            suffix = value[meta.end() :].strip()
            choices = [
                t.strip()
                for t in node.labels
                if t.strip()
                and (suffix == t.strip() or re.match(re.escape(t.strip()) + r"[\s,|]", suffix))
            ]
            if choices:
                return max(choices, key=len)
    values = node.own
    if not values and re.search(r"(?:chapter|episode|section)_(?:row|item|title)", node.rid, re.I):
        values = node.labels
    return next((t for t in values if NUMBERED.match(t) and len(t) <= 90), None)


def restricted_row(node):
    return any(RESTRICTED.search(v) for v in (*node.ancestors, node.rid, *node.child_ids, *node.labels))


def reader_canvas(screen):
    if not READER.search(screen.activity) and not any(READER.search(r) for r in screen.raw_ids):
        return None
    if any(
        RESTRICTED.search(n.rid) or any(RESTRICTED.search(t) for t in n.own)
        for n in screen.nodes
        if screen.visible(n)
    ):
        return None
    candidates = [
        n
        for n in screen.nodes
        if CANVAS.search(n.rid)
        and screen.raw_ids[n.rid] == 1
        and screen.visible(n)
        and n.own
        and n.bounds[2] - n.bounds[0] >= screen.width * 0.5
        and n.bounds[3] - n.bounds[1] >= screen.height * 0.35
    ]
    return candidates[0] if len(candidates) == 1 else None


def reader_headings(screen):
    return [
        n
        for n in screen.nodes
        if screen.visible(n)
        and n.own
        and not n.inside_scroll
        and not n.clickable
        and (screen.heading_node(n) or TITLE.search(n.rid))
    ]


def can_reveal(screen, canvas):
    x = (max(0, canvas.bounds[0]) + min(screen.width, canvas.bounds[2])) / 2
    y = (max(0, canvas.bounds[1]) + min(screen.height, canvas.bounds[3])) / 2
    return canvas.clickable and not any(
        n is not canvas and n.bounds[0] <= x < n.bounds[2] and n.bounds[1] <= y < n.bounds[3]
        for n in screen.clicks
    )
