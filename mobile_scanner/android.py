import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


def short_id(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[
        :16
    ]


def adb(*args, serial=None):
    cmd = ["adb", *(["-s", serial] if serial else []), *map(str, args)]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=35)
    except subprocess.TimeoutExpired as exc:
        raise ConnectionError("ADB transport timed out; checkpoint retained") from exc
    if result.returncode:
        error = result.stderr.decode(errors="replace")[:180]
        if re.search(
            r"device.*(?:offline|not found|unauthorized)|no devices/emulators|transport.*closed",
            error,
            re.I,
        ):
            raise ConnectionError("Android device unavailable; checkpoint retained")
        raise RuntimeError("ADB failed: " + error)
    return result.stdout.decode("utf-8", errors="replace").strip()


@contextmanager
def device_lease(serial):
    path = Path(tempfile.gettempdir()) / ("mobile-scanner-" + short_id(serial) + ".lock")
    with path.open("a+b") as f:
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def payload(text):
    for line in text.splitlines():
        if line.lstrip().startswith("{"):
            return json.loads(line)
    raise RuntimeError("Unsupported Maestro MCP response")


@dataclass
class Node:
    rid: str
    own: tuple
    labels: tuple
    bounds: tuple
    selected: bool
    clickable: bool
    scroll: bool
    ancestors: tuple
    full_id: str
    toggle: bool
    cls: str
    inside_scroll: bool
    heading: bool
    disclosure: bool
    child_ids: tuple = ()


def app_nodes(elements, app):
    nodes = []

    def collect(n, ancestors, inside_scroll=False):
        rid = n.get("rid", "")
        # Maestro may wrap every window in a disabled synthetic root. Each child
        # exposes its own enabled state and package ownership.
        if n.get("package") and n["package"] != app:
            return (), ()
        if ":id/" in rid and not rid.startswith((app + ":", "android:")):
            return (), ()
        local = rid.rsplit("/", 1)[-1]
        own = tuple(t.strip() for t in (n.get("txt", ""), n.get("a11y", "")) if t.strip())
        desc = list(own)
        child_ids = []
        for c in n.get("c", []):
            labels, ids = collect(
                c, ancestors + ((local,) if local else ()), inside_scroll or bool(n.get("scroll"))
            )
            desc.extend(labels)
            child_ids.extend(ids)
        bounds = tuple(map(int, re.findall(r"-?\d+", n.get("b", ""))))
        if (
            len(bounds) == 4
            and bounds[2] > bounds[0]
            and bounds[3] > bounds[1]
            and n.get("enabled", True)
        ):
            nodes.append(
                Node(
                    local,
                    own,
                    tuple(dict.fromkeys(desc)),
                    bounds,
                    n.get("selected", False),
                    n.get("clickable", False),
                    n.get("scroll", False),
                    ancestors,
                    rid,
                    bool(
                        n.get("checked")
                        or n.get("checkable")
                        or any(x in n.get("cls", "") for x in ("Switch", "CheckBox"))
                    ),
                    n.get("cls", "").rsplit(".", 1)[-1],
                    inside_scroll,
                    n.get("heading") is True,
                    any(
                        re.search(
                            r"chevron|disclosure|navigate_next|arrow_(right|forward|end)",
                            c.get("rid", "").rsplit("/", 1)[-1],
                            re.I,
                        )
                        for c in n.get("c", [])
                        if not c.get("clickable") and c.get("enabled", True)
                    ),
                    tuple(dict.fromkeys(child_ids)) if n.get("clickable") else (),
                )
            )
        return desc, tuple(dict.fromkeys(([local] if local else []) + child_ids))

    def owned(n):
        return (
            n.get("package") == app
            or n.get("rid", "").startswith(app + ":")
            or any(owned(c) for c in n.get("c", []))
        )

    for tree in elements:
        if owned(tree):
            collect(tree, ())
    return nodes


def android_xml_nodes(data, app):
    start, end = data.find("<?xml"), data.rfind("</hierarchy>")
    if start < 0 or end < 0:
        return []
    root = ET.fromstring(data[start : end + len("</hierarchy>")])

    def convert(node):
        attrs = node.attrib
        return {
            "package": attrs.get("package", ""),
            "rid": attrs.get("resource-id", ""),
            "cls": attrs.get("class", ""),
            "txt": attrs.get("text", ""),
            "b": attrs.get("bounds", ""),
            "a11y": attrs.get("content-desc", ""),
            **{
                k: attrs.get(k) == "true"
                for k in ("selected", "clickable", "checked", "checkable", "enabled", "heading")
            },
            "scroll": attrs.get("scrollable") == "true",
            "c": [convert(c) for c in node],
        }

    return app_nodes([convert(n) for n in root], app)


