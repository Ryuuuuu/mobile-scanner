"""Publish standalone Maestro flows and an integrity-bound route index."""

import hashlib
import json
import re
import subprocess
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
import xml.etree.ElementTree as ET
from pathlib import Path

from .android import adb, short_id
from .engine import installation, read, replace_file, route_steps, sha, write
from .flow_evidence import binding_key, exact, resource, safe_text
from .maestro import executable
from .fixture import reset_with_receipts
from .feature_pack import package


def checked_selector(value):
    if (
        isinstance(value, dict)
        and set(value) == {"selected", "containsDescendants"}
        and value["selected"] is True
    ):
        children = value["containsDescendants"]
        if (
            isinstance(children, list)
            and len(children) == 1
            and isinstance(children[0], dict)
            and set(children[0]) == {"text"}
        ):
            checked_selector(children[0])
            return value
    if (
        not isinstance(value, dict)
        or not ({"text", "id"} & value.keys())
        or value.keys() - {"text", "id", "selected"}
        or any(not isinstance(v, str) or not v or "${" in v for k, v in value.items() if k != "selected")
        or ("selected" in value and not isinstance(value["selected"], bool))
    ):
        raise ValueError("INVALID_MAESTRO_SELECTOR")
    return value


def captured_commands(commands, kind):
    if kind == "back":
        if commands != ["back"]:
            raise ValueError("INVALID_CAPTURED_OPERATION")
        return commands
    if not isinstance(commands, list) or not commands:
        raise ValueError("INVALID_CAPTURED_OPERATION")
    if kind != "scroll":
        if len(commands) != 1 or not isinstance(commands[0], dict) or set(commands[0]) != {"tapOn"}:
            raise ValueError("INVALID_CAPTURED_OPERATION")
        checked_selector(commands[0]["tapOn"])
    else:
        if len(commands) > 2 or not isinstance(commands[-1], dict) or set(commands[-1]) != {"swipe"}:
            raise ValueError("INVALID_CAPTURED_OPERATION")
        if len(commands) == 2:
            if not isinstance(commands[0], dict) or set(commands[0]) != {"assertVisible"}:
                raise ValueError("INVALID_CAPTURED_OPERATION")
            checked_selector(commands[0]["assertVisible"])
        swipe = commands[-1]["swipe"]
        if (
            set(swipe) != {"start", "end", "duration"}
            or swipe["duration"] != 360
            or any(
                not re.fullmatch(r"(?:100|[1-9]?\d)%,(?:100|[1-9]?\d)%", swipe[k])
                for k in ("start", "end")
            )
        ):
            raise ValueError("INVALID_CAPTURED_SWIPE")
    return commands


