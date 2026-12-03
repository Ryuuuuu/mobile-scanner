"""Executable examples of the v1 handoffs. No device or database is required."""

import hashlib
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError


HERE = Path(__file__).resolve().parent
EXAMPLES = HERE / "examples"
SCHEMA = Draft202012Validator(json.loads((HERE / "handoff.schema.json").read_bytes()))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load_packet(data, expected_kind, expected_hash=None):
    if expected_hash is not None and digest(data) != expected_hash:
        raise ValueError("HASH_MISMATCH")
    packet = json.loads(data.decode("utf-8"))
    SCHEMA.validate(packet)
    if packet["kind"] != expected_kind:
        raise ValueError("WRONG_KIND")
    return packet


def unique_index(items, key):
    result = {item[key]: item for item in items}
    if len(result) != len(items):
        raise ValueError("DUPLICATE_ID")
    return result


def check_routes(scope, discovery, manifest):
    if discovery["run_id"] != manifest["run_id"]:
        raise ValueError("WRONG_RUN")
    if (discovery["frontier"] == "CLOSED") != (not discovery["gaps"]):
        raise ValueError("COVERAGE_MISMATCH")
    unique_index(discovery["gaps"], "gap_id")
    routes = unique_index(discovery["routes"], "route_id")
    results = unique_index(manifest["results"], "route_id")
    if routes.keys() != results.keys():
        raise ValueError("ROUTE_SET_MISMATCH")
    attempts = set()
    for route_id, route in routes.items():
        steps = route["steps"]
        checkpoints = unique_index(steps, "checkpoint")
        if steps[0]["from"]["anchor"] != scope["menu"]["root_anchor_id"]:
            raise ValueError("ROOT_MISMATCH")
        if any(a["to"] != b["from"] for a, b in zip(steps, steps[1:])):
            raise ValueError("DISCONNECTED_ROUTE")
        for step in steps:
            action = step["action"]
            selector = action.get("selector_id")
            if selector in scope["menu"]["boundary_control_ids"] or any(
                b["state"] == step["from"] and b["selector_id"] == selector for b in discovery["boundaries"]
            ):
                raise ValueError("OUT_OF_SCOPE_ACTION")
            if action["op"] == "set_toggle" and selector not in scope["menu"]["reversible_control_ids"]:
                raise ValueError("OUT_OF_SCOPE_ACTION")
        result = results[route_id]
        if "attempt_id" in result:
            if result["attempt_id"] in attempts:
                raise ValueError("REUSED_ATTEMPT")
            attempts.add(result["attempt_id"])
        if result["status"] == "DIVERGED" and result["checkpoint"] not in checkpoints:
            raise ValueError("UNKNOWN_CHECKPOINT")
        if result["status"] != "VERIFIED":
            continue
        ctx = discovery["context"]
        expected_reset = {
            "attempt_id": result["attempt_id"], "observed_context": ctx,
            "app_seed_sha256": ctx["fixture_sha256"], "mock_seed_sha256": ctx["fixture_sha256"],
        }
        if result["reset"] != expected_reset:
            raise ValueError("INVALID_PRECONDITION")
        expected_seen = [{key: s[key] for key in ("checkpoint", "from", "to")} for s in steps]
        if result["seen"] != expected_seen:
            raise ValueError("REPLAY_MISMATCH")
    return results


def inspect_sample(rule, sample):
    if sample["channel"] != rule["evidence"] or not sample["input_accepted"]:
        return "INCONCLUSIVE", "input_or_channel_unconfirmed"
    if sample["channel"] == "rendered_field":
        if sample["field_id"] != rule["field_id"] or sample["comparison"] == "UNREADABLE":
            return "INCONCLUSIVE", "field_unconfirmed"
        if sample["comparison"] == "EXPECTED_MASK":
            return "PASS", "expected_mask"
        return "FAIL", "visible_value_mismatch"
    controls = sample["controls"]
    if controls and controls[0] == "route_start" and sample["marker_count"] > 0:
        return "FAIL", "marker_found"
    if (controls != rule["require_window_controls"] or not sample["stream_intact"]
            or not sample["positive_control_ok"]):
        return "INCONCLUSIVE", "incomplete_log_window"
    return "PASS", "marker_absent"


