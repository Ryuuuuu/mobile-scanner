import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from mobile_scanner.discovery import Discovery
from mobile_scanner.engine import sha
from mobile_scanner.flow_evidence import binding_key
from mobile_scanner.flows import Flow, normal, publish, verify_flow
from test_branches import Museum


class FlowTests(unittest.TestCase):
    def test_legacy_hashes_require_bindings_before_device_actions(self):
        flow = Flow({})
        root = normal("Shelf / Home #0123456789")
        flow.start(root)
        dest = normal("Viewer / 화면 #ff01234567")
        flow.step(
            "open", root, {"kind": "work", "name": "detail", "label_key": "c" * 16, "id": "row"}, dest
        )
        content = flow.encode("org.example.shelf", "route").decode()
        self.assertEqual({v["kind"] for v in flow.required.values()}, {"ITEM", "SCREEN", "TITLE"})
        self.assertLess(content.rindex("- assertTrue"), content.index("- launchApp"))
        self.assertIn("- assertNotVisible", content)
        self.assertNotIn('"id": "row"', content)
        scrolled = {**dest, "mode": "viewport/" + "a" * 16}
        flow.step("scroll", dest, {"kind": "scroll", "name": "Scroll", "id": "list"}, scrolled)
        self.assertTrue(any(v["kind"] == "VIEW" for v in flow.required.values()))

    def test_published_bundle_and_checkpoint_ranges(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch(
                "mobile_scanner.discovery.installation",
                return_value={"apks": {"base.apk": "a" * 64}, "os_build": "demo"},
            ),
            patch.object(Discovery, "version", return_value="mock-maestro"),
        ):
            p = Path(temp) / "run"
            Discovery(Museum(), p).discover(3, 3, 0)
            index = publish(p)
            self.assertEqual(index["discovery_sha256"], sha(p / "discovery.json"))
            with zipfile.ZipFile(p / "maestro-flows.zip") as bundle:
                self.assertEqual(json.loads(bundle.read("index.json")), index)
                self.assertEqual(len([n for n in bundle.namelist() if n.endswith(".yaml")]), 3)
                for r in index["routes"]:
                    data = bundle.read(r["file"])
                    self.assertEqual(hashlib.sha256(data).hexdigest(), r["yaml_sha256"])
                    commands = [line for line in data.decode().splitlines() if line.startswith("- ")]
                    self.assertEqual(r["checkpoints"][-1]["last_command"], len(commands))
                    self.assertEqual(r["maestro_test"], "NOT_RUN")
            row = index["routes"][0]
            with (
                patch("mobile_scanner.flows.checked_driver", return_value="maestro"),
                patch("mobile_scanner.flows.subprocess.run") as invocation,
            ):
                invocation.return_value.returncode = 0
                verify_flow(p, "fixture-phone", [row["route_id"]])
                result = json.loads((p / "maestro-verification.json").read_text())["results"][
                    row["route_id"]
                ]
                self.assertEqual(
                    (result["status"], result["maestro_version"]), ("CLI_PASSED", "mock-maestro")
                )
            (p / "maestro-flows" / row["file"]).write_text("changed", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "FLOW_FILE_CHANGED"):
                publish(p)

    def test_observation_cannot_inject_commands_or_interpolation(self):
        a = {"kind": "menu", "name": "museum", "id": "menu_museum"}
        for cmd in ([{"runScript": "any.js"}], [{"tapOn": {"text": "${untrusted}"}}]):
            f = Flow({"actions": {binding_key("home", a): cmd}})
            with self.assertRaises(ValueError):
                f.operation("home", a)
