"""Discover the navigation graph and publish a replayable snapshot."""

import shutil
import uuid

from .android import short_id
from .engine import Navigator, ReplayError, installation, read, route_steps, sha, write
from .fixture import reset_with_receipts
from .route_tree import render_tree
from .flows import publish
from .features import observe_surface, observed_feature, operation, selected_bottom_tab
from .ui import template, label_for, ITEM_LABEL
from .sections import text_key
from .comments import affordances
from .flow_evidence import node_selector, exact, resource


def action_group(a):
    return a.get("group", "")


def navigation_slot(source, action, context):
    group = action_group(action)
    if (
        action["kind"] != "tab"
        or not action.get("id")
        or (group != "bottom" and not group.startswith("tabs:"))
    ):
        return None
    return short_id(
        [
            source.partition(" / ")[0],
            group,
            action["id"],
            action["name"],
            context.get("overlay_host"),
            context.get("surface") if group != "bottom" else None,
        ]
    )


def priority(task):
    a = task["action"]
    if a.get("role") in ("section", "comments", "own_comments"):
        rank = -1
    elif a.get("group") == "bottom":
        rank = 0
    elif a["kind"] == "menu":
        rank = 1
    elif a["kind"] == "work":
        rank = 2
    elif a["kind"] == "scroll":
        rank = 5
    elif a["kind"] == "back":
        rank = 6
    else:
        rank = 3
    return rank


