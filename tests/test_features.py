import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from mobile_scanner.android import short_id
from mobile_scanner.discovery import Discovery
from mobile_scanner.engine import sha, write
from mobile_scanner.feature_pack import package
from mobile_scanner.features import feature, observe_surface, observed_feature, operation
from test_branches import Museum
from test_navigation import row, scene


class FeatureTests(unittest.TestCase):
    def test_historical_tabs_with_two_selectors_publish_one_attested_flow_per_landing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            files = folder / "maestro-flows" / "files"
            files.mkdir(parents=True)
            routes, sealed, rows = {}, [], []
            for rid, selector, anchor, tested in (
                ("old", "profile", "Library / Profile · Books #a", False),
                ("verified", "", "Library / Profile · Books #a", True),
                ("saved", "", "Library / Profile · Saved #b", False),
            ):
                action = {"kind": "tab", "group": "bottom", "name": "Profile", "id": selector}
                routes[rid] = [{"action": action, "from": "Home", "to": anchor}]
                sealed.append(
                    {
                        "route_id": rid,
                        "steps": [
                            {
                                "from": {"anchor": "Home"},
                                "to": {"anchor": anchor},
                                "action": {"selector_id": short_id(action)},
                            }
                        ],
                    }
                )
                file = files / (rid + ".yaml")
                file.write_text("appId: org.example\n---\n- launchApp\n", encoding="utf-8")
                rows.append(
                    {
                        "route_id": rid,
                        "file": "files/" + file.name,
                        "yaml_sha256": sha(file),
                        "export": "READY",
                        "ready_for_controlled_replay": tested,
                        "maestro_test": "CLI_PASSED" if tested else "NOT_RUN",
                        "python_replay": "MATCHED" if tested else "NOT_RUN",
                    }
                )
            write(
                folder / "exploration.json",
                {"run_id": "test", "planner": "feature-bfs-v1", "routes": routes},
            )
            write(folder / "discovery.json", {"run_id": "test", "routes": sealed})
            write(
                files.parent / "index.json",
                {
                    "run_id": "test",
                    "routes": rows,
                    "discovery_sha256": sha(folder / "discovery.json"),
                    "app_id": "org.example",
                    "scope_sha256": "a" * 64,
                    "context": {},
                    "profile": "public-ui",
                    "menu_entry": [],
                },
            )
            exported = package(folder)["features"]
            self.assertEqual({r["route_id"] for r in exported}, {"verified", "saved"})
            with zipfile.ZipFile(folder / "features.zip") as z:
                self.assertEqual(sum(f.endswith(".yaml") for f in z.namelist()), 2)

    def test_legacy_up_icon_is_movement(self):
        action = {"kind": "menu", "name": "메뉴-b1a94965", "label_key": short_id("뒤로가기")}
        self.assertIsNone(feature(action, "known destination"))

    def test_unbounded_cycle_and_two_entries_to_same_function(self):
        phone = Museum()
        graph = {"Lobby": ["East", "West"], "East": ["Gallery"], "West": ["Gallery"]}
        names = ["Gallery"] + ["Hall" + str(n) for n in range(8)]
        graph.update({left: [right] for left, right in zip(names, names[1:])})
        graph[names[-1]] = ["Lobby"]
        phone.screens = {
            k: scene(phone.app, k, [row(n, 130 + 70 * i, "menu_" + n) for i, n in enumerate(children)])
            for k, children in graph.items()
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "mobile_scanner.discovery.installation",
                return_value={"apks": {"base.apk": "a" * 64}, "os_build": "test"},
            ),
            patch.object(Discovery, "version", return_value="test"),
        ):
            runner = Discovery(phone, Path(tmp) / "test")
            runner.discover()
            db = runner.db
            self.assertEqual(db["traversal_status"], "FRONTIER_EXHAUSTED")
            self.assertFalse(db["pending"])
            self.assertGreater(max(map(len, db["routes"].values())), 8)
            self.assertEqual(list(db["feature_names"].values()).count("menu_Gallery"), 1)
            depths = [len(p) for p in db["routes"].values()]
            self.assertEqual(depths, sorted(depths))
            manifest = package(runner.dir)
            with zipfile.ZipFile(runner.dir / "features.zip") as z:
                files = [n for n in z.namelist() if n.endswith(".yaml")]
                self.assertEqual(len(files), len(set(db["routes"])))
                self.assertEqual(set(files), {r["file"] for r in manifest["features"]})

    def test_weekday_values_collapse_but_new_controls_and_modes_survive(self):
        pkg = "org.example.events"

        def day(name, controls=()):
            return scene(pkg, "Calendar", [row(name, 50, "tab_day", selected=True), *controls])

        mon = day("Monday")
        tue = day("Tuesday", [row("Workshop", 190, "menu_workshop")])
        action = {"kind": "tab", "name": "Monday", "group": "tabs:day", "id": "tab_mon"}
        monday = feature(action, observe_surface(mon)["surface"])
        self.assertEqual(
            monday, feature(dict(action, name="Tuesday", id="tab_tue"), observe_surface(tue)["surface"])
        )
        runner = Discovery(None, ".")
        runner.db = {
            "screens": {},
            "pending": [],
            "scheduled": [],
            "limits_seen": {},
            "depth": None,
            "scroll_pages": None,
        }
        runner.scheduled = set()
        runner.enqueue(mon, [])
        runner.enqueue(tue, [])
        self.assertIn("menu_workshop", [t["action"]["id"] for t in runner.db["pending"]])
        locked = day("Tuesday", [row("", 180, "locked_panel", clickable=False)])
        self.assertNotEqual(monday, feature(action, observe_surface(locked)["surface"]))

    def test_modal_is_scoped_to_host(self):
        pkg = "org.example.events"
        modal = scene(pkg, "Main", [row("Filter", 80, "filter_sheet")])
        a = {"kind": "menu", "name": "Filter", "id": "toolbar_filter"}

        def open_from(name):
            host = scene(pkg, "Main", [row(name, 180, "screen_title", clickable=False)])
            return observe_surface(modal, a, host, observe_surface(host))

        left, right = open_from("Tickets"), open_from("Venues")
        self.assertNotEqual(left["overlay_host"], right["overlay_host"])
        self.assertEqual(feature(a, left["surface"]), feature(a, right["surface"]))

    def test_filter_choices_use_observed_role_without_a_value_dictionary(self):
        def view(active, extra=False):
            ns = [
                row(label, 80, "tab_option", x=i * 150, w=130, selected=label == active)
                for i, label in enumerate(["Alpes", "Jura", "Vosges"])
            ]
            if extra:
                ns.append(row("Archive", 180, "menu_archives"))
            return scene(
                "org.example.trails",
                "Trails",
                [{"rid": "category_filter", "b": "[0,40][500,600]", "c": ns}],
            )

        initial = view("Alpes")

        def pick(label, extra=False):
            a = next(a for a, _ in initial.items.values() if a["name"] == label)
            dest = view(label, extra)
            return observed_feature(initial, a, dest, observe_surface(dest))[0]

        self.assertEqual(pick("Jura"), pick("Vosges"))
        self.assertNotEqual(pick("Jura"), pick("Vosges", True))

    def test_late_control_after_repeated_pages_and_scroll_cycle(self):
        pkg = "org.example.catalog"

        def page(n, extra=False):
            children = [row("Book " + str(n), 200, "item_title")]
            if extra:
                children.append(row("Archive", 360, "menu_archive"))
            return scene(
                pkg,
                "Books",
                [{"rid": "catalog_list", "scroll": True, "b": "[0,60][500,900]", "c": children}],
            )

        runner = Discovery(None, ".")
        runner.db = {
            "scroll_history": {"p": {"seen": [], "positions": [], "flat": 0}},
            "limits_seen": {},
        }
        task = {"scroll_probe": "p"}
        for n in range(5):
            self.assertIsNone(runner.scroll_landing(task, page(n), page(n + 1, n == 4)))
        self.assertEqual(runner.scroll_landing(task, page(5, True), page(0)), "SCROLL_CYCLE")
        runner.db["scroll_history"]["p"] = {"seen": [], "positions": [], "flat": 0}
        self.assertEqual(runner.scroll_landing(task, page(4), page(4)), "SCROLL_END")
        self.assertEqual(operation({"kind": "scroll", "name": "Scroll"})[0], "movement")
