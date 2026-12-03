"""Build a representative-only handoff from a current or historical discovery."""

import hashlib
import html
import json
import re
import tempfile
import zipfile
from pathlib import Path

from .android import short_id
from .engine import read, replace_file, sha
from .features import (
    feature,
    feature_name,
    item_tokens,
    operation,
    selected_bottom_tab,
    state_parts,
    surface,
)


def report(entries, observations=(), cases=()):
    def cell(text):
        return html.escape(" ".join(text.split())).replace("|", "&#124;").replace("[", "&#91;")

    lines = [
        "# 기능별 대표 동선",
        "",
        f"관찰한 UI 기능 {len(entries)}개 · [대표 YAML 묶음](features.zip)",
        "",
        f"일반 탐색 {sum(r['discovery_phase']=='bfs' for r in entries)}개 · "
        f"기능 집중 탐색 {sum(r['discovery_phase']=='feature-expansion' for r in entries)}개 · "
        f"최대 기능 단계 {max((r['functional_depth'] for r in entries), default=0)} · "
        f"리더 본문과 회차 제목 확인 {sum(r['terminal_role']=='section' for r in entries)}개",
        "",
        "| 기능 | 대표 동선 | 기능 단계 / 조작 수 | 도착 화면 | YAML | 실기기 검증 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in sorted(entries, key=lambda r: (r["name"], r["feature_id"])):
        route = cell(" → ".join(row["actions"]))
        dest = cell(row["steps"][-1]["to"]["anchor"])
        link = f"[{row['export']}](maestro-flows/files/{row['route_id']}.yaml)"
        lines.append(
            f"| {cell(row['name'])} | {route} | {row['functional_depth']} / {len(row['actions'])} | {dest} | {link} | "
            f"{row['python_replay']} · {row['maestro_test']} |"
        )
    from .comments import NAMES

    lines.extend(["", "## 댓글 기능 관찰", "", "| 기능 | 확인한 지점 | 증적 |", "| --- | --- | --- |"])
    for key, name in NAMES.items():
        obs = next((o for o in observations if o["capability"] == key), None)
        if cases and key in ("comment.create", "comment.edit"):
            case = cases[-1]["case_id"]
            label = "등록 본문" if key == "comment.create" else "수정 본문"
            lines.append(
                f"| {name} | 재실행 후 {label} 확인 · CLI_PASSED | "
                f"[작성·수정 YAML](comment-cases/{case}/create-edit.yaml) |"
            )
        elif obs:
            lines.append(
                f"| {name} | {obs['stage']} · {obs['maestro_test']} | [화면 표시 확인 YAML](maestro-flows/{obs['file']}) |"
            )
        else:
            lines.append(f"| {name} | 미관찰 | |")
    for case in cases:
        lines.extend(
            [
                "",
                f"댓글 등록 → 수정 → 앱 재시작 후 본문 확인 · CLI_PASSED · "
                f"[실행 증적](comment-cases/{case['case_id']}/result.json)",
            ]
        )
    return "\n".join(lines) + "\n"


def package(folder):
    folder = Path(folder)
    db = read(folder / "exploration.json")
    inputs = folder / "maestro-flows"
    index = read(inputs / "index.json")
    packet = read(folder / "discovery.json")
    if (
        index["discovery_sha256"] != sha(folder / "discovery.json")
        or index["run_id"] != db["run_id"]
        or packet["run_id"] != db["run_id"]
    ):
        raise ValueError("STALE_FEATURE_INPUT")
    by_id = {row["route_id"]: row for row in index["routes"]}
    packet_routes = {r["route_id"]: r["steps"] for r in packet["routes"]}
    if set(by_id) != set(db["routes"]) or set(by_id) != set(packet_routes):
        raise ValueError("STALE_FEATURE_ROUTES")
    # Older snapshots have no semantic state. Only normalize explicit data values,
    # observed navigation chrome and typed item titles that can be identified.
    chrome = {
        a["name"]
        for row in db.get("catalog", {}).values()
        if (a := row["action"]).get("group") == "bottom" and a.get("id") and operation(a)[0] != "item"
    }
    winners = {}
    tab_features = {}
    for rid, path in db["routes"].items():
        action = path[-1]["action"]
        sealed = packet_routes[rid]
        if len(path) != len(sealed) or any(
            a["from"] != b["from"]["anchor"]
            or a["to"] != b["to"]["anchor"]
            or (a.get("viewport") and b["to"]["mode"] != "viewport/" + a["viewport"])
            or (a["action"]["kind"] == "back" and b["action"]["op"] != "navigate_up")
            or (
                a["action"]["kind"] != "back" and b["action"].get("selector_id") != short_id(a["action"])
            )
            for a, b in zip(path, sealed)
        ):
            raise ValueError("FEATURE_PATH_MISMATCH")
        if db.get("planner") == "feature-bfs-v1":
            fid = rid
        else:
            tokens, inherited = set(), set()
            for step in path:
                if operation(step["action"])[0] == "item":
                    tokens = item_tokens(step["action"])
                    inherited = chrome | set(state_parts(step["from"])[1])
                elif state_parts(step["from"])[0] != state_parts(step["to"])[0]:
                    tokens, inherited = set(), set()
            landing = path[-1]["to"]
            activity, labels = state_parts(landing)
            modes = []
            if labels and landing.rsplit(" #", 1)[-1] != short_id([activity, sorted(labels), []])[:10]:
                modes.append(landing)
            dest = surface(landing, tokens=tokens, inherited=inherited, modes=modes)
            fid = feature(action, dest)
        if fid is None:
            continue
        tab = selected_bottom_tab(action, path[-1]["to"])
        if tab:
            fid = tab_features.setdefault(tab, fid)
        row = by_id[rid]
        rank = (
            not row["ready_for_controlled_replay"],
            row["maestro_test"] != "CLI_PASSED",
            row["python_replay"] != "MATCHED",
            row["python_replay"] == "DIVERGED",
            row["export"] != "READY",
            len(path),
            rid,
        )
        if fid not in winners or rank < winners[fid][0]:
            winners[fid] = (rank, rid)
    entries = []
    bundle_path = folder / "features.zip"
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for fid, (_, rid) in sorted(winners.items()):
                row = by_id[rid]
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", rid) or row["file"] != f"files/{rid}.yaml":
                    raise ValueError("INVALID_FEATURE_FILE")
                payload = (inputs / row["file"]).read_bytes()
                if hashlib.sha256(payload).hexdigest() != row["yaml_sha256"]:
                    raise ValueError("FEATURE_YAML_CHANGED")
                path = db["routes"][rid]
                entries.append(
                    {
                        **row,
                        "feature_id": fid,
                        "name": db.get("feature_names", {}).get(rid, feature_name(path[-1]["action"])),
                        "actions": [step["action"]["name"] for step in path],
                        "functional_depth": len(
                            {
                                step.get("context", {}).get("surface") or step["to"]
                                for step in path
                                if operation(step["action"])[0] != "movement"
                                and step["from"] != step["to"]
                            }
                        ),
                        "discovery_phase": db.get("feature_origins", {}).get(rid, "bfs"),
                        "terminal_role": path[-1]["action"].get("role", path[-1]["action"]["kind"]),
                        "steps": packet_routes[rid],
                        "file": f"files/{fid}.yaml",
                    }
                )
                archive.writestr(entries[-1]["file"], payload)
            manifest = {
                k: index[k]
                for k in (
                    "app_id",
                    "run_id",
                    "discovery_sha256",
                    "scope_sha256",
                    "context",
                    "profile",
                    "menu_entry",
                )
            }
            manifest.update(kind="ObservedUIFeatures", version=1, features=entries)
            observations = index.get("observations", [])
            if observations:
                manifest["observations"] = observations
                for obs in observations:
                    if (
                        obs["capability"] not in ("comment.create", "comment.edit", "comment.delete")
                        or obs["file"] != "observations/" + obs["capability"] + ".yaml"
                    ):
                        raise ValueError("INVALID_OBSERVATION_FILE")
                    payload = (inputs / obs["file"]).read_bytes()
                    if hashlib.sha256(payload).hexdigest() != obs["yaml_sha256"]:
                        raise ValueError("OBSERVATION_YAML_CHANGED")
                    archive.writestr(obs["file"], payload)
            cases = []
            for receipt in sorted((folder / "comment-cases").glob("*/result.json")):
                item = read(receipt)
                if (
                    item.get("discovery_sha256") != index["discovery_sha256"]
                    or item.get("app_id") != index["app_id"]
                    or item.get("status") != "CLI_PASSED"
                ):
                    continue
                if item.get("case_id") != receipt.parent.name or not re.fullmatch(
                    r"[A-Za-z0-9][A-Za-z0-9_-]{0,55}", receipt.parent.name
                ):
                    raise ValueError("INVALID_COMMENT_CASE")
                for file, field in (
                    ("open-comments.yaml", "entry_sha256"),
                    ("create-edit.yaml", "yaml_sha256"),
                ):
                    data = (receipt.parent / file).read_bytes()
                    if hashlib.sha256(data).hexdigest() != item[field]:
                        raise ValueError("COMMENT_CASE_YAML_CHANGED")
                    archive.writestr(f"comment-cases/{item['case_id']}/{file}", data)
                archive.write(receipt, f"comment-cases/{item['case_id']}/result.json")
                cases.append(item)
            if cases:
                manifest["comment_cases"] = cases
            archive.writestr("index.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        replace_file(tmp_path, bundle_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        tmp.write(report(entries, observations, cases).encode())
    try:
        replace_file(tmp.name, folder / "features.md")
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return manifest
