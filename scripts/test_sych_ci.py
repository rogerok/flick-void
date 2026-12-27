"""Offline boundary tests for the Q7 Flick report experiment."""

import json
import unittest
from dataclasses import replace

import sych_ci as ci
from sych_eval import digest


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.expected = ci.Selection(head="a" * 40, run=101)
        self.rows = [{"name": name, "status": "passed"} for name in ci.ROSTER]
        self.report = {
            "seed": 211,
            "passed": 7,
            "failed": 0,
            "tests": self.rows,
        }

    def select(self, raw=None, **changes):
        if raw is None:
            raw = json.dumps(self.report).encode()
        receipt = ci.Receipt(self.expected, self.expected.head, 100, digest(raw), 0)
        return ci.select(self.expected, replace(receipt, **changes), raw, now=110)

    def assert_gap(self, result, reason):
        self.assertIn(reason, result.summary)
        self.assertIn("UNKNOWN", result.summary)
        self.assertIsNone(result.facts)
        self.assertIsNone(result.manifest)

    def test_exact_head_keeps_claim_and_provenance(self):
        result = self.select()
        self.assertIsNotNone(result.manifest)
        self.assertEqual(result.manifest["tested_oid"], self.expected.head)
        for field in ("AUTHOR_CLAIM", "passed=7", "101/1", self.expected.head, "vm/engine"):
            self.assertIn(field, result.summary)

    def test_failure_is_not_missing_or_a_channel_for_test_output(self):
        self.report.update(passed=5, skipped=1, failed=1)
        self.rows[0].update(
            status="failed", place="Void.PolicyTest:80", kind="assertion",
            message="@team `untrusted` <tag>",
        )
        self.rows[1]["status"] = "skipped"
        result = self.select(exit_code=1)
        self.assertIn("failed=1 skipped=1", result.summary)
        self.assertIsNotNone(result.facts)
        self.assertEqual([x["status"] for x in result.facts["tests"]][:2], ["FAILED", "SKIPPED"])
        self.assertNotIn("untrusted", str(result))
        self.assert_gap(self.select(), "inconsistent")

    def test_no_wait_or_green_default(self):
        self.assert_gap(ci.select(self.expected, None, None, now=110), "missing")
        for status in ("cancelled", "pending", "skipped", "partial"):
            self.assert_gap(self.select(status=status), status)
        for completed in (111, 110 - ci.MAX_AGE - 1):
            self.assert_gap(self.select(completed=completed), "stale")

    def test_identity_is_not_taken_from_the_payload(self):
        for key, value in {
            "repository": "other/repo", "workflow": "other.yml", "workflow_digest": "0" * 64,
            "event": "push", "job": "acceptance", "run": 100, "attempt": 2,
            "head": "b" * 40, "checkout": "MERGE_RESULT", "target": "js",
            "runtime": "reference", "toolchain": "flick 0.6", "features": (),
            "artifact": "playwright-test-results",
        }.items():
            with self.subTest(key=key):
                actual = replace(self.expected, **{key: value})
                self.assert_gap(self.select(selection=actual), "mismatch")
        self.assert_gap(self.select(tested_oid="b" * 40), "mismatch")
        self.assert_gap(self.select(sha256="0" * 64), "digest")

    def test_unsupported_target_cannot_relabel_the_vm_inventory(self):
        raw = json.dumps(self.report).encode()
        other = replace(self.expected, target="js", runtime="rt")
        receipt = ci.Receipt(other, other.head, 100, digest(raw), 0)
        self.assert_gap(ci.select(other, receipt, raw, now=110), "unsupported")
        vm = replace(receipt, selection=self.expected)
        self.assert_gap(ci.select(self.expected, vm, None, now=110), "missing artifact")

    def test_head_changed_after_collection(self):
        raw = json.dumps(self.report).encode()
        before = ci.Receipt(self.expected, self.expected.head, 100, digest(raw), 0)
        current = replace(self.expected, head="c" * 40)
        self.assert_gap(ci.select(current, before, raw, now=110), "mismatch")

    def test_incomplete_or_duplicate_inventory_even_with_consistent_totals(self):
        self.rows.pop()
        self.report["passed"] = 6
        self.assert_gap(self.select(), "inventory")
        self.rows.append(self.rows[0])
        self.report["passed"] = 7
        self.assert_gap(self.select(), "inventory")

    def test_malformed_and_oversized_data(self):
        self.assert_gap(self.select(b"x" * (ci.MAX_BYTES + 1)), "oversized")
        raw = json.dumps(self.report).encode()
        for bad in (
            b"\xff", b"[]", b"{}", b"[" * 2000, raw[:-1], raw + raw,
            b'{"seed":0,' + raw[1:], raw.replace(b'"failed": 0', b'"failed": false'),
            raw.replace(b'"passed"}', b'"success"}'), raw.replace(b'"status"', b'"origin"'),
            raw.replace(b'"name": "Void.PolicyTest', b'"name": "@attacker'),
        ):
            with self.subTest(prefix=bad[:40]):
                result = self.select(bad)
                self.assert_gap(result, "malformed report or incomplete inventory")
                self.assertNotIn("@attacker", result.summary)


if __name__ == "__main__":
    unittest.main()
