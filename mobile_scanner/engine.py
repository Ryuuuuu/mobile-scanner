import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from .android import short_id
from .flow_evidence import binding_key, capture, node_selector
from .sections import can_reveal, reader_canvas, reader_headings, text_key
from .comments import comment_screen
from .maestro import executable


def replace_file(source, target):
    # Sync clients can hold a just-written Windows file briefly without delete sharing.
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
    try:
        replace_file(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def route_steps(path):
    def state(anchor, view):
        return {"anchor": anchor, "mode": "viewport/" + view if view else "normal", "flags": {}}

    steps = []
    prior_view = None
    for i, t in enumerate(path, 1):
        a = t["action"]
        if a["kind"] == "back":
            op = {"op": "navigate_up"}
        elif a["kind"] == "scroll":
            op = {"op": "scroll", "direction": "down", "selector_id": short_id(a)}
        else:
            op = {"op": "open_view", "selector_id": short_id(a)}
        steps.append(
            {
                "checkpoint": "step-" + str(i),
                "from": state(t["from"], prior_view),
                "action": op,
                "to": state(t["to"], t.get("viewport")),
            }
        )
        prior_view = t.get("viewport")
    return steps


def installation(device):
    apks = sorted(
        line.removeprefix("package:") for line in device.shell("pm", "path", device.app).splitlines()
    )
    hashes = {}
    for path in apks:
        match = re.match(r"^([a-f0-9]{64})\s", device.shell("sha256sum", path))
        if not match:
            raise RuntimeError("Could not measure installed APK")
        hashes[path.rsplit("/", 1)[-1]] = match[1]
    return {"apks": hashes, "os_build": device.shell("getprop", "ro.build.fingerprint")}


class Navigator:
    def __init__(self, device, folder, reset_provider=None):
        self.restarts = 0
        self.flow_evidence = {}
        self.action_requests = 0
        self.d = device
        self.dir = Path(folder)
        self.file = self.dir / "exploration.json"
        self.root_key = None
        self.reset_provider = reset_provider
        self.entry_labels = ()
        self.entry_steps = []
        self.outside_anchors = set()
        self.entry_boundaries = set()

    def version(self):
        return (
            subprocess.check_output([executable(), "--version"], text=True, timeout=30)
            .strip()
            .splitlines()[-1]
        )

    def enter_menu(self, screen):
        recorded = bool(self.entry_steps)
        for index, label in enumerate(self.entry_labels):
            active = {
                (screen.nav_group(n), screen.anchor_label(n))
                for n in screen.selected
                if screen.nav_group(n) and label in (screen.anchor_label(n), n.rid)
            }
            if recorded:
                step = self.entry_steps[index]
                if screen.key != step["from"]:
                    raise ValueError("MENU_ENTRY_SOURCE_MISMATCH")
                action = step["action"]
                if action is not None and (
                    action["kind"] not in ("tab", "filter", "menu") or not screen.resolve(action)
                ):
                    raise ValueError("MENU_ENTRY_SELECTOR_MISSING")
            else:
                choices = [
                    a
                    for a, nodes in screen.items.values()
                    if len(nodes) == 1
                    and a["kind"] in ("tab", "filter", "menu")
                    and (
                        a["name"] == label
                        or a.get("label_key") == short_id(label)
                        or a.get("id") == label
                    )
                ]
                if len(choices) + len(active) != 1:
                    raise ValueError("MENU_ENTRY_NOT_UNIQUE")
                action = choices[0] if choices else None
            if action is None:
                if len(active) != 1 or (recorded and screen.key != step["to"]):
                    raise ValueError("MENU_ENTRY_CHANGED")
                group, selected_name = next(iter(active))
                self.entry_boundaries.update(
                    (group, a["name"])
                    for a, _ in screen.items.values()
                    if a.get("group") == group and a["name"] != selected_name
                )
                if not recorded:
                    self.entry_steps.append({"from": screen.key, "action": None, "to": screen.key})
                continue
            siblings = [
                a
                for a, _ in screen.items.values()
                if a.get("group") and a.get("group") == action.get("group")
            ]
            # Include the initially selected sibling: it is absent from this screen's actions.
            for n in screen.selected:
                if screen.nav_group(n) and screen.nav_group(n) == action.get("group"):
                    self.entry_boundaries.add((action["group"], screen.anchor_label(n)))
            self.entry_boundaries.update((a["group"], a["name"]) for a in siblings if a != action)
            origin = screen.key
            self.outside_anchors.add(origin)
            screen = self.step(screen, action)
            if recorded and screen.key != step["to"]:
                until = time.monotonic() + 3
                while screen.key != step["to"] and time.monotonic() < until:
                    screen = self.d.settled(timeout=3)
            if screen.key == origin or (recorded and screen.key != step["to"]):
                raise ValueError("MENU_ENTRY_LANDING_MISMATCH")
            if not recorded:
                self.entry_steps.append({"from": origin, "action": action, "to": screen.key})
        return screen

    def root(self, cold=True):
        if not cold and self.root_key:
            try:
                s = self.d.observe()
                if s.key == self.root_key:
                    return s
                # A generic selected tab at launch can be used to return to the root.
                for a, ns in s.items.values():
                    if (
                        a["kind"] == "tab"
                        and a["name"] in getattr(self, "root_tabs", [])
                        and len(ns) == 1
                    ):
                        self.action_requests += 1
                        self.d.perform_on(s, a)
                        s = self.d.settled()
                        if s.key == self.root_key:
                            return s
                        break
            except ValueError:
                pass
        self.d.restart()
        self.restarts += 1
        last = None
        deadline = time.monotonic() + 24
        while time.monotonic() < deadline:
            last = self.d.settled(timeout=22)
            if not last.dismiss:
                if self.entry_steps and last.key != self.entry_steps[0]["from"]:
                    time.sleep(0.25)
                    continue
                if self.entry_labels:
                    last = self.enter_menu(last)
                if self.root_key and last.key != self.root_key:
                    if self.entry_labels:
                        raise ValueError("MENU_ENTRY_CHANGED")
                    time.sleep(0.35)
                    continue
                self.root_key = last.key
                capture(self.flow_evidence, last, None)
                self.root_tabs = [last.anchor_label(n) for n in last.selected]
                return last
            node = last.resolve(last.dismiss)
            if node:
                sel = node_selector(last, node, prefer_text=True)
                if sel and "id" in sel and "text" in sel:
                    dismissals = self.flow_evidence.setdefault("dismissals", [])
                    if sel not in dismissals:
                        dismissals.append(sel)
            self.action_requests += 1
            self.d.perform(last.dismiss)
        raise ValueError("ROOT_NOT_REACHED" if not last else "ROOT_IDENTITY_MISMATCH: " + last.key)

    def confirm_section(self, screen, action):
        canvas = reader_canvas(screen)
        if not canvas:
            raise ValueError("READER_SURFACE_UNCONFIRMED")
        surface = node_selector(screen, canvas)
        headings = reader_headings(screen)
        revealed = False
        if not headings and surface and can_reveal(screen, canvas):
            self.action_requests += 1
            self.d.reveal_reader(surface)
            screen = self.d.settled()
            canvas = reader_canvas(screen)
            if not canvas or node_selector(screen, canvas) != surface:
                raise ValueError("READER_SURFACE_CHANGED")
            headings = reader_headings(screen)
            revealed = True
        matches = [n for n in headings if any(text_key(t) == action["label_key"] for t in n.own)]
        heading = node_selector(screen, matches[0], prefer_text=True) if len(matches) == 1 else None
        if not surface or not heading or "text" not in heading:
            raise ValueError("SECTION_TITLE_UNCONFIRMED")
        self._reader_anchor = (screen.key, action)
        return screen, {
            "surface": surface,
            "title": heading,
            "revealed": revealed,
            "can_reveal": bool(revealed or can_reveal(screen, canvas)),
        }

    def step(self, s, a, expected_viewport=None):
        fresh = self.d.observe()
        saved = getattr(self, "_reader_anchor", None)
        if fresh.key != s.key and saved and saved[0] == s.key and reader_canvas(fresh):
            fresh, _ = self.confirm_section(fresh, saved[1])
        if fresh.key != s.key:
            raise ValueError("SOURCE_CHANGED")
        if expected_viewport is not None and fresh.viewport != expected_viewport:
            raise ValueError("SOURCE_VIEWPORT_MISMATCH")
        if a["kind"] == "scroll" and fresh.viewport != s.viewport:
            raise ValueError("VIEWPORT_CHANGED")
        self.action_requests += 1
        self.d.perform_on(fresh, a)
        end = self.d.settled()
        if end.key == fresh.key and a["kind"] not in ("scroll", "back"):
            time.sleep(0.40)
            end = self.d.settled()
        if a.get("role") == "section":
            # A previous screen or a loading frame may settle before the canvas is
            # attached. Only observe during that interval.
            deadline = time.monotonic() + 4
            while not reader_canvas(end) and time.monotonic() < deadline:
                time.sleep(0.2)
                end = self.d.observe()
            end, proof = self.confirm_section(end, a)
            self.flow_evidence.setdefault("readers", {})[binding_key(end.key, a)] = proof
        elif a["kind"] == "work" and not end.confirms_content(a["target_tokens"]):
            raise ValueError("WORK_IDENTITY_UNCONFIRMED")
        if a.get("role") in ("comments", "own_comments"):
            deadline = time.monotonic() + 5
            while not comment_screen(end) and time.monotonic() < deadline:
                time.sleep(0.2)
                try:
                    end = self.d.observe()
                except ValueError as exc:
                    # Window focus can briefly vanish while Android attaches the list.
                    if str(exc) not in ("OUTSIDE_APP", "NO_APP_TREE"):
                        raise
            if not comment_screen(end) and a.get("role") == "comments" and saved and reader_canvas(end):
                # An auto-hiding toolbar can disappear between observation and the tap.
                # Retry once only on the same positively identified chapter.
                end, _ = self.confirm_section(end, saved[1])
                if end.key == fresh.key and end.resolve(a):
                    self.action_requests += 1
                    self.d.perform_on(end, a)
                    end = self.d.settled(timeout=8)
            if not comment_screen(end):
                raise ValueError("COMMENT_LIST_UNCONFIRMED")
        capture(self.flow_evidence, fresh, a, end)
        return end

    def follow(self, path, cold=True):
        before = self.restarts
        try:
            current = self.root(cold)
        except ValueError:
            if cold or self.restarts != before:
                raise
            current = self.root()
        return self.follow_from(current, path)

    def follow_from(self, current, path, initial_view=None):
        observations = []
        for idx, step in enumerate(path, 1):
            try:
                if current.key != step["from"]:
                    raise ValueError("SOURCE_MISMATCH")
                expected_view = path[idx - 2].get("viewport") if idx > 1 else initial_view
                dest = self.step(current, step["action"], expected_view)
                if (
                    dest.key != step["to"]
                    and step["action"].get("group") == "bottom"
                    and dest.activity == step["to"].partition(" / ")[0]
                ):
                    # A hub can remember its last subtab on cold launch.
                    labels = step["to"].partition(" / ")[2].rsplit(" #", 1)[0].split(" · ")
                    choices = [
                        a
                        for a, nodes in dest.items.values()
                        if len(nodes) == 1
                        and a["name"] in labels
                        and (a.get("group", "").startswith("tabs") or a.get("role") == "own_comments")
                    ]
                    if len(choices) == 1:
                        dest = self.step(dest, choices[0])
                observation = {"checkpoint": idx, "from": current.key, "to": dest.key}
                if expected_view is not None:
                    observation["source_viewport"] = current.viewport
                if step["action"]["kind"] == "scroll":
                    observation["landing_viewport"] = dest.viewport
                observations.append(observation)
                if dest.key != step["to"]:
                    raise ValueError("DESTINATION_MISMATCH")
                if "viewport" in step and dest.viewport != step["viewport"]:
                    raise ValueError("SCROLL_LANDING_MISMATCH")
                current = dest
            except ValueError as exc:
                raise ReplayError(str(exc), idx, observations) from exc
        return current, observations


class ReplayError(ValueError):
    def __init__(self, reason, checkpoint, seen):
        super().__init__(reason)
        self.reason, self.checkpoint, self.seen = reason, checkpoint, seen
