"""Offline unit tests for the Q8 live comparison harness and blinder."""

import copy
import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import sych_eval as ev
import sych_q8 as q8


def _valid_catalog_entry():
    return {
        "id": q8.EXPECTED_MODEL_ID,
        "canonical_id": q8.EXPECTED_CANONICAL_ID,
        "release_date": q8.EXPECTED_RELEASE_DATE,
        "cost": {
            "text": {
                "input": {"price": 0.15, "cache": {"read": 0.003}},
                "output": {"price": 0.6},
            }
        },
        "go": {"zdr": True, "training": False},
    }


def _sample_review_json(base, head, config, policy_ref, findings=None, adapter=None):
    return {
        "policy": {
            "id": "sha256:pol",
            "rules_hash": "sha256:rules",
            "source": {"kind": "trusted_ref", "commit": "sha1:" + policy_ref},
        },
        "policy_review": {
            "provenance": [{"layer": "server", "sha256": "sha256:" + config}]
        },
        "diff_manifest": {
            "diff_base": "sha1:" + base,
            "head": "sha1:" + head,
            "omissions": [],
            "files": [
                {
                    "new": {"path": "packages/void-auth/src/Void/Auth/Session.fl"},
                    "generated": False,
                    "hunks": [{"new_start": 10, "new_lines": 5}],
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
                            "path": "packages/void-auth/src/Void/Auth/Session.fl",
                            "start_line": 10,
                            "end_line": 15,
                        }
                    }
                ],
            }
        ],
        "review_result": {
            "execution_outcome": "PLAN_EXECUTED",
            "recommendation": "APPROVE",
            "coverage": "COMPLETE_FOR_SCOPE",
            "provenance": {
                "engine_version": ev.ENGINE,
                "model_adapters": [adapter or q8.EXPECTED_ADAPTER],
            },
            "excluded_or_unreviewed": [],
            "scope_manifest": {"excluded": []},
            "unresolved_questions": [],
            "obligations": [
                {
                    "rule_id": "VOID-08",
                    "required": True,
                    "applicability": "APPLIES",
                    "status": "SATISFIED",
                }
            ],
            "findings": findings or [],
            "usage_summary": {
                "model_attempts": 3,
                "input_tokens": 50_000,
                "output_tokens": 10_000,
                "reasoning_tokens": 8_000,
                "unknown_usage_attempts": 0,
                "cost": {
                    "known": 13_500,
                    "reference_estimate": 13_500,
                    "unknown_cost_attempts": 0,
                },
            },
        },
    }