class Discovery(Navigator):
    @staticmethod
    def common_depth(left, right):
        for i, (a, b) in enumerate(zip(left, right)):
            if any(a.get(k) != b.get(k) for k in ("from", "action", "to", "viewport")):
                return i
        return min(len(left), len(right))

    def next_branch(self, task, cursor):
        path = task["path"]
        shared = self.common_depth(path, cursor)
        focused = getattr(self, "deepening", False) and task.get("phase") == "feature-expansion"
        follow_content = focused and task["action"].get("role") in (
            "section",
            "comments",
            "own_comments",
            "comment_options",
        )
        return (
            not focused,
            not follow_content,
            -shared if follow_content else 0,
            len(path),
            -shared,
            priority(task),
        )

    def at(self, screen, path):
        key = path[-1]["to"] if path else self.root_key
        view = path[-1].get("viewport") if path else None
        return screen is not None and screen.key == key and (view is None or view == screen.viewport)

    def position(self, screen, origin, target):
        stats = self.db["movement"]
        common = self.common_depth(origin, target)
        if self.at(screen, origin):
            if len(origin) == len(target) == common:
                stats["in_place"] += 1
                return screen
            try:
                for i in range(len(origin), common, -1):
                    crossed = origin[i - 1]
                    inverse = crossed.get("inverse")
                    if not inverse and crossed["action"]["kind"] in ("menu", "work"):
                        inverse = {"kind": "back", "name": "뒤로"}
                    if not inverse:
                        raise ValueError("NO_LOCAL_INVERSE")
                    stats["return_attempts"] += 1
                    screen = self.step(screen, inverse, crossed.get("viewport"))
                    if not self.at(screen, origin[: i - 1]):
                        raise ValueError("RETURN_MISMATCH")
                    stats["confirmed_returns"] += 1
                if len(target) > common:
                    stats["local_prefix_steps"] += len(target) - common
                    screen, _ = self.follow_from(
                        screen, target[common:], target[common - 1].get("viewport") if common else None
                    )
                return screen
            except ValueError:
                pass
        stats["root_recoveries"] += 1
        stats["recovery_prefix_steps"] += len(target)
        return self.follow(target, cold=False)[0]

    def enqueue(self, screen, path):
        db = self.db
        key = screen.key
        entry = db["screens"].setdefault(
            key, {"controls": [], "omitted": {}, "activity": screen.activity}
        )
        entry.setdefault("unhandled", {}).update(screen.unhandled)
        own_menu = bool(
            path and path[-1]["action"].get("role") in ("own_comments", "comment_options")
        ) or any(t == "내 댓글 정보" for n in screen.nodes if screen.visible(n) for t in n.own)
        for capability, stage, node, label in affordances(screen, own_menu):
            selector = node_selector(screen, node, prefer_text=bool(label))
            if not label and (not selector or "id" not in selector):
                continue
            if not selector or "text" in selector and selector["text"] != exact(label):
                count = sum(label in n.own for n in screen.nodes)
                if count != 1 and not (
                    own_menu
                    and capability in ("comment.edit", "comment.delete")
                    and node.rid
                    and label in node.own
                ):
                    continue
                selector = {
                    "text": exact(label),
                    **(resource(node.rid) if node.rid and label in node.own else {}),
                }
            many = bool(node.rid and sum(n.rid == node.rid and label in n.own for n in screen.nodes) > 1)
            observations = db.setdefault("control_observations", {})
            old = observations.get(capability)
            score = (stage != "EDITOR_VISIBLE", len(path))
            refreshed = (
                old
                and old["path"] != path
                and path in db["routes"].values()
                and old["path"] not in db["routes"].values()
            )
            if (
                not old
                or score < (old["stage"] != "EDITOR_VISIBLE", len(old["path"]))
                or (refreshed and score == (old["stage"] != "EDITOR_VISIBLE", len(old["path"])))
            ):
                observations[capability] = {
                    "stage": stage,
                    "selector": selector,
                    "source": screen.key,
                    "path": path,
                    "ownership": "OWN_COMMENT_CONTEXT" if own_menu else "UNCONFIRMED",
                    "multiple": many,
                }
        for k, v in screen.omitted.items():
            entry["omitted"][k] = max(entry["omitted"].get(k, 0), v)
        if db["depth"] is not None and len(path) >= db["depth"]:
            if screen.items:
                db["limits_seen"][key] = "depth_limit"
            return
        context = path[-1].get("context", {}) if path else observe_surface(screen)
        semantic = context.get("surface") or observe_surface(screen)["surface"]
        # Revisit parameter values while exploring so conditional controls can still surface.
        # Persist only the representative path for each observed operation and landing.
        selected = sorted(screen.anchor_label(n) for n in screen.selected if screen.nav_group(n))
        scroll_probe = short_id([semantic, selected]) if not context.get("tokens") else semantic
        if context.get("overlay_host"):
            scroll_probe = short_id([scroll_probe, context["overlay_host"]])
        if path and path[-1]["action"]["kind"] == "scroll":
            scroll_probe = path[-1]["scroll_probe"]
        queued = {task["id"]: task for task in db["pending"]}
        for label, (action, nodes) in screen.items.items():
            if label not in entry["controls"]:
                entry["controls"].append(label)
            if len(nodes) != 1:
                entry["omitted"]["선택자 중복"] = 1
                continue
            if (action_group(action), action["name"]) in self.entry_boundaries:
                entry["omitted"]["메뉴 범위 밖의 형제 메뉴"] = 1
                continue
            op = operation(action)
            role = list(op)
            probe = scroll_probe if op[0] != "movement" else semantic
            slot = navigation_slot(key, action, context)
            if slot and slot in db.get("visited_navigation", {}):
                continue
            if op[0] in ("item", "section"):
                # Sample each distinct control layout, including unavailable/preview variants.
                node = nodes[0]
                role.extend(
                    [
                        template(action.get("id", "")),
                        node.cls,
                        node.ancestors[-2:],
                        sorted(
                            {
                                template(n.rid)
                                for n in screen.nodes
                                if n.rid
                                and n.bounds != node.bounds
                                and n.bounds[0] >= node.bounds[0]
                                and n.bounds[1] >= node.bounds[1]
                                and n.bounds[2] <= node.bounds[2]
                                and n.bounds[3] <= node.bounds[3]
                            }
                        ),
                    ]
                )
            elif op[0] == "weekday":
                role.append(action["name"])
                group = action_group(action)
                strip = {a["name"] for a, _ in screen.items.values() if action_group(a) == group}
                strip.update(
                    screen.anchor_label(n) for n in screen.selected if screen.nav_group(n) == group
                )
                probe = short_id([screen.activity, group, sorted(strip), context.get("overlay_host")])
            if action["kind"] == "scroll":
                probe = scroll_probe
                history = db.setdefault("scroll_history", {}).setdefault(
                    probe, {"seen": [], "positions": [], "flat": 0}
                )
                pages = sum(t.get("scroll_probe") == probe for t in path)
                if db["scroll_pages"] is not None and pages >= db["scroll_pages"]:
                    db["limits_seen"][key] = "scroll_limit"
                    continue
                if history.get("stop"):
                    continue
                view = (screen.scroll_position or screen.viewport) if pages else "initial"
                role.append(view)
            ident = short_id([probe, role])
            if (
                op[0] == "section"
                and getattr(self, "deepening", False)
                and self.phase == "feature-expansion"
            ):
                ident = short_id([ident, [short_id(t["action"]) for t in path]])
            retry = (
                getattr(self, "deepening", False)
                and self.phase == "feature-expansion"
                and action.get("role") in ("section", "comments", "own_comments", "comment_options")
                and ident in db["failures"]
                and ident not in queued
                and ident not in self.expansion_retries
            )
            if retry:
                self.expansion_retries.add(ident)
            if ident in self.scheduled:
                pending = queued.get(ident)
                if pending and len(path) < len(pending["path"]):
                    pending.update(path=path, action=action, source=key)
                if not retry:
                    continue
            else:
                self.scheduled.add(ident)
                db["scheduled"].append(ident)
            task = {"path": path, "action": action, "source": key, "id": ident}
            if getattr(self, "phase", "") == "feature-expansion":
                task["phase"] = self.phase
            if action["kind"] == "scroll":
                task["scroll_probe"] = probe
            db["pending"].append(task)
            queued[ident] = task

    def expand_saved(self, initial, requested):
        db = self.db
        ids = [
            rid for rid in db["routes"] if rid in requested or db["feature_names"].get(rid) in requested
        ]
        if set(requested) - set(ids) - {db["feature_names"].get(rid) for rid in ids}:
            raise ValueError("UNKNOWN_FEATURE_TO_EXPAND")
        summary = db.setdefault("expansion_results", {})
        self.phase = "feature-expansion"
        for rid in ids:
            path = db["routes"][rid]
            try:
                dest, _ = self.follow(path)
            except (ValueError, TimeoutError) as exc:
                summary[rid] = {
                    "status": "STALE_PREFIX",
                    "reason": str(exc)[:120],
                    "checkpoint": getattr(exc, "checkpoint", None),
                }
                if getattr(exc, "reason", str(exc)) in (
                    "DESTINATION_MISMATCH",
                    "STALE_OR_AMBIGUOUS_SELECTOR",
                    "SCROLL_LANDING_MISMATCH",
                    "WORK_IDENTITY_UNCONFIRMED",
                ):
                    db.setdefault("stale_representatives", {})[rid] = summary[rid]["reason"]
            else:
                self.enqueue(dest, path)
                summary[rid] = {"status": "PREFIX_MATCHED"}
                db.get("stale_representatives", {}).pop(rid, None)
        # A changing feed can invalidate every saved item. A fresh row starts a new
        # concrete path at the live root; it never inherits the old item's identity.
        families = {
            p[0]["action"].get("id")
            for rid in ids
            if (p := db["routes"][rid]) and operation(p[0]["action"])[0] == "item"
        }
        initial = self.root()
        for a, nodes in initial.items.values():
            if len(nodes) != 1 or operation(a)[0] != "item" or a.get("id") not in families:
                continue
            ident = short_id(["expand-from-root", initial.key, a])
            if ident not in self.scheduled:
                db["pending"].append(
                    {"id": ident, "path": [], "source": initial.key, "action": a, "phase": self.phase}
                )
                self.scheduled.add(ident)
                db["scheduled"].append(ident)
                families.remove(a.get("id"))
        return initial

    def enter_focused_path(self, initial, labels):
        """Observe every requested hop anew; a stored path is never spliced to a new item."""
        current, path = initial, []
        context = observe_surface(current)
        for label in labels:
            if any(label in (current.anchor_label(n), n.rid) for n in current.selected):
                continue
            choices = []
            for a, nodes in current.items.values():
                if len(nodes) != 1 or a["kind"] not in ("menu", "tab", "filter", "work"):
                    continue
                if (action_group(a), a["name"]) in self.entry_boundaries:
                    continue
                n = nodes[0]
                typed = ITEM_LABEL.search(label_for(n))
                if label in (a["name"], a.get("id"), label_for(n)) or (
                    a["kind"] == "work" and (label in n.labels or typed and typed[1].strip() == label)
                ):
                    choices.append(a)
            if len(choices) != 1:
                raise ValueError("FOCUS_ENTRY_NOT_UNIQUE: " + label)
            a = choices[0]
            n = current.resolve(a)
            if a["kind"] == "work" and a.get("role") != "section" and n and label in n.labels:
                a = dict(a, item_key=text_key(label), target_tokens=[text_key(label)])
            dest = self.step(current, a)
            if dest.key == current.key or dest.key in self.outside_anchors:
                raise ValueError("FOCUS_ENTRY_LANDING_UNCONFIRMED")
            context = observe_surface(dest, a, current, context)
            path.append({"from": current.key, "action": a, "to": dest.key, "context": context})
            fid, name = observed_feature(current, a, dest, context)
            if fid and (fid not in self.db["routes"] or fid in self.db.get("stale_representatives", {})):
                self.db["routes"][fid] = path.copy()
                self.db["feature_names"][fid] = name
                self.db.setdefault("feature_origins", {})[fid] = "feature-expansion"
                self.db.get("stale_representatives", {}).pop(fid, None)
            current = dest
        self.enqueue(current, path)
        return current, path

    def scroll_landing(self, task, source, dest):
        probe = task["scroll_probe"]
        history = self.db["scroll_history"][probe]

        def roles(screen):
            return {
                short_id([operation(a), a.get("id", "") if a["kind"] == "work" else ""])
                for a, _ in screen.items.values()
            }

        seen = set(history["seen"]) | roles(source)
        new = roles(dest) - seen
        history["seen"] = sorted(seen | new)
        history["flat"] = 0 if new else history["flat"] + 1
        positions = history["positions"]
        start = short_id([source.key, source.scroll_position or source.viewport])
        end = short_id([dest.key, dest.scroll_position or dest.viewport])
        if start not in positions:
            positions.append(start)
        if start == end:
            history["stop"] = "SCROLL_END"
        elif end in positions:
            history["stop"] = "SCROLL_CYCLE"
        elif self.db.get("scroll_plateau") and history["flat"] >= self.db["scroll_plateau"]:
            history["stop"] = "SCROLL_SATURATED"
            self.db["limits_seen"][dest.key] = "SCROLL_SATURATED"
        else:
            positions.append(end)
        return history.get("stop")

    def discover(
        self,
        maximum=None,
        depth=None,
        scroll_pages=None,
        resume=False,
        fixture=None,
        menu=(),
        scroll_plateau=None,
        deepen=(),
        via=(),
        qa_actions=False,
    ):
        self.dir.mkdir(parents=True, exist_ok=True)
        if self.file.exists() != resume:
            raise ValueError("Use --resume for an existing discovery, or choose a new run directory")
        if not resume and any(self.dir.iterdir()):
            raise ValueError("New run directory must be empty")
        measured = installation(self.d)
        run_id = read(self.file)["run_id"] if resume else uuid.uuid4().hex
        if resume:
            saved = read(self.file)
            if saved.get("planner") != "feature-bfs-v1":
                raise ValueError(
                    "LEGACY_TRAVERSAL: use a new directory for feature BFS, or feature-pack to summarize the previous run"
                )
            scope = read(self.dir / "scope.json")
            self.entry_labels = scope.get("entry_labels", [])
            self.entry_steps = scope.get("entry_steps", [])
            if menu and list(menu) != list(self.entry_labels):
                raise ValueError("DISCOVERY_MENU_CHANGED")
            previous = (
                read(self.dir / "discovery.json") if (self.dir / "discovery.json").exists() else {}
            )
            expected_scope = saved.get("scope_sha256", previous.get("scope_sha256"))
            expected_fixture = saved.get(
                "fixture_sha256", previous.get("context", {}).get("fixture_sha256")
            )
            if (
                expected_scope
                and sha(self.dir / "scope.json") != expected_scope
                or expected_fixture
                and sha(self.dir / "navigation-fixture.json") != expected_fixture
                or fixture
                and sha(fixture) != sha(self.dir / "navigation-fixture.json")
            ):
                raise ValueError("DISCOVERY_CONTEXT_CHANGED")
        else:
            self.entry_labels = tuple(menu)
        fixed_file = (
            self.dir / "navigation-fixture.json"
            if resume and read(self.dir / "scope.json")["profile"] == "controlled"
            else fixture
        )
        if fixed_file:
            if not self.reset_provider:
                raise ValueError("MISSING_RESET_PROVIDER")
            config = read(fixed_file)
            if not config.get("consent_state"):
                raise ValueError("FIXTURE_CONSENT_REQUIRED")
            reset_with_receipts(
                self.reset_provider,
                run_id,
                uuid.uuid4().hex,
                self.d.app,
                fixed_file,
                {"fixture_sha256": sha(fixed_file), "consent_state": config["consent_state"]},
            )
        self.d.viewport_version = scope.get("viewport_version", 1) if resume else 3
        self.d.qa_actions = bool(scope.get("qa_actions")) if resume else qa_actions
        if resume and qa_actions and not self.d.qa_actions:
            raise ValueError("QA_ACTIONS_REQUIRE_NEW_RUN")
        initial = self.root()
        if resume:
            self.db = read(self.file)
            if (
                measured != self.db["installation"]
                or initial.key != self.db["root"]
                or read(self.dir / "scope.json")["app_id"] != self.d.app
            ):
                raise ValueError("DISCOVERY_CONTEXT_CHANGED")
        else:
            scope = {
                "app_id": self.d.app,
                "platform": "android",
                "viewport_version": self.d.viewport_version,
                "profile": "controlled" if fixture else "public-ui",
                "root": initial.key,
                "installation": measured,
                "device_model": self.d.shell("getprop", "ro.product.model"),
                "menu": {
                    "root_anchor_id": initial.key,
                    "boundary_control_ids": [],
                    "reversible_control_ids": [],
                },
                "checks": [],
            }
            if self.entry_labels:
                scope.update(entry_labels=self.entry_labels, entry_steps=self.entry_steps)
            if self.d.qa_actions:
                scope["qa_actions"] = True
            write(self.dir / "scope.json", scope)
            if fixture:
                (self.dir / "navigation-fixture.json").write_bytes(fixture.read_bytes())
            else:
                write(
                    self.dir / "navigation-fixture.json",
                    {
                        "root": initial.key,
                        "reset": "restart-with-data",
                        "server_fixture": "unavailable",
                        "consent_state": "unobserved",
                    },
                )
            version = self.version()
            self.db = {
                "run_id": run_id,
                "root": initial.key,
                "installation": measured,
                "maestro_version": version,
                "depth": depth,
                "scroll_pages": scroll_pages,
                "scroll_plateau": scroll_plateau,
                "scheduled": [],
                "pending": [],
                "routes": {},
                "feature_names": {},
                "failures": {},
                "limits_seen": {},
                "screens": {},
                "examined": 0,
            }
        db = self.db
        if "run_id" in db and "flow_evidence" in db and self.flow_evidence is not db["flow_evidence"]:
            for key, value in self.flow_evidence.items():
                if isinstance(value, dict):
                    db["flow_evidence"].setdefault(key, {}).update(value)
                else:
                    db["flow_evidence"][key] = value
            self.flow_evidence = db["flow_evidence"]
        elif "run_id" in db:
            db["flow_evidence"] = self.flow_evidence
        stats = db.setdefault("movement", {})
        for label in (
            "in_place",
            "return_attempts",
            "confirmed_returns",
            "local_prefix_steps",
            "root_recoveries",
            "recovery_prefix_steps",
            "app_restarts",
            "ui_requests",
        ):
            stats.setdefault(label, 0)
        stats["app_restarts"] += self.restarts
        stats["ui_requests"] += self.action_requests
        db["planner"] = "feature-bfs-v1"
        db["scope_sha256"] = sha(self.dir / "scope.json")
        db["fixture_sha256"] = sha(self.dir / "navigation-fixture.json")
        self.scheduled = set(db["scheduled"])
        tab_features = {}
        for rid, path in db["routes"].items():
            tab = selected_bottom_tab(path[-1]["action"], path[-1]["to"])
            if tab:
                tab_features.setdefault(tab, rid)
        db["traversal_status"] = "RUNNING"
        root_context = observe_surface(initial)
        if "visited_navigation" not in db:
            visited = db["visited_navigation"] = {}
            for path in db["routes"].values():
                parent = root_context
                for step in path:
                    slot = navigation_slot(step["from"], step["action"], parent)
                    if slot:
                        visited[slot] = step["context"]["surface"]
                    parent = step["context"]
            db["pending"] = [
                t
                for t in db["pending"]
                if navigation_slot(
                    t["source"], t["action"], t["path"][-1]["context"] if t["path"] else root_context
                )
                not in visited
            ]
        self.enqueue(initial, [])
        self.deepening = bool(deepen or via)
        self.expansion_retries = set()
        if deepen:
            initial = self.expand_saved(initial, deepen)
        start_path = []
        if via:
            self.phase = "feature-expansion"
            initial, start_path = self.enter_focused_path(initial, via)
        write(self.file, db)
        render_tree(self.dir, db, app=self.d.app)
        if resume and db["routes"]:
            self.snapshot()
        current = initial
        current_path = start_path
        cursor = start_path or db.get("branch_cursor", [])
        attempted = 0
        while maximum is None or attempted < maximum:
            if not db["pending"]:
                break
            attempted += 1
            t = min(db["pending"], key=lambda task: self.next_branch(task, cursor))
            self.phase = t.get("phase", "bfs")
            p, a = t["path"], t["action"]
            before = self.restarts
            before_requests = self.action_requests
            positioned = False
            try:
                current = self.position(current, current_path, p)
                if current.key != t["source"]:
                    raise ValueError("SOURCE_MISMATCH")
                positioned = True
                dest = self.step(current, a, p[-1].get("viewport") if p else None)
                if dest.key in self.outside_anchors:
                    raise ValueError("OUTSIDE_MENU")
                scroll_stop = self.scroll_landing(t, current, dest) if a["kind"] == "scroll" else None
                if dest.key == current.key and a["kind"] != "scroll":
                    raise ValueError("NO_OBSERVABLE_TRANSITION")
                transition = {"from": current.key, "action": a, "to": dest.key}
                parent_context = p[-1]["context"] if p else observe_surface(current)
                context = observe_surface(dest, a, current, parent_context)
                transition["context"] = context
                if a.get("group"):
                    selected = {
                        current.anchor_label(n)
                        for n in current.selected
                        if current.nav_group(n) == a["group"]
                    }
                    inverses = [
                        act
                        for act, ns in dest.items.values()
                        if len(ns) == 1
                        and act.get("group") == a["group"]
                        and act["name"] in selected
                        and act["kind"] in ("tab", "filter")
                    ]
                    if len(inverses) == 1:
                        transition["inverse"] = inverses[0]
                if a["kind"] == "scroll":
                    transition["viewport"] = dest.viewport
                    transition["scroll_probe"] = t["scroll_probe"]
                path = p + [transition]
                fid, name = observed_feature(current, a, dest, context)
                tab = selected_bottom_tab(a, dest.key)
                if tab and fid:
                    fid = tab_features.setdefault(tab, fid)
                if fid and (fid not in db["routes"] or fid in db.get("stale_representatives", {})):
                    db["routes"][fid] = path
                    db["feature_names"][fid] = name
                    db.setdefault("feature_origins", {})[fid] = self.phase
                    db.get("stale_representatives", {}).pop(fid, None)
                slot = navigation_slot(current.key, a, parent_context)
                if slot:
                    db.setdefault("visited_navigation", {})[slot] = context["surface"]
                    db["pending"] = [
                        task
                        for task in db["pending"]
                        if task is t
                        or navigation_slot(
                            task["source"],
                            task["action"],
                            task["path"][-1]["context"] if task["path"] else root_context,
                        )
                        != slot
                    ]
                current, current_path = dest, path
                if a["kind"] != "scroll":
                    # Cancel, toolbar Up and system Back can all close a branch.
                    current_path = next(
                        (p[:i] for i in range(len(p) - 1, -1, -1) if self.at(dest, p[:i])), path
                    )
                if scroll_stop == "SCROLL_END":
                    current_path = p
                db["failures"].pop(t["id"], None)
                self.enqueue(dest, current_path)
                cursor = current_path
            except (ValueError, RuntimeError, TimeoutError) as exc:
                reason = exc.reason if isinstance(exc, ReplayError) else str(exc)
                db["failures"][t["id"]] = {
                    "from": t["source"],
                    "action": a,
                    "reason": reason[:140],
                }
                current = None
                if positioned and reason in (
                    "STALE_OR_AMBIGUOUS_SELECTOR",
                    "NO_OBSERVABLE_TRANSITION",
                    "NO_UNIQUE_CONTENT_LABEL",
                    "CLIPPED_SELECTOR",
                    "VIEWPORT_CHANGED",
                ):
                    try:
                        candidate = self.d.observe()
                        if self.at(candidate, p):
                            current, current_path = candidate, p
                    except ValueError:
                        pass
                cursor = p
            db["branch_cursor"] = cursor if len(db["pending"]) > 1 else []
            stats["app_restarts"] += self.restarts - before
            stats["ui_requests"] += self.action_requests - before_requests
            db["pending"].remove(t)
            db["examined"] += 1
            write(self.file, db)
            render_tree(self.dir, db, app=self.d.app)
            if db["pending"] and min(len(task["path"]) for task in db["pending"]) > len(p):
                self.snapshot()
            if db["examined"] % 5 == 0:
                print(
                    f"examined={db['examined']} routes={len(db['routes'])} pending={len(db['pending'])}",
                    flush=True,
                )
        db["traversal_status"] = "PAUSED" if db["pending"] else "FRONTIER_EXHAUSTED"
        write(self.file, db)
        self.snapshot()

    def snapshot(self):
        db = self.db

        def state(s, viewport=None):
            return {"anchor": s, "mode": "viewport/" + viewport if viewport else "normal", "flags": {}}

        gaps = [
            {"gap_id": "observed-scope", "reason": "coverage_limited_to_observed_ui_and_current_fixture"}
        ]
        if self.entry_labels:
            gaps.append(
                {
                    "gap_id": "menu-ownership",
                    "reason": "shared_destinations_have_no_observable_menu_owner",
                }
            )
        gaps.extend({"gap_id": "pending-" + t["id"], "reason": "not_attempted"} for t in db["pending"])
        gaps.extend({"gap_id": k, "reason": v["reason"]} for k, v in db["failures"].items())
        for k, v in db["screens"].items():
            for reason in v["omitted"]:
                gaps.append({"gap_id": short_id([k, reason]), "reason": k + " · " + reason})
            if v.get("other_contexts"):
                gaps.append(
                    {
                        "gap_id": short_id([k, "other_contexts"]),
                        "reason": k + " · 공통 컨트롤의 추가 출발 문맥",
                    }
                )
        gaps.extend(
            {"gap_id": short_id([k, v]), "reason": k + " · " + v} for k, v in db["limits_seen"].items()
        )
        boundaries = [
            {"state": state(k), "selector_id": v["selector_id"], "reason": v["reason"]}
            for k, entry in db["screens"].items()
            for v in entry.get("unhandled", {}).values()
            if v["reason"]
            in ("계정·거래·외부 동작", "설정 변경", "사용자 제외 · 삭제·지우기·탈퇴·로그아웃")
        ]
        routes = []
        for ident, path in db["routes"].items():
            steps = route_steps(path)
            routes.append({"route_id": ident, "steps": steps})
        previous = self.dir / "discovery.json"
        if previous.exists() and (self.dir / "navigation-replay.json").exists():
            prior = sha(previous)
            if read(self.dir / "navigation-replay.json").get("discovery_sha256") == prior:
                archive = self.dir / "history" / prior
                archive.mkdir(parents=True, exist_ok=True)
                for name in ("discovery.json", "actions.json", "replay.json", "navigation-replay.json"):
                    source = self.dir / name
                    if source.exists():
                        shutil.copyfile(source, archive / name)
                verdicts = self.dir / "maestro-verification.json"
                flow_index = self.dir / "maestro-flows" / "index.json"
                if (
                    verdicts.exists()
                    and flow_index.exists()
                    and read(verdicts).get("discovery_sha256") == prior
                    and read(flow_index).get("discovery_sha256") == prior
                ):
                    for name in ("maestro-verification.json", "features.zip"):
                        source = self.dir / name
                        if source.exists():
                            shutil.copyfile(source, archive / name)
        write(
            self.dir / "actions.json",
            {short_id(t["action"]): t["action"] for p in db["routes"].values() for t in p},
        )
        write(
            self.dir / "discovery.json",
            {
                "kind": "DiscoverySnapshot",
                "schema_version": "1.0",
                "run_id": db["run_id"],
                "scope_sha256": sha(self.dir / "scope.json"),
                "context": {
                    "app_sha256": db["installation"]["apks"]["base.apk"],
                    "fixture_sha256": sha(self.dir / "navigation-fixture.json"),
                    "os_build": db["installation"]["os_build"],
                    "maestro_version": db["maestro_version"],
                    "consent_state": read(self.dir / "navigation-fixture.json").get(
                        "consent_state", "unobserved"
                    ),
                },
                "frontier": "PARTIAL",
                "boundaries": boundaries,
                "gaps": gaps,
                "routes": routes,
            },
        )
        publish(self.dir)
