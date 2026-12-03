"""Small, route-local Maestro selectors captured from the accessibility tree."""

import re

from .android import short_id
from .ui import LANDMARK, PRIVATE, item_binding, label_for, title_tokens
from .comments import comment_screen, PROMPT, MUTATIONS


def safe_text(value):
    return bool(
        value
        and len(value) <= 150
        and "${" not in value
        and not PRIVATE.search(value)
        and not any(ord(c) < 32 and c not in "\n\r\t" for c in value)
    )


def exact(value):
    return r"^\s*" + r"\s+".join(re.escape(v) for v in value.split()) + r"\s*$"


def resource(value):
    return {"id": "^(?:[^:]+:id/)?" + re.escape(value) + "$"}


def node_selector(screen, node, prefer_text=False):
    unique_id = node.rid and screen.raw_ids[node.rid] == 1 and "${" not in node.rid
    if unique_id and not prefer_text:
        return resource(node.rid)
    for label in node.own + node.labels:
        if safe_text(label) and sum(label in n.own for n in screen.nodes) == 1:
            result = {"text": exact(label)}
            if node.rid and label in node.own:
                result.update(resource(node.rid))
            return result
    return None


def state_guards(screen):
    chosen = []

    def add(selector):
        if selector and selector not in chosen:
            chosen.append(selector)

    if comment_screen(screen):
        for n in screen.nodes:
            if screen.visible(n):
                if n.cls == "EditText" and n.rid and screen.raw_ids[n.rid] == 1:
                    add(resource(n.rid))
                for t in n.own:
                    if (
                        t in ("댓글 목록 닫기", "댓글 목록 새로고침")
                        or n.cls == "Button"
                        and MUTATIONS["comment.create"].fullmatch(t)
                        or n.cls == "EditText"
                        and PROMPT.fullmatch(t)
                    ):
                        add({"text": exact(t), **(resource(n.rid) if n.rid else {})})
        if chosen:
            return chosen[:3]

    for n in screen.selected:
        if screen.visible(n) and len(n.labels) <= 4:
            if n.own:
                selector = node_selector(screen, n, prefer_text=True)
                if selector:
                    add({**selector, "selected": True})
                elif n.rid and screen.raw_ids[n.rid] == 1:
                    add({**resource(n.rid), "selected": True})
            elif n.rid and screen.raw_ids[n.rid] == 1:
                add({**resource(n.rid), "selected": True})
            elif safe_text(label_for(n)) and not re.search(r"\s[\d,]+\s*$", label_for(n)):
                add({"selected": True, "containsDescendants": [{"text": exact(label_for(n))}]})
    if chosen:
        return chosen[:3]
    for n in screen.nodes:
        if screen.visible(n) and screen.heading_node(n):
            add(node_selector(screen, n, prefer_text=True))
    if not chosen:
        for n in screen.nodes:
            if screen.visible(n) and n.rid and LANDMARK.search(n.rid) and screen.raw_ids[n.rid] == 1:
                add(resource(n.rid))
    return chosen[:4]


def binding_key(source, action):
    return short_id([source, action])


def capture(store, source, action, dest=None):
    if store is None:
        return
    for s in [source, dest]:
        if s:
            guards = state_guards(s)
            if guards:
                store.setdefault("states", {})[s.key] = guards
    if not action:
        return
    if dest and source.key != dest.key:
        delta = []
        for n in dest.nodes:
            if (
                n.rid
                and n.rid not in source.raw_ids
                and dest.raw_ids[n.rid] == 1
                and dest.visible(n)
                and (LANDMARK.search(n.rid) or dest.heading_node(n))
            ):
                delta.append(resource(n.rid))
        known = {v for n in source.nodes for v in n.own}
        for a, ns in dest.items.values():
            if a["kind"] in ("menu", "filter", "tab") and len(ns) == 1:
                n = ns[0]
                if n.own and n.own[0] not in known and safe_text(n.own[0]) and len(n.own[0]) <= 36:
                    selector = node_selector(dest, n, prefer_text=True)
                    if selector and selector not in delta:
                        delta.append(selector)
        if delta:
            store.setdefault("transitions", {})[binding_key([source.key, dest.key], action)] = delta[:2]
    node = source.resolve(action)
    commands = []
    if action["kind"] == "back":
        commands = ["back"]
    elif node and action["kind"] == "scroll":
        x, y, r, b = node.bounds
        x, r = max(0, x), min(source.width, r)
        y, b = max(0, y), min(source.height, b)
        px = round(50 * (x + r) / source.width)

        def point(frac):
            return f"{px}%,{round(100*(y+(b-y)*frac)/source.height)}%"

        selector = node_selector(source, node)
        if selector:
            commands.append({"assertVisible": selector})
        commands.append({"swipe": {"start": point(0.75), "end": point(0.25), "duration": 360}})
        if dest and source.viewport != dest.viewport:
            old = {v for n in source.nodes if source.visible(n) for v in n.own}
            new = []
            for n in dest.clicks:
                if 0.10 * dest.height < n.bounds[1] < 0.86 * dest.height and any(
                    v not in old for v in n.own
                ):
                    sel = node_selector(dest, n, prefer_text=True)
                    if sel and "text" in sel and sel not in new:
                        new.append(sel)
            if new:
                store.setdefault("views", {})[binding_key(dest.key, dest.viewport)] = new[:2]
    elif node:
        sel = node_selector(source, node, prefer_text=action["kind"] == "work")
        binding = item_binding(node, action)
        if binding:
            sel = {"text": binding[1], **(resource(node.rid) if node.rid else {})}
        if sel:
            commands = [{"tapOn": sel}]
    if commands:
        store.setdefault("actions", {})[binding_key(source.key, action)] = commands
    if dest and action["kind"] == "work":
        for n in dest.nodes:
            if (dest.heading_node(n) or not n.clickable and n.bounds[1] < dest.height * 0.32) and any(
                set(title_tokens([v], allow_label_prefix=False)) & set(action["target_tokens"])
                for v in n.own
                if safe_text(v)
            ):
                selector = node_selector(dest, n, prefer_text=True)
                if selector and "text" in selector:
                    store.setdefault("content", {})[binding_key(dest.key, action)] = selector
                    break
