"""Render a collapsible path trie. Equivalent destinations link across branches."""

from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile

from .android import short_id
from .comments import NAMES
from .engine import replace_file


def render_tree(folder, db, results=None, app="", flows=None):
    results = results or {}
    flows = flows or {}
    root = {"id": "root", "children": {}, "state": db["root"], "count": 0}
    canonical = {(db["root"], None): "root"}
    observed = db.get("control_observations", {})
    endpoints = [(rid, path, None) for rid, path in db["routes"].items()]
    endpoints.extend((None, obs["path"], name) for name, obs in observed.items() if name in NAMES)
    for rid, path, capability in sorted(endpoints, key=lambda item: len(item[1])):
        node = root
        for step in path:
            state = (step["to"], step.get("viewport"))
            edge = short_id([step["action"], state])
            children = node["children"]
            if edge not in children:
                anchor = "r-" + short_id([node["id"], edge])
                children[edge] = {
                    "id": anchor,
                    "state": state[0],
                    "view": state[1],
                    "name": step["action"]["name"],
                    "children": {},
                    "count": 0,
                    "link": canonical.get(state),
                }
                canonical.setdefault(state, anchor)
            node = children[edge]
            node["count"] += bool(rid)
        if rid:
            node.setdefault("routes", []).append(rid)
        elif capability:
            node.setdefault("controls", []).append(capability)

    unknown_source = 0
    tasks = [(t, "탐색 대기") for t in db.get("pending", [])]
    tasks.extend(
        (t, "전이 미확인 · " + t["reason"].split(":", 1)[0]) for t in db.get("failures", {}).values()
    )
    for task, status in tasks:
        node = root
        if "path" not in task:
            unknown_source += 1
            continue
        for step in task["path"]:
            edge = short_id([step["action"], (step["to"], step.get("viewport"))])
            node = node["children"].get(edge)
            if node is None:
                break
        if node is None or node["state"] != task.get("source", task.get("from")):
            unknown_source += 1
            continue
        node.setdefault("candidates", []).append((task["action"]["name"], status))

    def candidates(node):
        entries = node.get("candidates", [])
        if not entries:
            return ""
        rows = "".join(
            f'<li>{escape(name)} <span class="meta">{escape(status)}</span></li>'
            for name, status in entries
        )
        return f'<details class="frontier"><summary>미확인 후보 {len(entries)}개</summary><ul>{rows}</ul></details>'

    labels = {"MATCHED": "재생 일치", "DIVERGED": "목적지 불일치", "UNVERIFIED": "재생 미확인"}

    def terminal_controls(node):
        rows = []
        for key in node.get("controls", []):
            stage = "입력란 확인" if observed[key]["stage"] == "EDITOR_VISIBLE" else "버튼 표시 확인"
            rows.append(
                f'<li id="{key}"><strong>{NAMES[key]}</strong> <span class="meta">{stage}</span> '
                f'<a href="maestro-flows/observations/{key}.yaml">YAML</a></li>'
            )
        return "<ul>" + "".join(rows) + "</ul>" if rows else ""

    def branch(node, rendered_children):
        rid_list = node.get("routes", [])
        statuses = []
        for rid in rid_list:
            result = results.get(rid, {})
            verdict = result.get("outcome", "PENDING")
            statuses.append(
                f'<span class="status {escape(verdict)}">{labels.get(verdict,"재생 대기")}</span>'
            )
            if rid in flows:
                path = escape(flows[rid]["file"], quote=True)
                statuses.append(f'<a class="flow" href="maestro-flows/{path}">YAML</a>')
        link = f'<a href="#{node["link"]}">같은 화면의 첫 경로 ↗</a>' if node["link"] else ""
        title = f'<strong>{escape(node["name"])}</strong>'
        children = node["children"]
        state = escape(node["state"]) + (f' · 스크롤 {escape(node["view"][:6])}' if node["view"] else "")
        meta = f'<div class="meta">{state} {link}</div>'
        content = title + " " + " ".join(statuses)
        if children:
            count = f'<span class="count">하위 동선 {node["count"]-len(rid_list)}</span>'
            content = (
                f"<details><summary>{content} {count}</summary>{meta}<ul>"
                + rendered_children
                + "</ul>"
                + candidates(node)
                + "</details>"
            )
        else:
            content = f'<div class="leaf">{content}</div>{meta}' + candidates(node)
        return f'<li id="{node["id"]}">{content}{terminal_controls(node)}</li>'

    template = Path(__file__).with_name("route_tree.html").read_text(encoding="utf-8")
    # Render children first without tying navigation depth to Python's call stack.
    ordered = list(root["children"].values())
    for node in ordered:
        ordered.extend(node["children"].values())
    rendered = {}
    for node in reversed(ordered):
        children = "".join(rendered.pop(c["id"]) for c in node["children"].values())
        rendered[node["id"]] = branch(node, children)
    body = "".join(rendered[c["id"]] for c in root["children"].values())
    footer = terminal_controls(root) + candidates(root)
    comment_nav = (
        " · ".join(
            f'<a href="#{k}">{name}</a>' if k in observed else f"{name} 미관찰"
            for k, name in NAMES.items()
        )
        if observed
        else ""
    )
    if unknown_source:
        footer += f'<p class="meta">출발 경로가 미기록된 후보 {unknown_source}개 · <a href="routes.md">탐색 보고서</a></p>'
    page = (
        template.replace("{{APP}}", escape(app))
        .replace("{{COMMENTS}}", "<p>" + comment_nav + "</p>" if comment_nav else "")
        .replace("{{COUNT}}", str(len(db["routes"])))
        .replace("{{ROOT}}", escape(db["root"]))
        .replace("{{FOOTER}}", footer)
        .replace("{{TREE}}", body)
    )
    artifact = Path(folder) / "route-tree.html"
    with NamedTemporaryFile(
        "w", dir=folder, prefix=".tree-", suffix=".tmp", encoding="utf-8", delete=False
    ) as f:
        f.write(page)
    replace_file(f.name, artifact)