def evaluate(run_id, result, step, rule, assets):
    """A golden-fixture oracle for the two example rules."""
    key = {"route_id": result["route_id"], "checkpoint": step["checkpoint"],
           "rule_id": rule["id"], "attempt_id": result.get("attempt_id")}
    evidence = []
    target = step["to"]
    applies = {"screen_anchor_id": target["anchor"], "mode": target["mode"]}
    if rule["applies_to"] != applies:
        verdict, reason = "N/A", "not_applicable"
    elif result["status"] != "VERIFIED":
        verdict, reason = "NOT_RUN", "unverified_route"
    else:
        candidates = []
        for ref in result["evidence"]:
            if ref not in assets:
                raise ValueError("ASSET_UNAVAILABLE")
            packet = load_packet(assets[ref], "RuleEvidence", ref)
            b = packet["binding"]
            if (b["checkpoint"], b["rule_id"]) == (key["checkpoint"], key["rule_id"]):
                candidates.append(packet)
                evidence.append(ref)
        if len(candidates) != 1:
            verdict, reason = "INCONCLUSIVE", "ambiguous_or_missing_evidence"
        elif candidates[0]["run_id"] != run_id or candidates[0]["binding"] != {
            **key, "input_ref": rule["input_ref"]
        }:
            verdict, reason = "INCONCLUSIVE", "evidence_binding_mismatch"
        else:
            verdict, reason = inspect_sample(rule, candidates[0]["sample"])
    return {**key, "verdict": verdict, "reason": reason, "evidence": evidence}


