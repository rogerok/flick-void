"""Offline & loopback tests for Q5 (#209) DeepSeek V4.1 Flash 1214 `max` verification.

Runs completely offline with zero network calls and zero real credentials.
When `SYCH_050_BIN` points to a verified `sych 0.5.0` binary, also executes the
full real-binary loopback wire proof across all five roles and negative controls.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import sych_q5_probe as q5


def _valid_catalog_items() -> list[dict]:
    return [
        {
            "id": "deepseek-v4.1-flash",
            "name": "DeepSeek V4.1 Flash 1214",
            "canonical_id": "deepseek/deepseek-v4.1-flash-1214",
            "release_date": "2026-12-14",
            "last_updated": "2026-12-14",
            "recommended_api": "chat-completions",
            "api": {
                "chat-completions": {
                    "base_url": "https://opencode.ai/inference/go/openai/v1",
                    "compatibility": {"reasoning_field": "reasoning_content"},
                }
            },
            "capabilities": {
                "reasoning": {"supported": True, "effort": ["low", "high", "max"]},
                "structured_output": True,
            },
            "cost": {
                "text": {
                    "input": {"price": 0.15, "cache": {"read": 0.003}},
                    "output": {"price": 0.6},
                },
                "multipliers": [{"factor": 2}],
            },
            "go": {
                "featured": True,
                "limited_regions": False,
                "monthly_usage": {"go": 100, "go-plus": 200, "go-teams": 105},
                "training": False,
                "zdr": True,
            },
            "limit": {"context": 1_000_000, "output": 384_000},
        },
        {
            "id": "deepseek-v4.1-flash-fast",
            "name": "DeepSeek V4.1 Flash 1214 Fast",
            "canonical_id": "deepseek/deepseek-v4.1-flash-1214",
            "release_date": "2026-12-15",
            "cost": {
                "text": {
                    "input": {"price": 0.3, "cache": {"read": 0.006}},
                    "output": {"price": 1.2},
                }
            },
            "go": {"featured": False, "monthly_usage": {"go": 20}},
        },
        {
            "id": "glm-5.3",
            "name": "GLM-5.3",
            "canonical_id": "zhipuai/glm-5.3",
            "release_date": "2026-08-14",
            "api": {
                "chat-completions": {
                    "base_url": "https://opencode.ai/inference/go/openai/v1",
                }
            },
            "capabilities": {
                "reasoning": {"supported": True, "effort": ["low", "high", "max"]},
                "structured_output": True,
            },
            "cost": {
                "text": {
                    "input": {"price": 1.4, "cache": {"read": 0.26}},
                    "output": {"price": 4.4},
                }
            },
            "go": {
                "featured": True,
                "limited_regions": False,
                "monthly_usage": {"go": 200, "go-plus": 400, "go-teams": 205},
                "training": False,
                "zdr": True,
            },
            "limit": {"context": 1_000_000, "output": 131_072},
        },
    ]


def _valid_probe_report() -> dict:
    return {
        "probe": "cheap_go",
        "run_id": "01999999-0000-7000-8000-000000000001",
        "route": {
            "profile": "cheap_go",
            "provider": "opencode_go",
            "adapter": "opencode_go",
            "model": "deepseek-v4.1-flash",
            "upstreams": [],
            "billing": "subscription_quota",
            "enforcement": "subscription_observable",
            "price_revision": None,
        },
        "valid": True,
        "echo_matches": True,
        "failure": None,
        "attempts": [
            {
                "resolved_model": "deepseek/deepseek-v4.1-flash-1214",
                "generation_id": "gen-1",
                "finish": "complete",
                "usage": {
                    "input_tokens": 110,
                    "output_tokens": 45,
                    "reasoning_tokens": 30,
                },
                "billing_source": "go",
                "allowance": 44,
                "list_cost": 44,
            }
        ],
    }


def _valid_wire_request() -> dict:
    return q5.redact_wire_request(
        "/cheap_go/chat/completions",
        {
            "Authorization": "Bearer super-secret-canary-token",
            "x-opencode-session": "task-123",
            "User-Agent": "sych/0.5.0",
        },
        {
            "model": "deepseek-v4.1-flash",
            "reasoning_effort": "max",
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "private prompt body"}],
        },
    )


class CatalogAndAliasDriftTests(unittest.TestCase):
    def test_valid_ordinary_catalog_and_optional_glm_metadata(self):
        items = _valid_catalog_items()
        verified = q5.verify_deepseek_catalog(items)
        self.assertEqual(verified["id"], "deepseek-v4.1-flash")
        self.assertEqual(verified["canonical_id"], "deepseek/deepseek-v4.1-flash-1214")
        self.assertEqual(verified["reasoning_efforts"], ["low", "high", "max"])
        self.assertTrue(verified["structured_output"])
        self.assertEqual(verified["fast_route_distinction"]["id"], "deepseek-v4.1-flash-fast")
        self.assertEqual(verified["fast_route_distinction"]["monthly_usage_go"], 20)

        glm = q5.extract_glm_catalog_metadata(items)
        self.assertIsNotNone(glm)
        assert glm is not None
        self.assertEqual(glm["canonical_id"], "zhipuai/glm-5.3")
        self.assertEqual(glm["reasoning_efforts"], ["low", "high", "max"])

    def test_negative_control_alias_and_metadata_drift_fail_loudly(self):
        base = _valid_catalog_items()
        mutations = [
            ("alias_drift", lambda d: d.__setitem__("canonical_id", "deepseek/deepseek-v4.2-flash-0101")),
            ("release_date_drift", lambda d: d.__setitem__("release_date", "2027-01-05")),
            ("max_removed", lambda d: d["capabilities"]["reasoning"].__setitem__("effort", ["low", "high"])),
            ("structured_output_off", lambda d: d["capabilities"].__setitem__("structured_output", False)),
            ("endpoint_drift", lambda d: d["api"]["chat-completions"].__setitem__("base_url", "https://opencode.ai/v1")),
            ("fast_route_prices", lambda d: d["cost"]["text"]["output"].__setitem__("price", 1.2)),
            ("fast_monthly_quota", lambda d: d["go"]["monthly_usage"].__setitem__("go", 20)),
            ("zdr_disabled", lambda d: d["go"].__setitem__("zdr", False)),
            ("training_enabled", lambda d: d["go"].__setitem__("training", True)),
            ("limited_regions_on", lambda d: d["go"].__setitem__("limited_regions", True)),
        ]
        for label, mutate in mutations:
            with self.subTest(mutation=label):
                mutated = copy.deepcopy(base)
                mutate(mutated[0])
                with self.assertRaises(q5.Q5VerificationError):
                    q5.verify_deepseek_catalog(mutated)


class WireAndNegativeControlTests(unittest.TestCase):
    def test_redaction_strips_secrets_prompts_and_reasoning_text(self):
        redacted = _valid_wire_request()
        serialized = json.dumps(redacted)
        self.assertNotIn("super-secret-canary-token", serialized)
        self.assertNotIn("private prompt body", serialized)
        self.assertTrue(redacted["has_bearer_auth"])
        self.assertEqual(redacted["reasoning_effort"], "max")

        dirty = {
            "ok": True,
            "reasoning_content": "secret chain of thought",
            "nested": [{"reasoning": "more thought", "authorization": "Bearer abc", "keep": 42}],
        }
        cleaned = q5.strip_reasoning_text(dirty)
        cleaned_str = json.dumps(cleaned)
        self.assertNotIn("secret chain of thought", cleaned_str)
        self.assertNotIn("more thought", cleaned_str)
        self.assertNotIn("Bearer abc", cleaned_str)
        self.assertEqual(cleaned["nested"][0]["keep"], 42)

    def test_positive_probe_separates_requested_and_independently_confirmed(self):
        res = q5.evaluate_probe_outcome(
            exit_code=0,
            probe_report=_valid_probe_report(),
            wire_request=_valid_wire_request(),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "MAX_SUCCESS")
        self.assertEqual(res["requested"]["reasoning_effort"], "max")
        self.assertEqual(
            res["independently_confirmed"]["resolved_model"],
            "deepseek/deepseek-v4.1-flash-1214",
        )
        self.assertTrue(res["independently_confirmed"]["structured_json_valid"])
        self.assertTrue(res["independently_confirmed"]["billed_to_subscription"])
        self.assertTrue(res["independently_confirmed"]["zero_marginal_charge"])
        self.assertNotIn("billing_source", res["independently_confirmed"])

        # Non-subscription billing source or non-zero marginal charge must be rejected.
        balance_rep = copy.deepcopy(_valid_probe_report())
        balance_rep["attempts"][0]["billing_source"] = "balance"
        res_bal = q5.evaluate_probe_outcome(exit_code=0, probe_report=balance_rep)
        self.assertFalse(res_bal["ok"])
        self.assertEqual(res_bal["status"], "UNEXPECTED_BILLING_SOURCE")

        overage_rep = copy.deepcopy(_valid_probe_report())
        overage_rep["attempts"][0]["charge"] = 500
        res_ov = q5.evaluate_probe_outcome(exit_code=0, probe_report=overage_rep)
        self.assertFalse(res_ov["ok"])
        self.assertEqual(res_ov["status"], "UNEXPECTED_OVERAGE_CHARGE")

    def test_negative_controls_never_report_max_success(self):
        # 1. Unsupported effort enum
        ok_enum, reason_enum = q5.evaluate_wire_request(_valid_wire_request(), expected_effort="extreme")
        self.assertFalse(ok_enum)
        self.assertIn("UNSUPPORTED_EFFORT_ENUM", reason_enum)

        # 2. Ignored / omitted reasoning_effort on the wire
        omitted_wire = dict(_valid_wire_request(), has_reasoning_effort=False, reasoning_effort=None)
        res_omit = q5.evaluate_probe_outcome(
            exit_code=0, probe_report=_valid_probe_report(), wire_request=omitted_wire
        )
        self.assertFalse(res_omit["ok"])
        self.assertEqual(res_omit["status"], "WIRE_EFFORT_MISMATCH")

        # 2b. Silent downgrade to `high` on the wire
        high_wire = dict(_valid_wire_request(), reasoning_effort="high")
        res_high = q5.evaluate_probe_outcome(
            exit_code=0, probe_report=_valid_probe_report(), wire_request=high_wire
        )
        self.assertFalse(res_high["ok"])
        self.assertEqual(res_high["status"], "WIRE_EFFORT_MISMATCH")

        # 3. Denied region / auth (HTTP 403 / 401 and provider failure variants)
        for status in (401, 403):
            res_deny = q5.evaluate_probe_outcome(
                exit_code=1, probe_report=None, http_status=status
            )
            self.assertFalse(res_deny["ok"])
            self.assertEqual(res_deny["status"], "DENIED_AUTH_OR_REGION")

        entitlement_rep = dict(_valid_probe_report(), valid=False, failure={"Provider": {"kind": "entitlement"}})
        res_ent = q5.evaluate_probe_outcome(exit_code=2, probe_report=entitlement_rep)
        self.assertFalse(res_ent["ok"])
        self.assertEqual(res_ent["status"], "DENIED_AUTH_OR_REGION")

        # 4. Quota / HTTP 429 rate limit
        for status in (402, 429):
            res_quota = q5.evaluate_probe_outcome(
                exit_code=1, probe_report=None, http_status=status
            )
            self.assertFalse(res_quota["ok"])
            self.assertEqual(res_quota["status"], "QUOTA_OR_RATE_LIMITED")

        rate_rep = dict(_valid_probe_report(), valid=False, failure={"Provider": {"kind": "rate_limited"}})
        res_rate = q5.evaluate_probe_outcome(exit_code=2, probe_report=rate_rep)
        self.assertFalse(res_rate["ok"])
        self.assertEqual(res_rate["status"], "QUOTA_OR_RATE_LIMITED")

        # 5. Invalid / malformed structured JSON reply or truncated reply
        bad_json_rep = dict(_valid_probe_report(), valid=False, echo_matches=False, failure={"InvalidOutput": "parse error"})
        res_bad = q5.evaluate_probe_outcome(exit_code=2, probe_report=bad_json_rep)
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["status"], "INVALID_STRUCTURED_REPLY")

        trunc_rep = copy.deepcopy(_valid_probe_report())
        trunc_rep["attempts"][0]["finish"] = "truncated"
        res_trunc = q5.evaluate_probe_outcome(exit_code=0, probe_report=trunc_rep)
        self.assertFalse(res_trunc["ok"])
        self.assertEqual(res_trunc["status"], "INVALID_STRUCTURED_REPLY")

    def test_archive_digest_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            blob = Path(tmp) / "fake.tar.gz"
            blob.write_bytes(b"synthetic-sych-archive-bytes")
            expected = hashlib.sha256(b"synthetic-sych-archive-bytes").hexdigest()
            self.assertEqual(q5.verify_archive_digest(blob, expected), expected)
            self.assertEqual(q5.verify_archive_digest(blob, f"sha256:{expected}"), expected)
            with self.assertRaises(q5.Q5VerificationError):
                q5.verify_archive_digest(blob, "0" * 64)
            with self.assertRaises(q5.Q5VerificationError):
                q5.verify_archive_digest(blob, "not-a-digest")

    def test_candidate_config_boundary_does_not_alter_live_ci(self):
        candidate_text = q5.CANDIDATE_CONFIG.read_text(encoding="utf-8")
        live_text = (q5.ROOT / "scripts/sych-ci.yaml").read_text(encoding="utf-8")
        self.assertIn("reasoning_effort: max", candidate_text)
        self.assertIn("model: deepseek-v4.1-flash", candidate_text)
        self.assertIn("overage_disabled: true", candidate_text)
        self.assertIn("wait_for_usage_reset: false", candidate_text)
        self.assertIn("raw_prompts: false", candidate_text)
        self.assertIn("raw_responses: false", candidate_text)
        # Live production config remains untouched until #214 (Q10).
        self.assertNotIn("reasoning_effort:", live_text)

    def test_loopback_receiver_http_roundtrip_and_fault_injection(self):
        with q5.LoopbackReceiver() as recv:
            payload = json.dumps(
                {
                    "model": "deepseek-v4.1-flash",
                    "reasoning_effort": "max",
                    "stream": True,
                    "stream_options": {"include_usage": True},
                    "messages": [{"role": "user", "content": 'Reply {"echo": "owl-probe"}'}],
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{recv.base_url}/reviewer/chat/completions",
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer dummy-test-token",
                    "x-opencode-session": "task-loopback",
                    "User-Agent": "sych/0.5.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = resp.read().decode("utf-8")
            self.assertIn("owl-probe", body)
            self.assertEqual(len(recv.records), 1)
            ok, reason = q5.evaluate_wire_request(recv.records[0])
            self.assertTrue(ok, reason)
            self.assertNotIn("dummy-test-token", json.dumps(recv.records[0]))

        with q5.LoopbackReceiver(q5.FaultSpec(http_status=403)) as recv_403:
            req_403 = urllib.request.Request(
                f"{recv_403.base_url}/cheap_go/chat/completions",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_403, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()


class RealSych050LoopbackIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(
        bool(os.environ.get("SYCH_050_BIN")),
        "Set SYCH_050_BIN to a verified sych 0.5.0 binary to run real-binary loopback tests.",
    )
    def test_real_sych_050_end_to_end_loopback_suite(self):
        sych_bin = os.environ["SYCH_050_BIN"]
        summary = q5.run_loopback_suite(sych_bin)
        self.assertIn("0.5.0", summary["sych_version"])
        self.assertEqual(sorted(summary["role_profile_probes"].keys()), sorted(q5.ALL_ROLES))
        self.assertTrue(summary["roles_workflow_wire_proof"]["all_calls_sent_max"])
        self.assertTrue(summary["pinned_cheap_go_proof"]["all_calls_sent_max"])
        self.assertFalse(summary["zero_fallback_proof"]["switched_profile"])
        self.assertEqual(summary["publisher_compatibility"]["exit_code"], 0)


if __name__ == "__main__":
    unittest.main()