class Android:
    def __init__(self, maestro, serial, app):
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+", app):
            raise ValueError("Invalid Android package name")
        self.m = maestro
        self.serial = serial
        self.app = app
        self.entry = self.shell("cmd", "package", "resolve-activity", "--brief", app).splitlines()[-1]
        if not self.entry.startswith(app + "/"):
            raise RuntimeError("Launcher activity not installed")
        self.width, self.height = map(int, re.findall(r"(\d+)x(\d+)", self.shell("wm", "size"))[-1])
        devices = payload(self.m.call("list_devices"))["devices"]
        if not any(d["device_id"] == serial and d.get("connected") for d in devices):
            raise RuntimeError("Maestro did not find the selected device")

    def shell(self, *args):
        return adb("shell", *args, serial=self.serial)

    def activity(self):
        # Pin an actual foreground window, not an activity merely retained in the back stack.
        dump = self.shell("dumpsys", "window", "displays")
        match = re.search(r"mCurrentFocus=Window\{[^\n]*?\bu\d+\s+([\w.]+)/([\w.$]+)", dump)
        if not match and "mCurrentFocus" not in dump:
            dump = self.shell("dumpsys", "window")
            match = re.search(r"mCurrentFocus=Window\{[^\n]*?\bu\d+\s+([\w.]+)/([\w.$]+)", dump)
        return match[2] if match and match[1] == self.app else ""

    def observe(self):
        from .ui import Screen

        activity = self.activity()
        if not activity:
            raise ValueError("OUTSIDE_APP")
        tree = payload(self.m.call("inspect_screen", device_id=self.serial))
        nodes = app_nodes(tree["elements"], self.app)
        if not nodes:
            # Compact MCP can omit package ownership in fully anonymous Compose trees.
            nodes = android_xml_nodes(
                adb("exec-out", "uiautomator", "dump", "/dev/tty", serial=self.serial), self.app
            )
            if not nodes:
                raise ValueError("NO_APP_TREE")
        version = getattr(self, "viewport_version", 1)
        functional = version >= 3
        screen = Screen(
            activity,
            nodes,
            self.width,
            self.height,
            functional=functional,
            qa_actions=getattr(self, "qa_actions", False),
        )
        if version >= 2 and screen.scroll_position:
            screen.viewport = screen.scroll_position
        return screen

    def settled(self, timeout=5):
        deadline = time.monotonic() + timeout
        previous = None
        while time.monotonic() < deadline:
            try:
                screen = self.observe()
                if screen.key == previous and screen.identifiable:
                    return screen
                previous = screen.key
            except ValueError:
                previous = None
            time.sleep(0.18)
        raise ValueError("NO_STABLE_APP_SCREEN")

    def restart(self):
        self.shell("am", "force-stop", self.app)
        self.shell("am", "start", "-W", "-n", self.entry)

    def perform(self, action):
        # Coordinates exist only for the freshly matched, unique visible control.
        screen = self.observe()
        return self.perform_on(screen, action)

    def reveal_reader(self, selector):
        flow = (
            "appId: "
            + self.app
            + "\n---\n- assertNotVisible: "
            + json.dumps({**selector, "index": 1})
            + "\n- tapOn: "
            + json.dumps(selector)
            + "\n"
        )
        if not self.activity() or not payload(self.m.call("run", device_id=self.serial, yaml=flow)).get(
            "success"
        ):
            raise ValueError("READER_CONTROLS_UNAVAILABLE")

    def perform_on(self, screen, action):
        if action["kind"] == "back":
            if not self.activity():
                raise ValueError("OUTSIDE_APP")
            self.shell("input", "keyevent", "KEYCODE_BACK")
        else:
            node = screen.resolve(action)
            if not node or not self.activity():
                raise ValueError("STALE_OR_AMBIGUOUS_SELECTOR")
            from .action_policy import forbidden_control

            if forbidden_control(screen, node):
                raise ValueError("USER_EXCLUDED_ACTION")
            x1, y1, x2, y2 = node.bounds
            x1, y1, x2, y2 = max(0, x1), max(0, y1), min(self.width, x2), min(self.height, y2)
            if x2 - x1 < 4 or y2 - y1 < 4:
                raise ValueError("CLIPPED_SELECTOR")
            x, y = (x1 + x2) // 2, (y1 + y2) // 2
            if action["kind"] == "scroll":
                # Scroll within the observed container without touching navigation bars.
                self.shell("input", "swipe", x, y1 + (y2 - y1) * 3 // 4, x, y1 + (y2 - y1) // 4, 360)
            elif action["kind"] == "work":
                # A moving feed requires an identity selector resolved by Maestro at execution time.
                raw = next(
                    (
                        v
                        for v in node.own + node.labels
                        if v.strip() and sum(v in other.own for other in screen.nodes) == 1
                    ),
                    None,
                )
                if not raw:
                    raise ValueError("NO_UNIQUE_CONTENT_LABEL")
                selector = r"^\s*" + r"\s+".join(re.escape(word) for word in raw.split()) + r"\s*$"
                from .ui import item_binding

                binding = item_binding(node, action)
                if binding:
                    selector = binding[1]
                target = {"text": selector}
                if node.rid and binding:
                    from .flow_evidence import resource

                    target.update(resource(node.rid))
                flow = (
                    "appId: "
                    + self.app
                    + "\n---\n- assertNotVisible: "
                    + json.dumps({**target, "index": 1})
                    + "\n- tapOn: "
                    + json.dumps(target, ensure_ascii=False)
                    + "\n"
                )
                try:
                    result = payload(self.m.call("run", device_id=self.serial, yaml=flow))
                except RuntimeError as exc:
                    raise ValueError("CONTENT_SELECTOR_NOT_RESOLVED") from exc
                if not result.get("success"):
                    raise ValueError("FLOW_FAILED")
            else:
                self.shell("input", "tap", x, y)
        time.sleep(0.30)