class Flow:
    def __init__(self, evidence):
        self.evidence = evidence
        self.commands = []
        self.required = {}
        self.checkpoints = []
        self.previous_guards = []
        self.reader_controls = None

    def parameter(self, kind, key):
        name = "MC_" + kind + "_" + short_id(key).upper()
        self.required[name] = {"kind": kind, "expected": key}
        return {"text": r"^\Q" + "${" + name + r"}\E$"}

    def guards(self, state, activated=None):
        key = state["anchor"]
        guards = [checked_selector(s) for s in self.evidence.get("states", {}).get(key, [])]
        # An accessibility wrapper can repeat the selected label of its actual child.
        # Prefer the directly selected, labeled node when both describe the same choice.
        direct = {s["text"] for s in guards if s.get("selected") and "text" in s}
        guards = [
            s
            for s in guards
            if not any(c.get("text") in direct for c in s.get("containsDescendants", []))
        ]
        if not guards:
            match = re.fullmatch(r".+ / (.+) #[0-9a-f]{10}", key)
            if match and match[1] != "화면":
                for t in match[1].split(" · "):
                    if not safe_text(t) or t.startswith("선택-"):
                        continue
                    selector = {"text": exact(t)}
                    if (
                        activated
                        and activated.get("kind") in ("tab", "filter")
                        and activated.get("id")
                        and activated.get("name") == t
                        and activated.get("label_key") == short_id(t)
                    ):
                        selector = resource(activated["id"])
                    guards.append({**selector, "selected": True})
        if not guards:
            guards = [self.parameter("SCREEN", key)]
        if state["mode"] != "normal":
            view = state["mode"].removeprefix("viewport/")
            anchors = self.evidence.get("views", {}).get(binding_key(key, view))
            guards += (
                [checked_selector(s) for s in anchors]
                if anchors
                else [self.parameter("VIEW", [key, view])]
            )
        return guards

    def operation(self, source, a):
        bound = self.evidence.get("actions", {}).get(binding_key(source, a))
        if bound:
            return captured_commands(bound, a["kind"])
        if a["kind"] == "back":
            return ["back"]
        if a["kind"] == "scroll":
            swipe = {"direction": "UP", "duration": 360}
            if a.get("id"):
                swipe["from"] = resource(a["id"])
            return [{"swipe": swipe}]
        name = a["name"]
        if a["kind"] == "work":
            selector = self.parameter("ITEM", [source, a["label_key"]])
        elif short_id(name) == a.get("label_key") and safe_text(name):
            selector = {"text": exact(name)}
            # A label can belong to a descendant of the clickable container.
            # Text alone retains the recorded identity across those layouts.
        elif a.get("id") and "${" not in a["id"]:
            selector = resource(a["id"])
        else:
            selector = self.parameter("CONTROL", [source, a.get("label_key"), a.get("id")])
        return [{"tapOn": selector}]

    def start(self, state):
        self.commands.append({"launchApp": {"clearState": False, "permissions": {}}})
        for selector in self.evidence.get("dismissals", []):
            checked_selector(selector)
            self.commands.append(
                {
                    "runFlow": {
                        "when": {"visible": selector},
                        "commands": [
                            {"assertNotVisible": {**selector, "index": 1}},
                            {"tapOn": selector},
                        ],
                    }
                }
            )
        self.previous_guards = self.guards(state)
        self.commands.extend({"assertVisible": s} for s in self.previous_guards)

    def step(self, checkpoint, source, action, dest):
        from .action_policy import CONFIRM, EXCLUDED, excluded

        if any(excluded(action.get(field, "")) for field in ("id", "name")):
            raise ValueError("USER_EXCLUDED_ACTION")
        start = len(self.commands)
        reader_retry = None
        for cmd in self.operation(source["anchor"], action):
            if isinstance(cmd, dict) and "tapOn" in cmd:
                selector = cmd["tapOn"]
                if any(excluded(str(selector.get(k, ""))) for k in ("text", "id")):
                    raise ValueError("USER_EXCLUDED_ACTION")
                if (
                    CONFIRM.fullmatch(action["name"])
                    or re.search(r"confirm|positive|button1", action.get("id", ""), re.I)
                    or any(
                        exact(t) == selector.get("text")
                        for t in (
                            "확인",
                            "예",
                            "네",
                            "계속",
                            "완료",
                            "OK",
                            "Yes",
                            "Confirm",
                            "Continue",
                            "Done",
                        )
                    )
                ):
                    self.commands.append(
                        {"assertNotVisible": {"text": "(?is).*?(?:" + EXCLUDED.pattern + ").*"}}
                    )
                if self.reader_controls and action.get("role") == "comments":
                    canvas = self.reader_controls
                    unique = {"assertNotVisible": {**selector, "index": 1}}
                    # Resolve the center within the live element. Maestro can dispatch
                    # this immediately, before an auto-hiding control disappears.
                    tap = {
                        **selector,
                        "point": "50%,50%",
                        "retryTapIfNoChange": False,
                        "waitToSettleTimeoutMs": 100,
                    }
                    reveal = {
                        "runFlow": {
                            "when": {"notVisible": selector},
                            "commands": [
                                {"assertVisible": canvas},
                                {"assertNotVisible": {**canvas, "index": 1}},
                                {
                                    "tapOn": {
                                        **canvas,
                                        "point": "50%,50%",
                                        "retryTapIfNoChange": False,
                                        "waitToSettleTimeoutMs": 100,
                                    }
                                },
                            ],
                        }
                    }
                    # The preceding reader checkpoint already checked the chapter title.
                    # Put uniqueness checks before revealing the auto-hiding toolbar.
                    self.commands.extend([unique, reveal])
                    reader_retry = {
                        "runFlow": {
                            "when": {"visible": canvas},
                            "commands": [
                                unique,
                                reveal,
                                {"tapOn": tap},
                            ],
                        }
                    }
                    cmd = {"tapOn": {**tap, "optional": True}}
                else:
                    self.commands.append({"assertNotVisible": {**selector, "index": 1}})
            self.commands.append(cmd)
        delta = self.evidence.get("transitions", {}).get(
            binding_key([source["anchor"], dest["anchor"]], action), []
        )
        proof = (
            self.evidence.get("readers", {}).get(binding_key(dest["anchor"], action))
            if action.get("role") == "section"
            else None
        )
        if proof:
            guards = []
        elif (
            delta
            and dest["mode"] == "normal"
            and not self.evidence.get("states", {}).get(dest["anchor"])
        ):
            guards = [checked_selector(s) for s in delta]
        else:
            guards = self.guards(dest, action)
        self.reader_controls = None
        if action.get("role") == "section":
            if not proof:
                guards.extend(
                    [
                        self.parameter("READER", dest["anchor"]),
                        self.parameter("TITLE", action["label_key"]),
                    ]
                )
            else:
                canvas = checked_selector(proof["surface"])
                title = checked_selector(proof["title"])
                if "id" not in canvas or "text" not in title:
                    raise ValueError("INVALID_READER_PROOF")
                self.commands.append({"assertVisible": canvas})
                if proof.get("can_reveal", proof["revealed"]):
                    self.reader_controls = canvas
                    self.commands.append(
                        {
                            "runFlow": {
                                "when": {"notVisible": {"id": title["id"]} if "id" in title else title},
                                "commands": [
                                    {"assertNotVisible": {**canvas, "index": 1}},
                                    {
                                        "tapOn": {
                                            **canvas,
                                            "point": "50%,50%",
                                            "retryTapIfNoChange": False,
                                            "waitToSettleTimeoutMs": 100,
                                        }
                                    },
                                ],
                            }
                        }
                    )
                guards = [canvas, title]
        elif action["kind"] == "work":
            content = self.evidence.get("content", {}).get(binding_key(dest["anchor"], action))
            if not content:
                content = self.parameter("TITLE", [dest["anchor"], action["label_key"]])
            else:
                checked_selector(content)
            if content not in guards:
                guards.append(content)
        if source != dest and self.previous_guards == guards:
            distinct = [checked_selector(s) for s in delta if s not in guards]
            guards.extend(distinct or [self.parameter("ARRIVAL", [source, dest])])
        self.previous_guards = guards
        if reader_retry and guards:
            self.commands.append(
                {"runFlow": {"when": {"notVisible": guards[0]}, "commands": [reader_retry]}}
            )
        if (
            action.get("group") == "bottom"
            and source["anchor"].partition(" / ")[0] != dest["anchor"].partition(" / ")[0]
        ):
            for guard in guards:
                if (
                    guard.get("selected")
                    and "text" in guard
                    and "tab" in guard.get("id", "").lower()
                    and not excluded(guard["text"])
                ):
                    inactive = {**guard, "selected": False}
                    self.commands.append(
                        {
                            "runFlow": {
                                "when": {"visible": inactive},
                                "commands": [
                                    {"assertNotVisible": {**inactive, "index": 1}},
                                    {"tapOn": inactive},
                                ],
                            }
                        }
                    )
        self.commands.extend({"assertVisible": s} for s in guards)
        self.checkpoints.append(
            {
                "checkpoint": checkpoint,
                "action_label": action["name"],
                "first_command": start + 1,
                "last_command": len(self.commands),
                "expected": dest,
            }
        )

    def encode(self, app, rid):
        # Flow-style mappings are YAML. Quoted JSON scalars protect labels and regexes.
        dump = lambda v: json.dumps(v, ensure_ascii=False)
        lines = ["appId: " + dump(app), "name: " + dump("route-" + rid), "---"]
        for name in self.required:
            lines.append(
                "- assertTrue: "
                + dump(
                    "${typeof " + name + " !== 'undefined' && String(" + name + ").trim().length > 0}"
                )
            )
        for cmd in self.commands:
            if isinstance(cmd, str):
                lines.append("- " + cmd)
            else:
                op, args = next(iter(cmd.items()))
                lines.append("- " + op + ": " + dump(args))
        return ("\n".join(lines) + "\n").encode("utf-8")


