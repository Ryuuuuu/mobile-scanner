"""Replay sealed discovery inputs without depending on the exploration database."""

import re
import uuid

from .android import short_id
from .engine import Navigator, ReplayError, installation, read, sha, write
from .fixture import reset_with_receipts
from .flows import publish


class Replay(Navigator):
    def hydrate(self, limit):
        packet, paths = self.replay_inputs()
        scope = read(self.dir / "scope.json")
        self.root_key = scope["root"]
        self.entry_labels = scope.get("entry_labels", [])
        self.entry_steps = scope.get("entry_steps", [])
        digest = sha(self.dir / "discovery.json")
        out = self.dir / "maestro-bindings.json"
        prior = read(out) if out.exists() else {}
        if prior.get("discovery_sha256") == digest:
            self.flow_evidence = prior["evidence"]
        requested = set()
        attempts = {}
        while limit is None or len(attempts) < limit:
            index = publish(self.dir)
            candidates = []
            for row in index["routes"]:
                rid = row["route_id"]
                missing = set(row["required_text"])
                if row["maestro_test"] == "CLI_FAILED":
                    missing.add("failed-flow-" + rid)
                needed = missing - requested
                if needed and rid not in attempts:
                    candidates.append(
                        (len(needed), row["python_replay"] == "MATCHED", -len(paths[rid]), rid, needed)
                    )
            if not candidates:
                break
            _, _, _, rid, needed = max(candidates, key=lambda x: x[:3])
            requested.update(needed)
            previous = {k: dict(v) for k, v in self.flow_evidence.items() if isinstance(v, dict)}
            if scope["profile"] == "controlled":
                if not self.reset_provider:
                    raise ValueError("MISSING_RESET_PROVIDER")
                reset_with_receipts(
                    self.reset_provider,
                    packet["run_id"],
                    uuid.uuid4().hex,
                    self.d.app,
                    self.dir / "navigation-fixture.json",
                    packet["context"],
                )
            try:
                self.follow(paths[rid])
                outcome = "MATCHED"
            except (ValueError, RuntimeError, TimeoutError) as exc:
                outcome = str(exc).split(":", 1)[0][:100]
            # Binding a missing selector must not change unrelated, already published flows.
            if not any(k.startswith("failed-flow-") for k in needed):
                for key, values in previous.items():
                    self.flow_evidence.setdefault(key, {}).update(values)
            attempts[rid] = {"requested": sorted(needed), "outcome": outcome}
            write(
                out,
                {"discovery_sha256": digest, "evidence": self.flow_evidence, "last_capture": attempts},
            )
            print(f"selector capture {len(attempts)}: {outcome}", flush=True)

    def replay_inputs(self):
        snapshot = self.dir / "discovery.json"
        packet = read(snapshot)
        if packet.get("kind") != "DiscoverySnapshot" or packet.get("schema_version") != "1.0":
            raise ValueError("UNSUPPORTED_DISCOVERY")
        scope = read(self.dir / "scope.json")
        self.d.viewport_version = scope.get("viewport_version", 1)
        self.d.qa_actions = bool(scope.get("qa_actions"))
        fixture = read(self.dir / "navigation-fixture.json")
        consent = fixture.get("consent_state")
        if consent is None and scope["profile"] == "public-ui":
            consent = fixture.get("consent")
        if (
            packet["scope_sha256"] != sha(self.dir / "scope.json")
            or scope["app_id"] != self.d.app
            or packet["context"]["fixture_sha256"] != sha(self.dir / "navigation-fixture.json")
            or consent != packet["context"]["consent_state"]
        ):
            raise ValueError("INPUT_HASH_MISMATCH")
        measured = installation(self.d)
        if (
            measured != scope["installation"]
            or packet["context"]["app_sha256"] != measured["apks"].get("base.apk")
            or packet["context"]["os_build"] != measured["os_build"]
            or packet["context"]["maestro_version"] != self.version()
        ):
            raise ValueError("APP_OR_OS_CHANGED")
        actions = read(self.dir / "actions.json")
        excluded = set(scope["menu"]["boundary_control_ids"])
        paths = {}
        for route in packet["routes"]:
            rid = route["route_id"]
            path = []
            previous = None
            checkpoints = set()
            for step in route["steps"]:
                cp = step["checkpoint"]
                if cp in checkpoints or (previous and step["from"] != previous):
                    raise ValueError("DISCONNECTED_ROUTE")
                checkpoints.add(cp)
                op = step["action"]
                selector = op.get("selector_id")
                if selector in excluded or any(
                    b["state"] == step["from"] and b["selector_id"] == selector
                    for b in packet["boundaries"]
                ):
                    raise ValueError("OUT_OF_SCOPE_ACTION")
                for state in (step["from"], step["to"]):
                    if state["flags"] or not re.fullmatch(
                        r"normal|viewport/[a-f0-9]{16}", state["mode"]
                    ):
                        raise ValueError("UNSUPPORTED_STATE")
                if (not path and step["from"]["mode"] != "normal") or (
                    step["to"]["mode"] != "normal"
                ) != (op["op"] == "scroll"):
                    raise ValueError("UNSUPPORTED_STATE")
                if op["op"] == "navigate_up":
                    action = {"kind": "back", "name": "뒤로"}
                elif op["op"] in ("open_view", "scroll"):
                    ident = op["selector_id"]
                    action = actions[ident]
                    if short_id(action) != ident or (
                        (action["kind"] == "scroll") != (op["op"] == "scroll")
                    ):
                        raise ValueError("SELECTOR_REF_MISMATCH")
                    if action["kind"] not in ("tab", "filter", "menu", "work", "dismiss", "scroll") or (
                        op["op"] == "scroll" and op["direction"] != "down"
                    ):
                        raise ValueError("UNSUPPORTED_ACTION")
                else:
                    raise ValueError("UNSUPPORTED_ACTION")
                part = {"from": step["from"]["anchor"], "to": step["to"]["anchor"], "action": action}
                if step["to"]["mode"].startswith("viewport/"):
                    part["viewport"] = step["to"]["mode"].split("/", 1)[1]
                path.append(part)
                previous = step["to"]
            if rid in paths or not path or path[0]["from"] != scope["root"]:
                raise ValueError("INVALID_ROUTE")
            paths[rid] = path
        return packet, paths

    def replay(self, limit=None, route_ids=()):
        snapshot = self.dir / "discovery.json"
        digest = sha(snapshot)
        packet, paths = self.replay_inputs()
        scope = read(self.dir / "scope.json")
        self.root_key = scope["root"]
        self.entry_labels = scope.get("entry_labels", [])
        self.entry_steps = scope.get("entry_steps", [])
        if len(self.entry_labels) != len(self.entry_steps):
            raise ValueError("INVALID_MENU_ENTRY")
        detail = self.dir / "navigation-replay.json"
        ledger = read(detail) if detail.exists() else {}
        if ledger.get("discovery_sha256") != digest:
            ledger = {"discovery_sha256": digest, "profile": scope["profile"], "results": {}}
        rows = ledger["results"]
        if set(route_ids) - paths.keys():
            raise ValueError("UNKNOWN_ROUTE")
        for route in packet["routes"]:
            rid = route["route_id"]
            if route_ids and rid not in route_ids or not route_ids and rid in rows:
                continue
            if limit is not None and limit <= 0:
                break
            if limit is not None:
                limit -= 1
            attempt = uuid.uuid4().hex
            receipt = None
            try:
                if scope["profile"] == "controlled":
                    if not self.reset_provider:
                        raise ValueError("MISSING_RESET_PROVIDER")
                    receipt = reset_with_receipts(
                        self.reset_provider,
                        packet["run_id"],
                        attempt,
                        self.d.app,
                        self.dir / "navigation-fixture.json",
                        packet["context"],
                    )
                _, seen = self.follow(paths[rid])
                row = {"outcome": "MATCHED", "seen": seen}
            except ReplayError as exc:
                disagreed = exc.reason in (
                    "SOURCE_MISMATCH",
                    "DESTINATION_MISMATCH",
                    "SOURCE_VIEWPORT_MISMATCH",
                    "SCROLL_LANDING_MISMATCH",
                )
                row = {
                    "outcome": "DIVERGED" if disagreed else "UNVERIFIED",
                    "reason": exc.reason,
                    "checkpoint": exc.checkpoint,
                    "seen": exc.seen,
                }
            except (ValueError, RuntimeError, TimeoutError) as exc:
                row = {"outcome": "UNVERIFIED", "reason": str(exc)[:140]}
            if receipt:
                row["reset"] = receipt
            rows[rid] = {**row, "attempt_id": attempt}
            write(detail, ledger)
            if len(rows) % 5 == 0:
                print(f"replayed={len(rows)} / {len(packet['routes'])}", flush=True)
        contract = []
        for r in packet["routes"]:
            rid = r["route_id"]
            result = rows.get(rid)
            if result and result.get("reset") and result["outcome"] == "MATCHED":
                seen = [
                    {
                        "checkpoint": step["checkpoint"],
                        "from": {**step["from"], "anchor": obs["from"]},
                        "to": {**step["to"], "anchor": obs["to"]},
                    }
                    for step, obs in zip(r["steps"], result["seen"], strict=True)
                ]
                contract.append(
                    {
                        "route_id": rid,
                        "attempt_id": result["attempt_id"],
                        "status": "VERIFIED",
                        "reset": result["reset"],
                        "seen": seen,
                        "evidence": [],
                    }
                )
            elif result and result.get("reset") and result["outcome"] == "DIVERGED":
                contract.append(
                    {
                        "route_id": rid,
                        "attempt_id": result["attempt_id"],
                        "status": "DIVERGED",
                        "checkpoint": r["steps"][result["checkpoint"] - 1]["checkpoint"],
                        "reason": result["reason"],
                    }
                )
            elif result and result.get("reset"):
                contract.append(
                    {
                        "route_id": rid,
                        "attempt_id": result["attempt_id"],
                        "status": "UNVERIFIED",
                        "reason": result["reason"],
                    }
                )
            elif result:
                contract.append(
                    {
                        "route_id": rid,
                        "attempt_id": result["attempt_id"],
                        "status": "INVALID_PRECONDITION",
                        "reason": (
                            result.get("reason", "invalid_reset")
                            if scope["profile"] == "controlled"
                            else "live_app_has_no_app_and_mock_seed_receipts"
                        ),
                    }
                )
            else:
                contract.append({"route_id": rid, "status": "UNVERIFIED", "reason": "not_replayed"})
        write(
            self.dir / "replay.json",
            {
                "kind": "ReplayManifest",
                "schema_version": "1.0",
                "run_id": packet["run_id"],
                "discovery_sha256": digest,
                "results": contract,
            },
        )
        if self.flow_evidence:
            path = self.dir / "maestro-bindings.json"
            old = read(path) if path.exists() else {}
            base = old.get("evidence", {}) if old.get("discovery_sha256") == digest else {}
            for k, v in self.flow_evidence.items():
                if isinstance(v, dict):
                    base.setdefault(k, {}).update(v)
                else:
                    base[k] = v
            write(path, {"discovery_sha256": digest, "evidence": base})
        publish(self.dir)
