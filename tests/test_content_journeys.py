import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mobile_scanner.android import app_nodes
from mobile_scanner.discovery import Discovery
from mobile_scanner.engine import Navigator, read
from mobile_scanner.sections import text_key
from mobile_scanner.comments import affordances
from mobile_scanner.action_policy import excluded, forbidden_control
from mobile_scanner.comment_case import commands
from mobile_scanner.ui import Screen, item_binding
from test_branches import Museum
from test_navigation import row


def screen(activity, children):
    pkg = "org.example.books"
    root = {"package": pkg, "rid": pkg + ":id/root", "b": "[0,0][500,1000]", "c": children}
    return Screen(activity, app_nodes([root], pkg), 500, 1000, functional=True)


class ContentJourneyTests(unittest.TestCase):
    def test_korean_chapter_selector_tracks_changing_metadata(self):
        title = "2부 23화"
        meta = "회차명 2부 23화 읽음 마지막 읽음 별점 9.9"
        listing = screen(
            "Library",
            [
                {
                    "rid": "list",
                    "scroll": True,
                    "b": "[0,90][500,950]",
                    "c": [row(meta, 120, cls="Button", c=[row(title, 125, "title", clickable=False)])],
                }
            ],
        )
        action, node = next((a, ns[0]) for a, ns in listing.items.values() if a.get("role") == "section")
        pattern = item_binding(node, action)[1]
        for label in (meta, "회차명 2부 23화 별점 9.8", "회차명 2부 23화"):
            self.assertIsNotNone(re.fullmatch(pattern, label, re.ASCII))
        self.assertIsNone(re.fullmatch(pattern, "회차명 2부 23화 외전 별점 9.8", re.ASCII))

    def test_exclusions_on_labels_identifiers_wrappers_and_confirmation(self):
        for ident in (
            "clearHistory",
            "remove_account",
            "btnLogOut",
            "deleteAll",
            "wipe-data",
            "계정 탈퇴",
            "최근 검색 기록 지우기",
            "목록 비우기",
            "close account",
            "clear",
        ):
            self.assertTrue(excluded(ident), ident)
        for name in ("Edit comment", "Save changes", "New account", "Help"):
            self.assertFalse(excluded(name), name)
        dialog = screen(
            "Confirmation",
            [
                row("기록 삭제", 100, "dialog_title", clickable=False),
                row("확인", 200, "positive_button", cls="Button"),
            ],
        )
        self.assertTrue(forbidden_control(dialog, dialog.clicks[0]))
        self.assertFalse(any(a.get("id") == "positive_button" for a, _ in dialog.items.values()))
        s = screen(
            "Settings", [row("", 100, "menu_entry", c=[row("", 110, "trashIcon", clickable=False)])]
        )
        self.assertTrue(forbidden_control(s, s.clicks[0]))

    def test_write_case_binds_only_its_row_persists_and_rejects_exclusions(self):
        spec = read(Path(__file__).parent / "fixtures/comment-controls.json")
        steps = commands(spec, "QA token")
        edit = next(v["tapOn"] for v in steps if isinstance(v, dict) and "childOf" in v.get("tapOn", {}))
        row_selector = edit["childOf"]["containsDescendants"][0]
        self.assertIn("comment_body", row_selector["id"])
        self.assertIn("token", row_selector["text"])
        self.assertEqual(steps.count({"runFlow": "open-comments.yaml"}), 3)
        for field, value in (
            ("post", "deleteButton"),
            ("edit_label", "Log out"),
            ("editor", "comment_body"),
        ):
            with self.assertRaises(ValueError):
                commands({**spec, field: value}, "QA token")

    def test_sections_require_semantic_evidence_and_inspect_disabled_badge(self):
        def listing(badge=None):
            children = [row("Chapter 12", 140, "title", clickable=False)]
            if badge:
                children.append(row("", 149, badge, clickable=False, enabled=False))
            button = row("Chapter title Chapter 12, read", 133, c=children, cls="Button")
            return screen(
                "Catalog", [{"rid": "list", "scroll": True, "b": "[0,90][500,950]", "c": [button]}]
            )

        s = listing()
        actions = [a for a, _ in s.items.values() if a.get("role") == "section"]
        self.assertEqual([a["label_key"] for a in actions], [text_key("Chapter 12")])
        self.assertFalse(
            any(a.get("role") == "section" for a, _ in listing("locked_badge").items.values())
        )
        shelf = screen(
            "Library",
            [
                {
                    "rid": "list",
                    "scroll": True,
                    "b": "[0,90][500,950]",
                    "c": [
                        row(
                            "Book title Mountain Hamlet",
                            100,
                            "item_card",
                            c=[row("Chapter 12", 110, "continue_reading", cls="Button")],
                        )
                    ],
                }
            ],
        )
        self.assertFalse(
            any(a.get("role") == "section" and a["id"] == "item_card" for a, _ in shelf.items.values())
        )

    def test_active_heading_and_visible_canvas_required(self):
        def reader(title="", banner=""):
            nodes = [row("Document page", 0, "reader_canvas", x=0, w=500, h=1000, cls="FrameLayout")]
            if title:
                nodes.append(row(title, 16, "toolbar_title", clickable=False))
            if banner:
                nodes.append(row(banner, 200, "paywall", clickable=False))
            return screen("ReaderActivity", nodes)

        class Reader:
            count = 0

            def reveal_reader(self, selector):
                self.count += 1

            def settled(self):
                return reader("Chapter 12")

        device = Reader()
        nav = Navigator(device, ".")
        action = {"label_key": text_key("Chapter 12")}
        _, proof = nav.confirm_section(reader(), action)
        self.assertEqual(device.count, 1)
        self.assertTrue(proof["revealed"])
        for other in (
            reader("Chapter 13"),
            reader("Chapter 12", "Preview"),
            screen("ReaderActivity", []),
        ):
            with self.assertRaises(ValueError):
                nav.confirm_section(other, action)
        self.assertEqual(device.count, 1)

    def test_comment_create_edit_delete_are_inspected_without_execution(self):
        phone = Museum()
        phone.screens["Lobby"] = screen(
            "CommentsActivity",
            [
                row("Write a comment", 100, "comment_editor", cls="EditText"),
                row("Edit comment", 200, "comment_edit_action", cls="Button"),
                row("Delete comment", 300, "comment_delete_action", cls="Button"),
            ],
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "mobile_scanner.discovery.installation",
                return_value={"apks": {"base.apk": "a" * 64}, "os_build": "fixture"},
            ),
            patch.object(Discovery, "version", return_value="test"),
        ):
            p = Path(tmp) / "run"
            Discovery(phone, p).discover()
            index = read(p / "maestro-flows" / "observations" / "index.json")["observations"]
            self.assertEqual(
                {i["capability"] for i in index}, {"comment.create", "comment.edit", "comment.delete"}
            )
            self.assertEqual(
                next(i["stage"] for i in index if i["capability"] == "comment.create"), "EDITOR_VISIBLE"
            )
            for obs in index:
                yaml = (p / "maestro-flows" / obs["file"]).read_text(encoding="utf-8")
                self.assertIn("- assertVisible:", yaml)
                self.assertNotIn("tapOn", yaml)
                self.assertNotIn("inputText", yaml)
            self.assertEqual(phone.events, ["restart"])

    def test_item_resolution_ignores_badge_only_for_one_matching_typed_title(self):
        def shelf(labels):
            return screen("Books", [row(t, 120 + 120 * i, "item_card") for i, t in enumerate(labels)])

        original = shelf(["Book title Mountain Hamlet, New"]).items
        a = next(a for a, _ in original.values() if a["kind"] == "work")
        self.assertIsNotNone(shelf(["Book title Mountain Hamlet, Read"]).resolve(a))
        self.assertIsNone(shelf(["Book title Another Hamlet, Read"]).resolve(a))
        self.assertIsNone(
            shelf(["Book title Mountain Hamlet, Read", "Book title Mountain Hamlet, Other"]).resolve(a)
        )

    def test_comment_body_and_third_party_overflow_do_not_prove_ownership(self):
        listing = screen(
            "CommentsActivity",
            [
                row("Delete", 100, "comment_body", cls="TextView"),
                row("More", 200, "row_overflow", cls="Button"),
            ],
        )
        self.assertEqual(list(affordances(listing)), [])
        own = screen("CommentsActivity", [row("Delete", 100, "delete_button", cls="ImageButton")])
        self.assertFalse(list(affordances(own)))
        self.assertEqual([r[0] for r in affordances(own, True)], ["comment.delete"])