def normal(anchor):
    return {"anchor": anchor, "mode": "normal", "flags": {}}


def compile_route(scope, evidence, actions, packet, steps):
    boundary = set(scope["menu"]["boundary_control_ids"])
    flow = Flow(evidence)
    entry = scope.get("entry_steps", [])
    origin = normal(entry[0]["from"] if entry else scope["root"])
    flow.start(origin)
    for i, t in enumerate(entry, 1):
        if normal(t["from"]) != origin:
            raise ValueError("DISCONNECTED_MENU")
        dest = normal(t["to"])
        if t["action"] is not None:
            flow.step("entry-" + str(i), origin, t["action"], dest)
        origin = dest
    if origin != normal(scope["root"]):
        raise ValueError("DISCONNECTED_MENU")
    for s in steps:
        for state in (s["from"], s["to"]):
            if state["flags"] or not re.fullmatch(r"normal|viewport/[a-f0-9]{16}", state["mode"]):
                raise ValueError("UNSUPPORTED_STATE")
        if s["from"] != origin:
            raise ValueError("DISCONNECTED_ROUTE")
        op = s["action"]
        if op.get("selector_id") in boundary or any(
            b["state"] == s["from"] and b["selector_id"] == op.get("selector_id")
            for b in packet["boundaries"]
        ):
            raise ValueError("OUT_OF_SCOPE_ACTION")
        if (
            (s["to"]["mode"] != "normal") != (op["op"] == "scroll")
            or op["op"] == "scroll"
            and op["direction"] != "down"
        ):
            raise ValueError("UNSUPPORTED_SCROLL")
        if op["op"] == "navigate_up":
            a = {"kind": "back", "name": "뒤로"}
        elif op["op"] in ("open_view", "scroll"):
            ident = op["selector_id"]
            a = actions[ident]
            if short_id(a) != ident or (a["kind"] == "scroll") != (op["op"] == "scroll"):
                raise ValueError("SELECTOR_REF_MISMATCH")
            if a["kind"] not in ("tab", "filter", "menu", "work", "scroll", "dismiss"):
                raise ValueError("UNSUPPORTED_ACTION")
        else:
            raise ValueError("UNSUPPORTED_ACTION")
        flow.step(s["checkpoint"], origin, a, s["to"])
        origin = s["to"]
    return flow