class Q8HarnessTests(unittest.TestCase):
    def test_verify_catalog_rejects_alias_release_and_price_drift(self):
        good = _valid_catalog_entry()
        info = q8.verify_catalog([good])
        self.assertEqual(info["canonical_id"], q8.EXPECTED_CANONICAL_ID)

        for bad_catalog in ([], [good, good]):
            with self.assertRaisesRegex(ValueError, "missing or ambiguous model"):
                q8.verify_catalog(bad_catalog)

        drifted = copy.deepcopy(good)
        drifted["canonical_id"] = "deepseek/deepseek-v4.1-flash-9999"
        with self.assertRaisesRegex(ValueError, "alias drift"):
            q8.verify_catalog([drifted])

        old_date = copy.deepcopy(good)
        old_date["release_date"] = "2026-12-01"
        with self.assertRaisesRegex(ValueError, "release drift"):
            q8.verify_catalog([old_date])

        for field_path in (
            ("input", "price"),
            ("input", "cache", "read"),
            ("output", "price"),
        ):
            repriced = copy.deepcopy(good)
            node = repriced["cost"]["text"]
            for key in field_path[:-1]:
                node = node[key]
            node[field_path[-1]] = 0.99
            with self.assertRaisesRegex(ValueError, "price drift"):
                q8.verify_catalog([repriced])

    def test_interleave_schedule_rotates_arms_deterministically(self):
        cases = [{"id": "N1"}, {"id": "R1"}]
        sched = q8.interleave_schedule(cases, ("baseline", "q3", "q3-q4"))
        self.assertEqual(
            [(c["id"], v, a) for c, v, a in sched],
            [
                ("N1", "fault", "baseline"),
                ("N1", "fault", "q3"),
                ("N1", "fault", "q3-q4"),
                ("N1", "control", "q3"),
                ("N1", "control", "q3-q4"),
                ("N1", "control", "baseline"),
                ("R1", "fault", "q3-q4"),
                ("R1", "fault", "baseline"),
                ("R1", "fault", "q3"),
                ("R1", "control", "baseline"),
                ("R1", "control", "q3"),
                ("R1", "control", "q3-q4"),
            ],
        )
        self.assertEqual(sched, q8.interleave_schedule(cases, ("baseline", "q3", "q3-q4")))

    def test_checked_live_review_rejects_fallback_adapter_and_computes_cost(self):
        target = {
            "path": "packages/void-auth/src/Void/Auth/Session.fl",
            "start": 11,
            "end": 12,
        }
        off_peak = datetime(2026, 12, 27, 16, 0, tzinfo=UTC)  # Sunday off-peak (1x)
        data = _sample_review_json(ev.SOURCE_REF, "b" * 40, ev.CONFIG, "c" * 40)
        metrics = q8.checked_live_review(
            data, ev.SOURCE_REF, "b" * 40, target, ev.CONFIG, "c" * 40, off_peak
        )
        self.assertEqual(metrics["coverage"], "FULL")
        self.assertEqual(metrics["gaps"], [])
        self.assertEqual(metrics["usage"]["rate_factor"], 1)
        # 50k * $0.15/1M = 7500 + 10k * $0.60/1M = 6000 => 13500 micro-USD
        self.assertEqual(metrics["usage"]["modeled_micro_usd"], 13_500)

        peak = datetime(2026, 12, 28, 7, 0, tzinfo=UTC)  # Monday 06:00-10:00 UTC (2x)
        peak_metrics = q8.checked_live_review(
            data, ev.SOURCE_REF, "b" * 40, target, ev.CONFIG, "c" * 40, peak
        )
        self.assertEqual(peak_metrics["usage"]["rate_factor"], 2)
        self.assertEqual(peak_metrics["usage"]["modeled_micro_usd"], 27_000)

        fallback = _sample_review_json(
            ev.SOURCE_REF, "b" * 40, ev.CONFIG, "c" * 40, adapter="other:glm-5.3"
        )
        with self.assertRaisesRegex(ValueError, "unexpected model adapter"):
            q8.checked_live_review(
                fallback, ev.SOURCE_REF, "b" * 40, target, ev.CONFIG, "c" * 40, off_peak
            )

    def test_blind_bundle_strips_arm_policy_and_rule_id_and_scores_cleanly(self):
        cases = {c["id"]: c for c in ev.load_cases()}
        p1 = cases["P1"]
        target = {"path": p1["path"], "start": 10, "end": 12}
        finding = {
            "id": "f-1",
            "lifecycle": "OPEN",
            "category": "RULE_VIOLATION",
            "severity": "HIGH",
            "rule_id": "VOID-12",
            "title": "VOID-12: Decode runs before length guard",
            "explanation": "Violates VOID-12 by decoding arbitrary length strings.",
            "triggering_conditions": [
                "Input of 1024 bytes triggers VOID-12 decode before length check."
            ],
            "consequence": "Unbounded allocation.",
            "suggested_action": "Check length before decoding.",
            "anchors": [
                {"side": "HEAD", "path": p1["path"], "start_line": 9, "end_line": 11}
            ],
        }
        with tempfile.TemporaryDirectory() as scratch:
            raw_dir = Path(scratch)
            raw_fault = _sample_review_json(
                ev.SOURCE_REF, "1" * 40, ev.CONFIG, "p" * 40, findings=[finding]
            )
            raw_ctrl = _sample_review_json(
                ev.SOURCE_REF, "2" * 40, ev.CONFIG, "p" * 40, findings=[finding]
            )
            (raw_dir / "fault.json").write_text(json.dumps(raw_fault), encoding="utf-8")
            (raw_dir / "ctrl.json").write_text(json.dumps(raw_ctrl), encoding="utf-8")

            when = datetime(2026, 12, 27, 16, 0, tzinfo=UTC)
            m_f = q8.checked_live_review(
                raw_fault, ev.SOURCE_REF, "1" * 40, target, ev.CONFIG, "p" * 40, when
            )
            m_c = q8.checked_live_review(
                raw_ctrl, ev.SOURCE_REF, "2" * 40, target, ev.CONFIG, "p" * 40, when
            )
            m_f["latency_ms"] = 1000
            m_c["latency_ms"] = 2000
            # Make control PARTIAL to prove high-severity FP is still tracked!
            m_c["coverage"] = "PARTIAL"
            m_c["gaps"] = ["partial"]

            runs = [
                {
                    "id": "P1",
                    "rule": "VOID-12",
                    "split": "development",
                    "variant": "fault",
                    "arm": "q3-q4",
                    "head": "1" * 40,
                    "target": target,
                    "raw_file": "fault.json",
                    "metrics": m_f,
                },
                {
                    "id": "P1",
                    "rule": "VOID-12",
                    "split": "development",
                    "variant": "control",
                    "arm": "q3-q4",
                    "head": "2" * 40,
                    "target": target,
                    "raw_file": "ctrl.json",
                    "metrics": m_c,
                },
            ]
            packet, key_map = q8.build_blind_bundle(runs, raw_dir, cases, seed=42)
            blob = json.dumps(packet)
            # Ensure zero arm / policy / rule_id leakage into the blinded packet
            self.assertNotIn("q3-q4", blob)
            self.assertNotIn("VOID-12", blob)
            self.assertIn("Input of 1024 bytes triggers [RULE]", blob)
            self.assertNotIn("p" * 40, blob)
            self.assertNotIn("sha256:pol", blob)
            self.assertNotIn("sha256:rules", blob)
            self.assertNotIn("obligations", blob)

            labels = {}
            for item in packet["items"]:
                labels[item["blind_id"]] = [
                    {
                        "fid": f["fid"],
                        "verdict": "claim",
                        "mechanism": True,
                        "consequence": True,
                    }
                    for f in item["findings"]
                ]

            agg = q8.aggregate_scores(runs, key_map, labels)
            s = agg["summary"]["q3-q4"]
            self.assertEqual(s["detected_faults"], 1)
            self.assertEqual(s["false_alarm_controls"], 1)
            self.assertEqual(s["high_fp_controls"], 1)
            self.assertEqual(s["partial_or_none_reviews"], 1)
            self.assertAlmostEqual(s["precision_unique_claims"], 0.5)

    def test_detect_quota_error_ignores_plain_numbers(self):
        self.assertIsNone(q8.detect_quota_error("run 429104 completed in 401ms", None))
        self.assertIsNotNone(q8.detect_quota_error("HTTP 429 Too Many Requests", None))
        self.assertIsNotNone(q8.detect_quota_error("provider quota_exhausted", None))
        # Normal review prose mentioning "unauthorized" in unresolved_questions must not abort.
        prose = {"review_result": {"unresolved_questions": ["Can an unauthorized caller reach delete?"]}}
        self.assertIsNone(q8.detect_quota_error("", prose))
        quota_q = {"review_result": {"unresolved_questions": ["Provider returned quota_exhausted"]}}
        self.assertIsNotNone(q8.detect_quota_error("", quota_q))

    def test_build_blind_bundle_rejects_missing_raw_file(self):
        cases = {c["id"]: c for c in ev.load_cases()}
        p1 = cases["P1"]
        runs = [
            {
                "id": "P1",
                "rule": "VOID-12",
                "split": "development",
                "variant": "fault",
                "arm": "q3",
                "head": "1" * 40,
                "target": {"path": p1["path"], "start": 10, "end": 12},
                "raw_file": "missing.json",
                "metrics": {"coverage": "FULL", "gaps": [], "open_findings_count": 1},
            }
        ]
        with tempfile.TemporaryDirectory() as scratch:
            with self.assertRaisesRegex(ValueError, "missing raw review file"):
                q8.build_blind_bundle(runs, Path(scratch), cases)

    def test_run_live_review_unlinks_stale_raw_on_failure_and_bad_json(self):
        with tempfile.TemporaryDirectory() as scratch:
            work = Path(scratch)
            (work / "repo").mkdir()
            raw_out = work / "raw" / "stale.json"
            raw_out.parent.mkdir()
            target = {"path": "a.fl", "start": 1, "end": 1}

            # 1) Non-zero exit unlinks stale raw_out and reports wrote_raw=False
            raw_out.write_text('{"stale": true}', encoding="utf-8")
            with (
                patch.dict(os.environ, {"SYCH_OPENCODE_GO_KEY": "dummy"}),
                patch.object(
                    q8.subprocess,
                    "run",
                    side_effect=[
                        subprocess.CompletedProcess([], 0, b"", b""),
                        subprocess.CompletedProcess([], 1, b"", b"boom"),
                    ],
                ),
            ):
                metrics, quota_hit, wrote_raw = q8.run_live_review(
                    "sych", work, {}, "a" * 40, "b" * 40, target, "c" * 64, "d" * 40, raw_out
                )
            self.assertFalse(wrote_raw)
            self.assertIsNone(quota_hit)
            self.assertFalse(raw_out.exists())
            self.assertEqual(metrics["execution_outcome"], "EXIT_1")
            self.assertEqual(metrics["gaps"], ["failed"])

            # 2) Exit 0 with invalid JSON records INVALID_JSON failure and leaves no raw file
            raw_out.write_text('{"stale": true}', encoding="utf-8")
            with (
                patch.dict(os.environ, {"SYCH_OPENCODE_GO_KEY": "dummy"}),
                patch.object(
                    q8.subprocess,
                    "run",
                    side_effect=[
                        subprocess.CompletedProcess([], 0, b"", b""),
                        subprocess.CompletedProcess([], 0, b"not-json", b""),
                    ],
                ),
            ):
                metrics, quota_hit, wrote_raw = q8.run_live_review(
                    "sych", work, {}, "a" * 40, "b" * 40, target, "c" * 64, "d" * 40, raw_out
                )
            self.assertFalse(wrote_raw)
            self.assertIsNone(quota_hit)
            self.assertFalse(raw_out.exists())
            self.assertEqual(metrics["execution_outcome"], "INVALID_JSON")
            self.assertEqual(metrics["gaps"], ["failed"])


if __name__ == "__main__":
    unittest.main()
