import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mobile_scanner.android import short_id
from mobile_scanner.discovery import Discovery
from mobile_scanner.features import observe_surface
from mobile_scanner.route_tree import render_tree
from test_navigation import row, scene


class Museum:
    app = "org.example.building"

    def __init__(self):
        self.children = {
            "Lobby": ["North", "South"],
            "North": ["Cases", "Prints"],
            "Cases": ["Bronze"],
            "South": ["Prints"],
            "Prints": [],
            "Bronze": [],
        }
        self.screens = {
            k: scene(
                self.app,
                k,
                [row(n, 100 + i * 80, "menu_" + n) for i, n in enumerate(ns)]
                + [row(k, 20, "screen_title", clickable=False)],
            )
            for k, ns in self.children.items()
        }
        self.stack = ["Lobby"]
        self.events = []
        self.skip_parent = False

    def observe(self):
        return self.screens[self.stack[-1]]

    def settled(self, timeout=5):
        return self.observe()

    def shell(self, *args):
        return "test-device"

    def restart(self):
        self.events.append("restart")
        self.stack = ["Lobby"]

    def perform_on(self, s, a):
        if a["kind"] == "back":
            self.events.append("Back")
            if self.skip_parent:
                self.stack = ["Lobby"]
            else:
                self.stack.pop()
        else:
            assert s.resolve(a)
            name = a["id"].removeprefix("menu_")
            self.events.append(name)
            self.stack.append(name)


class BranchTests(unittest.TestCase):
    def test_cold_menu_entry_waits_for_recorded_launcher(self):
        phone = Museum()
        navigator = Discovery(phone, ".")
        navigator.entry_labels = ["North"]
        navigator.root()
        start = phone.screens["Lobby"]
        splash = scene(phone.app, "Splash", [row("Loading", 30, "screen_title", clickable=False)])
        first = [splash, start]
        phone.settled = lambda timeout=5: first.pop(0) if first else phone.observe()
        with patch("mobile_scanner.engine.time.sleep"):
            landed = navigator.root()
        self.assertEqual(landed.key, phone.screens["North"].key)
        self.assertEqual(phone.events.count("North"), 2)

    def test_shortens_pending_path_and_merges_same_menu_across_viewports(self):
        phone = Museum()
        d = Discovery(phone, ".")
        root = phone.observe()
        d.root_key = root.key
        north = phone.screens["North"]
        a = next(a for a, _ in root.items.values() if a["id"] == "menu_North")
        start = {"from": root.key, "to": north.key, "action": a}
        d.scheduled = set()
        d.db = {
            "root": root.key,
            "depth": 3,
            "scroll_pages": 2,
            "screens": {},
            "limits_seen": {},
            "catalog": {},
            "routes": {},
            "scheduled": [],
            "pending": [],
        }
        d.enqueue(north, [start] * 3)
        self.assertFalse(d.db["pending"])
        d.enqueue(north, [start, start])
        d.enqueue(north, [start])
        normal = [t for t in d.db["pending"] if t["action"].get("id") == "menu_Cases"]
        self.assertEqual([len(t["path"]) for t in normal], [1])
        for viewport in ("0" * 16, "1" * 16):
            scroll = {
                "from": north.key,
                "to": north.key,
                "action": {"kind": "scroll", "id": "list"},
                "viewport": viewport,
                "scroll_probe": short_id([observe_surface(north)["surface"], []]),
            }
            d.enqueue(north, [start, scroll])
        cases = [t["id"] for t in d.db["pending"] if t["action"].get("id") == "menu_Cases"]
        self.assertEqual(len(set(cases)), 1)

    def test_extend_resume_and_link_shared_room(self):
        phone = Museum()
        install = {"apks": {"base.apk": "a" * 64}, "os_build": "demo"}
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("mobile_scanner.discovery.installation", return_value=install),
            patch.object(Discovery, "version", return_value="demo"),
        ):
            p = Path(temp) / "run"
            Discovery(phone, p).discover(2, 5, 0)
            self.assertEqual(phone.events, ["restart", "North", "Back", "South"])
            phone.events.clear()
            discovery = Discovery(phone, p)
            discovery.discover(None, 5, 0, resume=True)
            self.assertLess(phone.events.index("Cases"), phone.events.index("Bronze"))
            self.assertEqual(phone.events.count("restart"), 1)
            self.assertFalse(discovery.db["pending"])
            self.assertLess(phone.events.index("Prints"), phone.events.index("Bronze"))
            self.assertEqual(discovery.db["movement"]["app_restarts"], 2)
            self.assertEqual(list(discovery.db["feature_names"].values()).count("menu_Prints"), 1)
            self.assertEqual(discovery.db["traversal_status"], "FRONTIER_EXHAUSTED")

    def test_wrong_back_recovers_to_verified_parent(self):
        phone = Museum()
        d = Discovery(phone, ".")
        d.db = {
            "movement": dict.fromkeys(
                (
                    "in_place",
                    "return_attempts",
                    "confirmed_returns",
                    "local_prefix_steps",
                    "root_recoveries",
                    "recovery_prefix_steps",
                ),
                0,
            )
        }
        start = d.root()
        path = []
        current = start
        for name in ("North", "Cases"):
            a = next(a for a, _ in current.items.values() if a["id"] == "menu_" + name)
            dest = d.step(current, a)
            path.append({"from": current.key, "to": dest.key, "action": a})
            current = dest
        phone.skip_parent = True
        landed = d.position(current, path, path[:1])
        self.assertEqual(landed.key, path[0]["to"])
        self.assertEqual(d.db["movement"]["confirmed_returns"], 0)
        self.assertEqual(d.db["movement"]["root_recoveries"], 1)
        self.assertEqual(phone.events[-2:], ["Back", "North"])

    def test_tree_distinguishes_viewports_and_escapes_labels(self):
        def s(name, view=None):
            step = {"from": "start", "action": {"kind": "scroll", "name": name}, "to": "start"}
            if view:
                step["viewport"] = view
            return step

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            render_tree(
                p,
                {
                    "root": "start",
                    "routes": {
                        "one": [s("<unsafe>", "0" * 16)],
                        "two": [s("second", "1" * 16)],
                        "back": [s("back")],
                    },
                },
            )
            html = (p / "route-tree.html").read_text(encoding="utf-8")
            self.assertNotIn("<unsafe>", html)
            self.assertIn("&lt;unsafe&gt;", html)
            self.assertEqual(html.count('href="#root"'), 1)