def publish(folder):
    folder = Path(folder)
    packet = read(folder / "discovery.json")
    digest = sha(folder / "discovery.json")
    scope = read(folder / "scope.json")
    if (
        packet.get("kind") != "DiscoverySnapshot"
        or packet.get("schema_version") != "1.0"
        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+", scope["app_id"])
    ):
        raise ValueError("INVALID_FLOW_INPUT")
    if packet["scope_sha256"] != sha(folder / "scope.json") or packet["context"][
        "fixture_sha256"
    ] != sha(folder / "navigation-fixture.json"):
        raise ValueError("INPUT_HASH_MISMATCH")
    actions = read(folder / "actions.json")
    evidence = {}
    observations = {}
    feature_names = None
    if (folder / "exploration.json").exists():
        db = read(folder / "exploration.json")
        if db["run_id"] == packet["run_id"]:
            evidence = db.get("flow_evidence", {})
            feature_names = db.get("feature_names")
            observations = db.get("control_observations", {})
    more = read(folder / "maestro-bindings.json") if (folder / "maestro-bindings.json").exists() else {}
    if more.get("discovery_sha256") == digest:
        for k, v in more["evidence"].items():
            if isinstance(v, dict):
                evidence.setdefault(k, {}).update(v)
            else:
                evidence[k] = v

    def bound(filename):
        path = folder / filename
        data = read(path) if path.exists() else {}
        return data if data.get("discovery_sha256") == digest else {}

    navigation = bound("navigation-replay.json").get("results", {})
    contract = {r["route_id"]: r for r in bound("replay.json").get("results", [])}
    cli = bound("maestro-verification.json").get("results", {})
    syntax = bound("maestro-syntax.json").get("results", {})
    output = folder / "maestro-flows"
    (output / "files").mkdir(parents=True, exist_ok=True)
    previous = read(output / "index.json") if (output / "index.json").exists() else {}
    published = {r["file"]: r["yaml_sha256"] for r in previous.get("routes", [])}
    rows = []
    payloads = {}
    for route in packet["routes"]:
        rid = route["route_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", rid):
            raise ValueError("UNSAFE_ROUTE_ID")
        flow = compile_route(scope, evidence, actions, packet, route["steps"])
        data = flow.encode(scope["app_id"], rid)
        checksum = hashlib.sha256(data).hexdigest()
        rel = "files/" + rid + ".yaml"
        payloads[rel] = data
        path = output / rel
        old = sha(path) if path.exists() else None
        if old != checksum:
            if old and published.get(rel) != old:
                raise ValueError("FLOW_FILE_CHANGED")
            if old:
                archive = folder / "history" / "maestro-yaml"
                archive.mkdir(parents=True, exist_ok=True)
                saved = archive / (rid + "-" + old + ".yaml")
                if not saved.exists():
                    saved.write_bytes(path.read_bytes())
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
                f.write(data)
            replace_file(f.name, path)
        result = cli.get(rid, {})
        parsed = syntax.get(rid, {})
        tested = result.get("status", "NOT_RUN") if result.get("yaml_sha256") == checksum else "NOT_RUN"
        reset = contract.get(rid, {})
        offset = len(flow.required)
        rows.append(
            {
                "route_id": rid,
                **(
                    {"feature_id": rid, "feature_name": feature_names[rid]}
                    if feature_names and rid in feature_names
                    else {}
                ),
                "file": rel,
                "yaml_sha256": checksum,
                "required_text": flow.required,
                "export": "NEEDS_BINDINGS" if flow.required else "READY",
                "python_replay": navigation.get(rid, {}).get("outcome", "NOT_RUN"),
                "contract": reset.get("status", "UNVERIFIED"),
                "contract_attempt_id": reset.get("attempt_id"),
                "maestro_test": tested,
                "maestro_attempt_id": result.get("attempt_id") if tested != "NOT_RUN" else None,
                "syntax": (
                    parsed.get("status", "NOT_CHECKED")
                    if parsed.get("yaml_sha256") == checksum
                    else "NOT_CHECKED"
                ),
                "ready_for_controlled_replay": not flow.required
                and tested == "CLI_PASSED"
                and navigation.get(rid, {}).get("outcome") == "MATCHED",
                "checkpoints": [
                    {
                        **c,
                        "first_command": c["first_command"] + offset,
                        "last_command": c["last_command"] + offset,
                    }
                    for c in flow.checkpoints
                ],
            }
        )
    index = {
        "kind": "MaestroFlowIndex",
        "version": 1,
        "run_id": packet["run_id"],
        "app_id": scope["app_id"],
        "discovery_sha256": digest,
        "scope_sha256": packet["scope_sha256"],
        "context": packet["context"],
        "profile": scope["profile"],
        "menu_entry": scope.get("entry_labels", []),
        "replay_sha256": sha(folder / "replay.json") if bound("replay.json") else None,
        "routes": rows,
    }
    if observations:
        directory = output / "observations"
        directory.mkdir(exist_ok=True)
        controls = []
        for name, observed in sorted(observations.items()):
            if name not in ("comment.create", "comment.edit", "comment.delete"):
                raise ValueError("UNKNOWN_OBSERVATION")
            path = observed["path"]
            if (path[-1]["to"] if path else scope["root"]) != observed["source"]:
                raise ValueError("OBSERVATION_SOURCE_MISMATCH")
            selectors = {short_id(t["action"]): t["action"] for t in path}
            flow = compile_route(scope, evidence, selectors, packet, route_steps(path))
            selector = checked_selector(observed["selector"])
            flow.commands.append({"assertVisible": selector})
            if not observed.get("multiple"):
                flow.commands.append({"assertNotVisible": {**selector, "index": 1}})
            rel = "observations/" + name + ".yaml"
            data = flow.encode(scope["app_id"], name)
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
                temp.write(data)
            replace_file(temp.name, output / rel)
            payloads[rel] = data
            checksum = hashlib.sha256(data).hexdigest()
            tested = cli.get(name, {})
            parsed = syntax.get(name, {})
            controls.append(
                {
                    "capability": name,
                    "stage": observed["stage"],
                    "source": observed["source"],
                    "terminal_check": (
                        "visibility" if observed.get("multiple") else "visibility_and_uniqueness"
                    ),
                    "file": rel,
                    "selector": selector,
                    "actions": [t["action"]["name"] for t in path],
                    "required_text": flow.required,
                    "yaml_sha256": checksum,
                    "maestro_test": (
                        tested["status"] if tested.get("yaml_sha256") == checksum else "NOT_RUN"
                    ),
                    "syntax": (
                        parsed["status"] if parsed.get("yaml_sha256") == checksum else "NOT_CHECKED"
                    ),
                    "ownership": observed.get("ownership", "UNCONFIRMED"),
                }
            )
        index["observations"] = controls
        write(
            directory / "index.json",
            {"run_id": packet["run_id"], "discovery_sha256": digest, "observations": controls},
        )
    write(output / "index.json", index)
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".zip.tmp", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(
                "index.json", (json.dumps(index, ensure_ascii=False, indent=2) + "\n").encode()
            )
            for rel, data in payloads.items():
                bundle.writestr(rel, data)
            for name in ("discovery.json", "scope.json", "actions.json"):
                bundle.write(folder / name, "inputs/" + name)
            for name in ("replay.json", "maestro-syntax.json", "maestro-verification.json"):
                if bound(name):
                    bundle.write(folder / name, "inputs/" + name)
            bundle.writestr(
                "README.txt",
                "index.json의 route_id로 files/ 안의 YAML을 찾으세요.\n"
                "READY 파일 실행: maestro test files/<파일명>.yaml\n"
                "NEEDS_BINDINGS 파일은 required_text에 명시된 실제 화면 텍스트를 -e 이름=값으로 지정하세요.\n"
                "YAML 해시와 앱·OS·Maestro 버전은 index.json을 따릅니다. QA 초기 데이터는 fixture_sha256으로 참조합니다.\n"
                "CLI_PASSED는 YAML 탐색 결과입니다. 이후 점검은 해당 시도에서 초기 데이터와 증적을 별도로 결합하세요.\n",
            )
        replace_file(tmp_path, folder / "maestro-flows.zip")
    finally:
        tmp_path.unlink(missing_ok=True)
    if feature_names is not None:
        package(folder)
    return index


