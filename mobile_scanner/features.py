"""Identify observed UI operations separately from the exact anchors used for replay."""

import re

from .android import short_id
from .ui import COMMON_NAV, ITEM_LABEL, label_for, template, title_tokens


WEEKDAY = re.compile(
    r"^[월화수목금토일]요(?:일)?|(?<![a-z])(?:mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|"
    r"thu(?:rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)(?![a-z])",
    re.I,
)
MODE = re.compile(r"(?:^|_)(?:dialog|modal|sheet|empty|locked|preview|paywall|error)(?:_|$)", re.I)
RETURN_LABELS = {
    "뒤로",
    "뒤로가기",
    "뒤로 가기",
    "이전 화면",
    "닫기",
    "취소",
    "back",
    "go back",
    "navigate up",
    "close",
    "cancel",
    "dismiss",
}
RETURN_HASHES = {
    short_id(v) for label in RETURN_LABELS for v in (label, label.capitalize(), label.title())
}


def item_tokens(action):
    tokens = set(action.get("target_tokens", ()))
    match = ITEM_LABEL.search(action.get("name", ""))
    if match:
        tokens.update(title_tokens([match[1]]))
        tokens.add(short_id(match[1].strip()))
    return tokens


def operation(action):
    name, rid, kind = action["name"], action.get("id", ""), action["kind"]
    if kind == "work" and action.get("role") == "section":
        return ("section", "회차·챕터 열람")
    if kind == "work" or ITEM_LABEL.search(name):
        return ("item", "콘텐츠 상세")
    if kind in ("tab", "filter") and WEEKDAY.search(name):
        return ("weekday", WEEKDAY.sub("{요일}", name).strip())
    if (
        kind in ("scroll", "back", "dismiss")
        or name.casefold() in RETURN_LABELS
        or action.get("label_key") in RETURN_HASHES
    ):
        return ("movement", kind)
    # Common labels may appear on several entry surfaces with different resource IDs.
    if COMMON_NAV.fullmatch(name) and name.casefold() not in {
        "더보기",
        "전체보기",
        "전체 보기",
        "more",
        "details",
    }:
        return ("open", name.casefold())
    return (kind, rid, name)


def state_parts(anchor):
    activity, _, suffix = anchor.partition(" / ")
    selected = suffix.rsplit(" #", 1)[0]
    return activity, [] if selected == "화면" else selected.split(" · ")


def selected_bottom_tab(action, landing):
    """A tab selected on the same concrete landing can have different selectors at entry."""
    if action["kind"] != "tab" or action.get("group") != "bottom" or operation(action)[0] == "item":
        return None
    name = action["name"]
    if name in state_parts(landing)[1]:
        return (name, landing)
    return None


def surface(anchor, *, tokens=(), inherited=(), modes=(), headings=()):
    activity, labels = state_parts(anchor)
    selected = sorted(
        {
            WEEKDAY.sub("{요일}", label)
            for label in labels
            if label not in inherited
            and not (
                tokens
                and (
                    short_id(label.replace("\u200b", "").replace("\u00ad", "")) in tokens
                    or set(title_tokens([label])) & set(tokens)
                )
            )
        }
    )
    # Anonymous screens without structural evidence keep their exact observed anchor.
    identity = selected or list(headings) or (["item"] if tokens else [anchor])
    return short_id([activity, identity, sorted(modes)])


def observe_surface(screen, action=None, parent=None, parent_context=None):
    _, labels = state_parts(screen.key)
    context = {}
    if parent is not None and action:
        if operation(action)[0] == "item":
            context = {
                "tokens": sorted(item_tokens(action)),
                "inherited": sorted(
                    {label for label in labels if label in state_parts(parent.key)[1]}
                    | {
                        screen.anchor_label(n)
                        for n in screen.selected
                        if screen.nav_group(n) == "bottom"
                    }
                ),
            }
        elif screen.activity == parent.activity:
            context = dict(parent_context or {})
    tokens = context.get("tokens", [])
    headings = sorted(
        {
            WEEKDAY.sub("{요일}", label_for(n))
            for n in screen.nodes
            if screen.heading_node(n) and not (set(title_tokens([label_for(n)])) & set(tokens))
        }
    )
    modes = sorted({rid for rid in screen.raw_ids if MODE.search(rid)})
    overlay = any(re.search(r"dialog|modal|sheet", rid, re.I) for rid in modes)
    if overlay and parent is not None:
        if not (parent_context or {}).get("overlay_host"):
            context["overlay_host"] = (parent_context or {}).get("surface", parent.key)
        else:
            context["overlay_host"] = parent_context["overlay_host"]
        modes.append(short_id(sorted({operation(a) for a, _ in screen.items.values()})))
    else:
        context.pop("overlay_host", None)
    # Headings disambiguate modes sharing selected tabs. Row titles are fixture values.
    if headings:
        modes.append(short_id(headings))
    signature = surface(
        screen.key, tokens=tokens, inherited=context.get("inherited", ()), headings=headings, modes=modes
    )
    context["surface"] = signature
    return context


def feature(action, destination):
    op = operation(action)
    if op[0] == "movement":
        return None
    return short_id(["ui-feature-v1", op, destination])


def feature_name(action):
    op = operation(action)
    if op[0] == "weekday":
        return "요일 선택" + (" · " + op[1].replace("{요일}", "").strip() if op[1] != "{요일}" else "")
    return op[1] if op[0] == "item" else action["name"]


CHOICE_ID = re.compile(
    r"(?:^|_)(?:facet|filter|category|genre|choice|option|chip|region|sort)(?:_|$)", re.I
)


def observed_feature(source, action, dest, context):
    if action.get("role") == "section":
        from .sections import reader_canvas

        canvas = reader_canvas(dest)
        if canvas:
            return feature(action, [dest.activity, canvas.rid]), feature_name(action)
    ordinary = feature(action, context["surface"]), feature_name(action)
    group = action.get("group")
    if (
        not group
        or group == "bottom"
        or action["kind"] not in ("filter", "tab")
        or operation(action)[0] == "weekday"
    ):
        return ordinary
    node = source.resolve(action)
    before = [n for n in source.selected if source.nav_group(n) == group]
    after = [
        n for n in dest.selected if dest.nav_group(n) == group and dest.anchor_label(n) == action["name"]
    ]
    if not node or not before or not after:
        return ordinary
    # Require an observed shared selector or container, plus the actual new selection.
    family = next(
        (
            rid
            for rid in (node.rid, *reversed(node.ancestors))
            if CHOICE_ID.search(rid) and all(rid in (n.rid, *n.ancestors) for n in before + after)
        ),
        None,
    )
    if not family:
        return ordinary
    _, labels = state_parts(dest.key)
    roles = sorted(
        {
            (a["kind"], template(a.get("id", "")), operation(a)[-1] if a["kind"] == "menu" else "")
            for a, _ in dest.items.values()
            if a.get("group") != group
        }
    )
    headings = sorted(
        {label_for(n) for n in dest.nodes if dest.heading_node(n) and label_for(n) != action["name"]}
    )
    modes = sorted(rid for rid in dest.raw_ids if MODE.search(rid))
    shape = [dest.activity, sorted(set(labels) - {action["name"]}), roles, headings, modes]
    return short_id(["choice", source.activity, family, shape]), family + " 선택"
