import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mobile_scanner.android import app_nodes
from mobile_scanner.discovery import Discovery
from mobile_scanner.engine import Navigator, ReplayError, sha
from mobile_scanner.replay import Replay
from mobile_scanner.ui import Screen


def row(label, y, rid="", x=30, w=420, h=55, **fields):
    return {"rid": rid, "a11y": label, "b": f"[{x},{y}][{x+w},{y+h}]", "clickable": True, **fields}


def scene(package, activity, rows, *, anonymous=False):
    tree = {
        "package": package,
        "rid": "" if anonymous else package + ":id/root",
        "b": "[0,0][500,1000]",
        "c": rows,
    }
    return Screen(activity, app_nodes([tree], package), 500, 1000)


class Phone:
    def __init__(self, initial, destination):
        self.screen = initial
        self.destination = destination
        self.actions = []

    def observe(self):
        return self.screen

    def settled(self, timeout=5):
        return self.screen

    def restart(self):
        pass

    def perform_on(self, screen, action):
        assert screen.resolve(action)
        self.actions.append(action)
        self.screen = self.destination


class GenericNavigationTests(unittest.TestCase):
    def test_disabled_driver_root_can_contain_an_enabled_app_window(self):
        pkg = "org.example.museum"
        tree = {"enabled": False, "c": [{"package": pkg, "c": [row("Help", 90, pkg + ":id/nav_help")]}]}
        nodes = app_nodes([tree], pkg)
        self.assertEqual([n.rid for n in nodes], ["nav_help"])

    def test_headings_and_disclosure_without_product_ids(self):
        pkg = "org.example.city"
        heading = row("Quartiers", 28, clickable=False, heading=True)
        district = row("Vieux-Port", 200)
        district["c"] = [row("", 210, "ic_chevron", x=380, w=22, h=22, clickable=False)]
        start = scene(pkg, "Main", [heading, district], anonymous=True)
        self.assertTrue(start.identifiable)
        a = next(a for a, _ in start.items.values())
        self.assertEqual(a["kind"], "menu")
        self.assertIsNotNone(start.resolve(a))
        destination = scene(pkg, "Main", [dict(heading, a11y="Promenades"), district], anonymous=True)
        self.assertNotEqual(start.key, destination.key)

    def test_sticky_action_bar_has_no_navigation_roles(self):
        controls = [
            row(name, 905, x=x, w=145) for name, x in (("Buy", 5), ("Save", 172), ("Share", 336))
        ]
        s = scene("org.example.store", "Item", controls)
        self.assertFalse(s.items)
        self.assertEqual(s.omitted["계정·거래·외부 동작"], 3)

    def test_producer_and_separate_consumer_without_explorer_state(self):
        class FixturePhone(Phone):
            def __init__(self, package):
                self.app = package
                self.initial = scene(package, "Catalog", [row("Galerie", 150, "navigation_menu")])
                super().__init__(
                    self.initial, scene(package, "Viewer", [row("Retour", 80, "toolbar_back")])
                )

            def restart(self):
                self.screen = self.initial

            def shell(self, *args):
                return "test-device"

            def perform_on(self, screen, action):
                if action["kind"] == "back":
                    self.restart()
                else:
                    super().perform_on(screen, action)

        install = {"apks": {"base.apk": "a" * 64}, "os_build": "test-build"}

        def reset(program, run, attempt, app, fixture, context):
            return {
                "observed_context": context,
                "attempt_id": attempt,
                "app_seed_sha256": context["fixture_sha256"],
                "mock_seed_sha256": context["fixture_sha256"],
            }

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("mobile_scanner.discovery.installation", return_value=install),
            patch("mobile_scanner.replay.installation", return_value=install),
            patch.object(Navigator, "version", return_value="test-driver"),
            patch("mobile_scanner.discovery.reset_with_receipts", side_effect=reset),
            patch("mobile_scanner.replay.reset_with_receipts", side_effect=reset),
        ):
            base = Path(tmp)
            fixture = base / "fixture.json"
            fixture.write_text('{"consent_state":"test-only"}', encoding="utf-8")
            for pkg, controlled in (("org.example.museum", True), ("net.example.gallery", False)):
                phone = FixturePhone(pkg)
                output = base / pkg
                Discovery(phone, output, "mock-provider").discover(
                    1, 2, 1, fixture=fixture if controlled else None
                )
                consumer = base / (pkg + "-consumer")
                consumer.mkdir()
                for name in ("actions.json", "scope.json", "discovery.json", "navigation-fixture.json"):
                    shutil.copyfile(output / name, consumer / name)
                Replay(phone, consumer, "mock-provider").replay()
                manifest = json.loads((consumer / "replay.json").read_bytes())
                self.assertEqual(
                    [r["status"] for r in manifest["results"]],
                    ["VERIFIED" if controlled else "INVALID_PRECONDITION"],
                )
                live = json.loads((consumer / "navigation-replay.json").read_bytes())["results"]
                self.assertEqual([r["outcome"] for r in live.values()], ["MATCHED"])
                if controlled:
                    (consumer / "navigation-replay.json").unlink()
                    with patch.object(
                        Navigator,
                        "follow",
                        side_effect=ReplayError("STALE_OR_AMBIGUOUS_SELECTOR", 1, []),
                    ):
                        Replay(phone, consumer, "mock-provider").replay()
                    result = json.loads((consumer / "replay.json").read_bytes())["results"][0]
                    self.assertEqual(result["status"], "UNVERIFIED")
                packet = json.loads((consumer / "discovery.json").read_bytes())
                if not controlled:
                    fixture_file = consumer / "navigation-fixture.json"
                    legacy = json.loads(fixture_file.read_bytes())
                    legacy["consent"] = legacy.pop("consent_state")
                    fixture_file.write_text(json.dumps(legacy), encoding="utf-8")
                    packet["context"]["fixture_sha256"] = sha(fixture_file)
                    (consumer / "discovery.json").write_text(json.dumps(packet), encoding="utf-8")
                    Replay(phone, consumer).replay_inputs()
                packet["routes"][0]["steps"][0]["to"]["flags"] = {"unobserved": True}
                (consumer / "discovery.json").write_text(json.dumps(packet), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "UNSUPPORTED_STATE"):
                    Replay(phone, consumer).replay_inputs()
                (output / "scope.json").write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "DISCOVERY_CONTEXT_CHANGED"):
                    Discovery(phone, output).discover(1, 2, 1, resume=True)

    def test_two_unrelated_packages_and_unseen_labels(self):
        for pkg, activity, menu in (
            ("org.example.library", "Shelf", "Archive"),
            ("net.example.transit", "Tickets", "Abfahrten"),
        ):
            with self.subTest(pkg=pkg):
                s = scene(pkg, activity, [row(menu, 120, "navigation_menu")])
                a = next(a for a, _ in s.items.values())
                self.assertIsNotNone(s.resolve(a))
                other = scene(pkg, "Detail", [row("Settings", 100, "toolbar_settings")])
                phone = Phone(s, other)
                runner = Navigator(phone, ".")
                runner.root = lambda cold=True: s
                end, seen = runner.follow([{"from": s.key, "action": a, "to": other.key}])
                self.assertEqual(end.key, seen[0]["to"])
                self.assertEqual(phone.actions, [a])

    def test_rtl_idless_bar_selected_child(self):
        rows = [
            row("الرئيسية", 900, x=320, w=150),
            row("البحث", 900, x=165, w=150),
            row("تذاكر", 900, x=10, w=150),
        ]
        rows[0]["c"] = [row("الرئيسية", 908, x=335, w=100, h=30, selected=True, clickable=False)]
        s = scene("net.example.arabic", "TicketScreen", rows, anonymous=True)
        tabs = [a for a, _ in s.items.values() if a["group"] == "bottom"]
        self.assertEqual({a["name"] for a in tabs}, {"البحث", "تذاكر"})

    def test_menu_entry_can_be_replayed_with_sibling_tabs_outside_scope(self):
        pkg = "org.example.museum"

        def tabs(active):
            return [
                row(name, 900, "nav_" + name.lower(), x=pos, w=145, selected=name == active)
                for pos, name in ((4, "Lobby"), (168, "Gallery"), (334, "Map"))
            ]

        lobby = scene(pkg, "Museum", tabs("Lobby"))
        gallery = scene(pkg, "Museum", tabs("Gallery") + [row("History", 180, "navigation_history")])
        detail = scene(pkg, "History", [row("About", 90, "toolbar_about")])

        class MuseumPhone(Phone):
            def restart(self):
                self.screen = lobby

            def perform_on(self, screen, action):
                assert screen.resolve(action)
                self.actions.append(action["name"])
                self.screen = gallery if screen == lobby else detail

        phone = MuseumPhone(lobby, gallery)
        runner = Navigator(phone, ".")
        runner.entry_labels = ("Lobby", "Gallery", "History")
        self.assertEqual(runner.root().key, detail.key)
        self.assertEqual(len(runner.entry_steps), 3)
        self.assertIsNone(runner.entry_steps[0]["action"])
        self.assertIn(("bottom", "Map"), runner.entry_boundaries)
        consumer = Navigator(phone, ".")
        consumer.root_key = detail.key
        consumer.entry_steps = copy.deepcopy(runner.entry_steps)
        consumer.entry_labels = runner.entry_labels
        self.assertEqual(consumer.root().key, detail.key)
        self.assertEqual(phone.actions, ["Gallery", "navigation_history"] * 2)

    def test_filter_is_local_and_toggle_is_blocked(self):
        s = scene(
            "org.example.mail",
            "Inbox",
            [
                row("All", 130, "x1", x=0, w=100, selected=True),
                row("Unread", 130, "x2", x=155, w=110),
                row("Follow", 400, "x3", cls="android.widget.Switch"),
            ],
        )
        self.assertEqual([a["kind"] for a, _ in s.items.values()], ["filter"])
        self.assertIn("설정 변경", s.omitted)

    def test_card_grid_near_bottom_is_not_navigation(self):
        cards = [
            row(label, 905, "listing_card", x=x, w=145)
            for label, x in (("Maple", 8), ("Aspen", 170), ("Willow", 337))
        ]
        scroll = {"rid": "results_grid", "scroll": True, "b": "[0,95][500,995]", "c": cards}
        s = scene("org.example.trees", "Browse", [scroll])
        self.assertEqual([a["kind"] for a, _ in s.items.values()].count("work"), 3)
        self.assertFalse(any(a.get("group") == "bottom" for a, _ in s.items.values()))

    def test_duplicate_label_and_foreign_window(self):
        pkg = "org.example.mail"
        s = scene(
            pkg,
            "Inbox",
            [row("Settings", 100), row("Settings", 220), row("Search", 400, "other.app:id/search")],
        )
        self.assertEqual(len(s.items), 1)
        action = next(iter(s.items.values()))[0]
        self.assertIsNone(s.resolve(action))

    def test_scroll_reveals_previously_unseen_action(self):
        pkg = "org.example.library"
        grid = {"rid": "main_grid", "scroll": True, "b": "[0,100][500,860]"}
        before = scene(pkg, "Shelf", [row("Settings", 85, "toolbar_settings"), grid])
        after = scene(
            pkg,
            "Shelf",
            [row("Settings", 85, "toolbar_settings"), grid, row("Basement", 580, "menu_branch")],
        )
        phone = Phone(before, after)
        r = Navigator(phone, ".")
        sc = next(a for a, _ in before.items.values() if a["kind"] == "scroll")
        landing = r.step(before, sc)
        self.assertNotEqual(before.viewport, landing.viewport)
        with self.assertRaisesRegex(ValueError, "SOURCE_VIEWPORT_MISMATCH"):
            r.step(landing, sc, before.viewport)
        self.assertTrue(any(a.get("id") == "menu_branch" for a, _ in landing.items.values()))

    def test_moving_row_is_not_replayed_by_position(self):
        target = row("Mountain Hamlet", 220, "listing_card")
        s = scene("org.example.books", "Stories", [target])
        action = next(a for a, _ in s.items.values() if a["kind"] == "work")
        replacement = copy.deepcopy(target)
        replacement["a11y"] = "Summer Ferry"
        changed = scene("org.example.books", "Stories", [replacement])
        self.assertIsNone(changed.resolve(action))
        wrapped = scene(
            "org.example.books",
            "Detail",
            [row("Moun\u200btain Hamlet", 100, "header_title", clickable=False)],
        )
        self.assertTrue(wrapped.confirms_content(action["target_tokens"]))
        other = scene(
            "org.example.books",
            "Detail",
            [row("Different Hamlet", 100, "header_title", clickable=False)],
        )
        self.assertFalse(other.confirms_content(action["target_tokens"]))

    def test_toast_does_not_prove_destination(self):
        s = scene("net.example.transit", "Tickets", [row("Settings", 80, "toolbar_settings")])
        a = next(a for a, _ in s.items.values())
        phone = Phone(s, s)
        r = Navigator(phone, ".")
        r.root = lambda cold=True: s
        with self.assertRaisesRegex(ReplayError, "DESTINATION_MISMATCH"):
            r.follow([{"from": s.key, "action": a, "to": "unreached"}])


if __name__ == "__main__":
    unittest.main()