def check_syntax(folder):
    index = publish(folder)
    output = folder / "maestro-flows"
    checked = {}
    rows = index["routes"] + index.get("observations", [])
    for start in range(0, len(rows), 45):
        batch = rows[start : start + 45]
        proc = subprocess.run(
            [executable(), "check-syntax", "--format", "JSON", *[r["file"] for r in batch]],
            cwd=output,
            capture_output=True,
            timeout=120,
        )
        data = json.loads(proc.stdout)
        files = {Path(x["path"]).as_posix(): x for x in data["files"]}
        for row in batch:
            parsed = files.get(row["file"])
            ok = (
                parsed is not None
                and parsed["error"] is None
                and not any(
                    f.get("severity", "ERROR").upper() == "ERROR" for f in parsed.get("findings", [])
                )
            )
            if proc.returncode and not data["summary"]["filesWithErrors"]:
                ok = False
            checked[row.get("route_id") or row["capability"]] = {
                "yaml_sha256": row["yaml_sha256"],
                "status": "VALID" if ok else "INVALID",
            }
    write(
        folder / "maestro-syntax.json",
        {"discovery_sha256": index["discovery_sha256"], "results": checked},
    )
    result = publish(folder)
    if any(r["status"] != "VALID" for r in checked.values()):
        raise ValueError("INVALID_MAESTRO_YAML")
    return result


