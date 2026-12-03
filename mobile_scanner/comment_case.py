"""Execute one QA-owned create/edit case and retain its standalone Maestro flow."""

import hashlib
import json
import re
import subprocess
import tempfile

from .action_policy import excluded
from .android import short_id
from .engine import read, sha, write
from .flow_evidence import exact, resource
from .flows import checked_driver, publish


def commands(spec, marker):
    def control(key):
        rid = spec[key]
        if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", rid) or excluded(rid):
            raise ValueError("INVALID_QA_CONTROL: " + key)
        return resource(rid)

    def button(key, labels):
        label = spec[key + "_label"]
        if not re.fullmatch(labels, label, re.I) or excluded(label):
            raise ValueError("INVALID_QA_BUTTON: " + key)
        return {**control(key), "text": exact(label), "enabled": True}

    def tap(sel, **options):
        return [
            {"assertVisible": sel},
            {"assertNotVisible": {**sel, "index": 1}},
            {"tapOn": {**sel, "retryTapIfNoChange": False, **options}},
        ]

    editor, body, row = control("editor"), control("body"), control("row")
    if len({spec[k] for k in ("editor", "body", "row", "edit")}) != 4:
        raise ValueError("QA_CONTROLS_OVERLAP")
    post = button("post", r"등록|작성 완료|댓글 등록|게시|post(?: comment)?|submit comment")
    edit = button("edit", r"수정(?:하기)?|댓글 수정|편집|edit(?: comment)?")
    save = button("save", r"저장|수정 완료|수정|save(?: changes)?|update comment")
    empty = spec["empty_editor_text"]
    if not isinstance(empty, str) or len(empty) > 120 or "${" in empty or excluded(empty):
        raise ValueError("INVALID_EMPTY_EDITOR")
    before = {**body, "text": exact(marker)}
    revised = marker + " v2"
    after = {**body, "text": exact(revised)}
    home = {"runFlow": "open-comments.yaml"}
    return [
        home,
        {"assertNotVisible": before},
        {"assertNotVisible": after},
        {"assertNotVisible": {**editor, "text": r"(?s)^(?!" + exact(empty) + r").+\z"}},
        *tap(editor),
        {"inputText": marker},
        {"assertVisible": {**editor, "text": exact(marker)}},
        "hideKeyboard",
        *tap(post),
        {"assertVisible": before},
        {"assertNotVisible": {**editor, "text": exact(marker)}},
        home,
        {"assertVisible": before},
        {"assertNotVisible": {**before, "index": 1}},
        *tap({**edit, "childOf": {**row, "containsDescendants": [before]}}),
        *tap({**editor, "text": exact(marker)}, point="98%,50%"),
        {"inputText": " v2"},
        {"assertVisible": {**editor, "text": exact(revised)}},
        "hideKeyboard",
        *tap(save),
        {"assertVisible": after},
        {"assertNotVisible": before},
        home,
        {"assertVisible": after},
        {"assertNotVisible": {**after, "index": 1}},
        {"assertNotVisible": before},
        {"assertNotVisible": {**editor, "text": exact(revised)}},
    ]


def exercise(folder, serial, config, case_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,55}", case_id):
        raise ValueError("INVALID_CASE_ID")
    index = publish(folder)
    spec = read(config)
    if spec["app_id"] != index["app_id"]:
        raise ValueError("QA_CASE_APP_MISMATCH")
    driver = checked_driver(read(folder / "scope.json"), index["context"], serial)
    entry = next(
        (
            r
            for r in index.get("observations", [])
            if r["capability"] == "comment.create"
            and r["stage"] == "EDITOR_VISIBLE"
            and not r["required_text"]
        ),
        None,
    )
    if not entry:
        raise ValueError("COMMENT_EDITOR_ROUTE_REQUIRED")
    marker = "QA " + short_id([index["run_id"], case_id])
    steps = commands(spec, marker)
    parent = folder / "comment-cases"
    parent.mkdir(exist_ok=True)
    case = parent / case_id
    case.mkdir()  # Exclusive reservation also survives process loss after a submit.
    flow = case / "create-edit.yaml"
    prefix = folder / "maestro-flows" / entry["file"]
    data = prefix.read_bytes()
    if hashlib.sha256(data).hexdigest() != entry["yaml_sha256"]:
        raise ValueError("COMMENT_ENTRY_CHANGED")
    (case / "open-comments.yaml").write_bytes(data)
    lines = ["appId: " + json.dumps(index["app_id"]), "---"]
    for step in steps:
        if isinstance(step, str):
            lines.append("- " + step)
        else:
            op, value = next(iter(step.items()))
            lines.append("- " + op + ": " + json.dumps(value, ensure_ascii=False))
    flow.write_text("\n".join(lines) + "\n", encoding="utf-8")
    receipt = {
        "app_id": index["app_id"],
        "discovery_sha256": index["discovery_sha256"],
        "entry_sha256": entry["yaml_sha256"],
        "yaml_sha256": sha(flow),
        "device": short_id(serial),
        "status": "STARTED",
        "case_id": case_id,
    }
    write(case / "result.json", receipt)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            proc = subprocess.run(
                [
                    driver,
                    "--udid",
                    serial,
                    "test",
                    "--test-output-dir",
                    tmp,
                    "--debug-output",
                    tmp,
                    "--format",
                    "junit",
                    "--output",
                    str(case.resolve() / "result.xml"),
                    str(flow.resolve()),
                ],
                capture_output=True,
                timeout=300,
            )
            receipt["status"] = "CLI_PASSED" if proc.returncode == 0 else "CLI_FAILED"
        except subprocess.TimeoutExpired:
            receipt["status"] = "CLI_TIMEOUT"
    write(case / "result.json", receipt)
    print(f"{case_id} {receipt['status']}", flush=True)
    if receipt["status"] == "CLI_PASSED":
        from .feature_pack import package

        package(folder)
    return receipt["status"] == "CLI_PASSED"
