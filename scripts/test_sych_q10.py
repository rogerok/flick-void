#!/usr/bin/env python3
"""Offline unit tests for scripts/sych_q10.py (no live API calls)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sych_eval as ev  # noqa: E402
import sych_q10 as q10  # noqa: E402


def _fake_report(
    *,
    engine: str,
    config_sha: str,
    policy_ref: str,
    base: str,
    head: str,
    target: dict,
    adapter: str = q10.EXPECTED_ADAPTER,
) -> dict:
    return {
        "policy": {
            "id": "sha256:pol",
            "rules_hash": "sha256:rules",
            "source": {"kind": "trusted_ref", "commit": "sha1:" + policy_ref},
        },
        "policy_review": {
            "provenance": [{"layer": "server", "sha256": "sha256:" + config_sha}]
        },
        "diff_manifest": {
            "diff_base": "sha1:" + base,
            "head": "sha1:" + head,
            "omissions": [],
            "files": [
                {
                    "new": {"path": target["path"]},
                    "generated": False,
                    "hunks": [
                        {
                            "new_start": target["start"],
                            "new_lines": max(1, target["end"] - target["start"] + 1),
                        }
                    ],
                }
            ],
        },
        "context_packets": [
            {
                "gaps": [],
                "excluded": [],
                "fragments": [
                    {
                        "code_ref": {
                            "side": "HEAD",
                            "path": target["path"],
                            "start_line": target["start"],
                            "end_line": target["end"],
                        }
                    }
                ],
            }
        ],
        "review_result": {
            "provenance": {"engine_version": engine, "model_adapters": [adapter]},
            "execution_outcome": "PLAN_EXECUTED",
            "recommendation": "ATTENTION_REQUIRED",
            "coverage": "COMPLETE_FOR_SCOPE",
            "obligations": [
                {"rule_id": "VOID-08", "applicability": "APPLIES", "required": True, "status": "VIOLATED"}
            ],
            "findings": [
                {
                    "id": "F1",
                    "lifecycle": "OPEN",
                    "category": "RULE_VIOLATION",
                    "severity": "HIGH",
                    "rule_id": "VOID-08",
                    "title": "Out-of-range bigint seen in 0.5.0+abc123",
                    "explanation": "Sych 0.5.0 caught VOID-08 overflow.",
                    "triggering_conditions": ["id = 9223372036854775808 (checked on 0.3.0)"],
                    "anchors": [
                        {
                            "side": "HEAD",
                            "path": target["path"],
                            "start_line": target["start"],
                            "end_line": target["end"],
                        }
                    ],
                }
            ],
            "usage_summary": {
                "model_attempts": 10,
                "input_tokens": 200_000,
                "cached_input_tokens": 50_000,
                "output_tokens": 80_000,
                "reasoning_tokens": 70_000,
                "unknown_usage_attempts": 0,
                "cost": {"known": 0, "reference_estimate": 70_000, "unknown_cost_attempts": 0},
                "routes": [
                    {
                        "profile": "cheap_go",
                        "model": "deepseek-v4.1-flash",
                        "billing": "subscription_quota",
                        "attempts": 10,
                    }
                ],
            },
            "unresolved_questions": [],
            "excluded_or_unreviewed": [],
            "scope_manifest": {"excluded": []},
        },
    }


class Q10HarnessTests(unittest.TestCase):
    def test_q9_policy_commit_and_arm_configs_reconstruct_exact_hashes(self):
        with tempfile.TemporaryDirectory() as scratch:
            tmp = Path(scratch)
            env = ev.scratch_env(tmp)
            base, _ = ev.snapshot(tmp, env)
            self.assertEqual(base, ev.SOURCE_REF)
            policy_ref, policy_tree = q10.build_q9_policy_commit(tmp / "repo", env)
            self.assertEqual(policy_tree, q10.Q9_POLICY_TREE)
            self.assertNotEqual(policy_ref, ev.SOURCE_REF)

            # Working tree must be restored to clean Q2 baseline .sych after sibling commit
            status = ev.git(tmp / "repo", "status", "--porcelain", env=env).decode().strip()
            self.assertEqual(status, "")
            self.assertFalse((tmp / "repo/.sych/contracts/void-08.md").exists())

            cfg_030, sha_030 = q10.load_arm_config(q10.ARM_SPECS["sych030_default"], env)
            cfg_050, sha_050 = q10.load_arm_config(q10.ARM_SPECS["sych050_default"], env)
            cfg_max, sha_max = q10.load_arm_config(q10.ARM_SPECS["sych050_max"], env)
            self.assertEqual(sha_030, sha_050)
            self.assertNotEqual(sha_050, sha_max)
            self.assertNotIn(b"reasoning_effort:", cfg_050)
            self.assertIn(b"reasoning_effort: max", cfg_max)

    def test_checked_live_review_enforces_exact_engine_and_rejects_fallback(self):
        target = {"path": "examples/conduit/server/src/Conduit/Server/Publishing.fl", "start": 20, "end": 26}
        report = _fake_report(
            engine=q10.ENGINE_050,
            config_sha="cfg50",
            policy_ref="polref",
            base="base1",
            head="head1",
            target=target,
        )
        metrics = q10.checked_live_review(
            report,
            base="base1",
            head="head1",
            target=target,
            config_sha256="cfg50",
            policy_ref="polref",
            expected_engine=q10.ENGINE_050,
            when_utc=datetime(2026, 12, 30, 17, 0, tzinfo=UTC),
        )
        self.assertEqual(metrics["engine_version"], q10.ENGINE_050)
        self.assertEqual(metrics["coverage"], "FULL")
        self.assertEqual(metrics["usage"]["rate_factor"], 1)
        self.assertEqual(metrics["usage"]["routes"][0]["profile"], "cheap_go")

        # Reject engine mismatch (e.g., 0.3.0 run passed to 0.5.0 arm)
        with self.assertRaisesRegex(ValueError, "engine mismatch"):
            q10.checked_live_review(
                report,
                base="base1",
                head="head1",
                target=target,
                config_sha256="cfg50",
                policy_ref="polref",
                expected_engine=q10.ENGINE_030,
                when_utc=datetime(2026, 12, 30, 17, 0, tzinfo=UTC),
            )

        # Reject fallback adapter
        fallback_report = _fake_report(
            engine=q10.ENGINE_050,
            config_sha="cfg50",
            policy_ref="polref",
            base="base1",
            head="head1",
            target=target,
            adapter="glm_arm:glm-5.3",
        )
        with self.assertRaisesRegex(ValueError, "unexpected model adapter"):
            q10.checked_live_review(
                fallback_report,
                base="base1",
                head="head1",
                target=target,
                config_sha256="cfg50",
                policy_ref="polref",
                expected_engine=q10.ENGINE_050,
                when_utc=datetime(2026, 12, 30, 17, 0, tzinfo=UTC),
            )

    def test_blind_bundle_redacts_engine_versions_and_candidate_rule_ids(self):
        cases = {c["id"]: c for c in ev.load_cases()}
        target = {"path": cases["N1"]["path"], "start": 20, "end": 26}
        with tempfile.TemporaryDirectory() as scratch:
            raw_dir = Path(scratch) / "raw"
            raw_dir.mkdir()
            raw_file = "sych050_max__N1__fault__head1.json"
            (raw_dir / raw_file).write_text(
                json.dumps(
                    _fake_report(
                        engine=q10.ENGINE_050,
                        config_sha="cfg",
                        policy_ref="pol",
                        base="base",
                        head="head1",
                        target=target,
                    )
                ),
                encoding="utf-8",
            )
            runs = [
                {
                    "id": "N1",
                    "rule": "VOID-08",
                    "split": "development",
                    "variant": "fault",
                    "arm": "sych050_max",
                    "head": "head1",
                    "target": target,
                    "raw_file": raw_file,
                    "metrics": {
                        "coverage": "FULL",
                        "gaps": [],
                        "open_findings_count": 1,
                    },
                }
            ]
            packet, _ = q10.build_blind_bundle(runs, raw_dir, cases, seed=214)
            dumped = json.dumps(packet)
            self.assertNotIn("0.5.0", dumped)
            self.assertNotIn("0.3.0", dumped)
            self.assertNotIn("sych050_max", dumped)
            self.assertNotIn("VOID-08", dumped)
            self.assertIn("[ENGINE]", dumped)
            self.assertIn("[RULE]", dumped)
            self.assertEqual(q10.VERSION_LEAK_RE.sub("[ENGINE]", "upgraded to v0.5.0"), "upgraded to [ENGINE]")

    def test_version_matches_rejects_substring_false_positives(self):
        self.assertTrue(q10._version_matches("sych 0.3.0", "0.3.0"))
        self.assertTrue(q10._version_matches("sych 0.5.0", "0.5.0"))
        self.assertTrue(q10._version_matches("sych 0.5.0+5deccb64", "0.5.0"))
        self.assertFalse(q10._version_matches("sych 10.3.0", "0.3.0"))
        self.assertFalse(q10._version_matches("sych 0.3.0-rc1", "0.3.0"))
        self.assertFalse(q10._version_matches("sych 0.5.0-beta.1", "0.5.0"))

    def test_evaluate_gates_flags_regressions_and_approves_valid_gain(self):
        base = {
            "detected_faults": 10,
            "high_fp_controls": 0,
            "partial_or_none_reviews": 20,
            "unknown_obligations": 80,
            "timeouts": 0,
            "failures": 0,
            "actionable_findings": 12,
            "modeled_usd": 1.6,
            "projected_monthly_usd_244": 12.2,
            "by_rule": {"VOID-08": {"detected": 2}, "VOID-10": {"detected": 2}},
        }
        good = {
            **base,
            "detected_faults": 12,
            "partial_or_none_reviews": 16,
            "actionable_findings": 14,
            "modeled_usd": 2.4,
            "projected_monthly_usd_244": 18.3,
        }
        res_good = q10.evaluate_gates({"a": base, "b": good}, "a", "b")
        self.assertTrue(res_good["passed"])

        bad_fp = {**good, "high_fp_controls": 1}
        res_fp = q10.evaluate_gates({"a": base, "b": bad_fp}, "a", "b")
        self.assertFalse(res_fp["passed"])
        self.assertFalse(res_fp["checks"]["no_new_high_fp_controls"]["pass"])

        bad_partial = {**good, "partial_or_none_reviews": 21}
        res_partial = q10.evaluate_gates({"a": base, "b": bad_partial}, "a", "b")
        self.assertFalse(res_partial["passed"])
        self.assertFalse(res_partial["checks"]["no_incomplete_rate_increase"]["pass"])

        bad_req = {**good, "by_rule": {"VOID-08": {"detected": 1}, "VOID-10": {"detected": 2}}}
        res_req = q10.evaluate_gates({"a": base, "b": bad_req}, "a", "b")
        self.assertFalse(res_req["passed"])
        self.assertFalse(res_req["checks"]["preserve_required_invariants"]["pass"])


if __name__ == "__main__":
    unittest.main()