def checked_driver(scope, context, serial):
    class Target:
        app = scope["app_id"]

        def shell(self, *args):
            return adb("shell", *args, serial=serial)

    if installation(Target()) != scope["installation"]:
        raise ValueError("APP_OR_OS_CHANGED")
    driver = executable()
    version = (
        subprocess.check_output([driver, "--version"], text=True, timeout=30).strip().splitlines()[-1]
    )
    if version != context["maestro_version"]:
        raise ValueError("MAESTRO_VERSION_CHANGED")
    return driver


def verify_flow(folder, serial, route_ids, reset_provider=None):
    index = publish(folder)
    by_id = {r["route_id"]: r for r in index["routes"]}
    by_id.update({r["capability"]: r for r in index.get("observations", [])})
    if not route_ids or any(i not in by_id for i in route_ids):
        raise ValueError("UNKNOWN_ROUTE")
    scope = read(folder / "scope.json")
    driver = checked_driver(scope, index["context"], serial)
    path = folder / "maestro-verification.json"
    log = read(path) if path.exists() else {}
    if log.get("discovery_sha256") != index["discovery_sha256"]:
        log = {"discovery_sha256": index["discovery_sha256"], "results": {}}
    for rid in route_ids:
        row = by_id[rid]
        if row["required_text"]:
            raise ValueError("FLOW_NEEDS_BINDINGS")
        file = folder / "maestro-flows" / row["file"]
        data = file.read_bytes()
        if hashlib.sha256(data).hexdigest() != row["yaml_sha256"]:
            raise ValueError("FLOW_FILE_CHANGED")
        attempt = uuid.uuid4().hex
        if scope["profile"] == "controlled":
            if not reset_provider:
                raise ValueError("MISSING_RESET_PROVIDER")
            reset_with_receipts(
                reset_provider,
                index["run_id"],
                attempt,
                scope["app_id"],
                folder / "navigation-fixture.json",
                index["context"],
            )
        with tempfile.TemporaryDirectory() as tmp:
            flow_file = Path(tmp) / file.name
            flow_file.write_bytes(data)
            result_file = Path(tmp) / "results.xml"
            command = [
                driver,
                "--udid",
                serial,
                "test",
                "--format",
                "junit",
                "--output",
                str(result_file),
                "--test-output-dir",
                tmp,
                "--debug-output",
                tmp,
                str(flow_file),
            ]
            try:
                run = subprocess.run(command, capture_output=True, timeout=180)
                status = "CLI_PASSED" if run.returncode == 0 else "CLI_FAILED"
                reason = None
                if run.returncode:
                    failure = ET.parse(result_file).find(".//failure") if result_file.exists() else None
                    reason = (
                        (failure.get("message") or failure.text or "")[:420]
                        if failure is not None
                        else f"CLI_EXIT_{run.returncode}"
                    )
            except subprocess.TimeoutExpired:
                status = "CLI_TIMEOUT"
                reason = "CLI_TIMEOUT"
        log["results"][rid] = {
            "yaml_sha256": row["yaml_sha256"],
            "status": status,
            "attempt_id": attempt,
            "device": short_id(serial),
            "maestro_version": index["context"]["maestro_version"],
            "checked_at_utc": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
        }
        write(path, log)
        print(rid, status, flush=True)
    return publish(folder)