def check_report(actual_rows, expected_rows):
    def index(rows):
        result = {(row["route_id"], row["checkpoint"], row["rule_id"]): row for row in rows}
        if len(result) != len(rows):
            raise ValueError("DUPLICATE_AUDIT_ROW")
        return result

    if index(actual_rows) != index(expected_rows):
        raise ValueError("AUDIT_ROW_MISMATCH")


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.report = load_packet((EXAMPLES / "audit.json").read_bytes(), "AuditReport")
        self.manifest = load_packet((EXAMPLES / "replay.json").read_bytes(), "ReplayManifest",
                                    self.report["manifest_sha256"])
        self.discovery = load_packet((EXAMPLES / "discovery.json").read_bytes(), "DiscoverySnapshot",
                                     self.manifest["discovery_sha256"])
        scope_bytes = (HERE.parents[1] / "settings.scope.example.json").read_bytes()
        self.assertEqual(digest(scope_bytes), self.discovery["scope_sha256"])
        self.scope = json.loads(scope_bytes)
        raw = [(EXAMPLES / name).read_bytes() for name in ("frame.json", "log.json")]
        self.assets = {digest(data): data for data in raw}

    def rows(self):
        results = check_routes(self.scope, self.discovery, self.manifest)
        return [evaluate(self.manifest["run_id"], results[r["route_id"]], s, rule, self.assets)
                for r in self.discovery["routes"] for s in r["steps"] for rule in self.scope["checks"]]

    def change_log(self, edit):
        refs = self.manifest["results"][0]["evidence"]
        packet = json.loads(self.assets[refs[1]])
        edit(packet)
        data = json.dumps(packet).encode()
        refs[1] = digest(data)
        self.assets[refs[1]] = data

    def test_golden_chain(self):
        Draft202012Validator.check_schema(SCHEMA.schema)
        self.assertEqual(self.report["run_id"], self.manifest["run_id"])
        check_report(self.report["rows"], self.rows())

    def test_report_order_is_irrelevant(self):
        check_report(self.report["rows"][::-1], self.rows())

    def test_report_omits_not_run(self):
        with self.assertRaisesRegex(ValueError, "AUDIT_ROW_MISMATCH"):
            check_report(self.report["rows"][:-1], self.rows())

    def test_report_duplicates_a_row(self):
        self.report["rows"].append(self.report["rows"][0])
        with self.assertRaisesRegex(ValueError, "DUPLICATE_AUDIT_ROW"):
            check_report(self.report["rows"], self.rows())

    def test_report_claims_pass_for_incomplete_window(self):
        self.report["rows"][1]["verdict"] = "PASS"
        with self.assertRaisesRegex(ValueError, "AUDIT_ROW_MISMATCH"):
            check_report(self.report["rows"], self.rows())

    def test_unknown_version(self):
        self.discovery["schema_version"] = "2.0"
        with self.assertRaises(ValidationError):
            SCHEMA.validate(self.discovery)

    def test_bytes_changed(self):
        ref = next(iter(self.assets))
        self.assets[ref] += b" "
        with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
            self.rows()

    def test_missing_asset(self):
        self.assets.clear()
        with self.assertRaisesRegex(ValueError, "ASSET_UNAVAILABLE"):
            self.rows()

    def test_missing_replay_result(self):
        self.manifest["results"].pop()
        with self.assertRaisesRegex(ValueError, "ROUTE_SET_MISMATCH"):
            self.rows()

    def test_duplicate_result(self):
        self.manifest["results"].append(self.manifest["results"][0])
        with self.assertRaisesRegex(ValueError, "DUPLICATE_ID"):
            self.rows()

    def test_cold_reset_mismatch(self):
        self.manifest["results"][0]["reset"]["mock_seed_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "INVALID_PRECONDITION"):
            self.rows()

    def test_divergence_disguised_as_verified(self):
        self.manifest["results"][0]["seen"][0]["to"]["anchor"] = "tooltip"
        with self.assertRaisesRegex(ValueError, "REPLAY_MISMATCH"):
            self.rows()

    def test_old_attempt_log_only_invalidates_log_rule(self):
        self.change_log(lambda p: p["binding"].update(attempt_id="old-attempt"))
        frame, log, *_ = self.rows()
        self.assertEqual((frame["verdict"], log["reason"]), ("PASS", "evidence_binding_mismatch"))

    def test_delayed_marker(self):
        self.change_log(lambda p: p["sample"].update(marker_count=1))
        self.assertEqual(self.rows()[1]["verdict"], "FAIL")

    def test_complete_negative_window(self):
        controls = self.scope["checks"][1]["require_window_controls"]
        self.change_log(lambda p: p["sample"].update(controls=controls))
        self.assertEqual(self.rows()[1]["verdict"], "PASS")

    def test_no_log_packet(self):
        self.manifest["results"][0]["evidence"].pop()
        self.assertEqual(self.rows()[1]["verdict"], "INCONCLUSIVE")

    def test_false_closure(self):
        self.discovery["frontier"] = "CLOSED"
        with self.assertRaisesRegex(ValueError, "COVERAGE_MISMATCH"):
            self.rows()

    def test_excluded_button_cannot_enter_replay(self):
        self.discovery["routes"][0]["steps"][0]["action"]["selector_id"] = "support_external"
        with self.assertRaisesRegex(ValueError, "OUT_OF_SCOPE_ACTION"):
            self.rows()

    def test_honest_divergence_is_not_a_security_failure(self):
        self.manifest["results"][0] = {
            "route_id": "profile", "status": "DIVERGED", "checkpoint": "detail",
            "attempt_id": "replay-002", "reason": "tooltip_visible",
        }
        SCHEMA.validate(self.manifest)
        self.assertEqual([row["verdict"] for row in self.rows()], ["NOT_RUN"] * 4)


if __name__ == "__main__":
    unittest.main()
