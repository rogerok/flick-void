"""Offline & loopback tests for Q5 (#209) DeepSeek V4.1 Flash 1214 `max` verification.

Runs completely offline with zero external network calls and zero real credentials
(local 127.0.0.1 loopback only). When `SYCH_050_BIN` points to a verified `sych 0.5.0`
binary, also executes the full real-binary loopback wire proof across all five roles
and negative controls.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import sych_budget as budget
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
                "charge_state": "SETTLED",
                "failure": None,
                "charge": None,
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

        # Missing or mismatched resolved_model must be rejected.
        for bad_resolved in (None, "deepseek/other-model-9999"):
            bad_res_rep = copy.deepcopy(_valid_probe_report())
            bad_res_rep["attempts"][0]["resolved_model"] = bad_resolved
            res_mod = q5.evaluate_probe_outcome(exit_code=0, probe_report=bad_res_rep)
            self.assertFalse(res_mod["ok"])
            self.assertEqual(res_mod["status"], "MODEL_MISMATCH")

        # Missing or non-subscription billing source or non-zero marginal charge must be rejected.
        for bad_source in (None, "balance"):
            balance_rep = copy.deepcopy(_valid_probe_report())
            balance_rep["attempts"][0]["billing_source"] = bad_source
            res_bal = q5.evaluate_probe_outcome(exit_code=0, probe_report=balance_rep)
            self.assertFalse(res_bal["ok"])
            self.assertEqual(res_bal["status"], "UNEXPECTED_BILLING_SOURCE")

        # CLI `--live-probe` must exit non-zero whenever `live_probe.ok` is False.
        failed_live = {
            "catalog": {},
            "optional_glm_catalog_metadata": None,
            "live_probe": {"status": "DENIED_AUTH_OR_REGION", "ok": False, "reason": "HTTP 403"},
        }
        buf = io.StringIO()
        with patch.object(q5, "run_live_probe", return_value=failed_live), redirect_stdout(buf):
            rc = q5.main(["--live-probe", "--sych-bin", "/nonexistent/sych"])
        self.assertEqual(rc, 1)
        self.assertIn("DENIED_AUTH_OR_REGION", buf.getvalue())

        overage_rep = copy.deepcopy(_valid_probe_report())
        overage_rep["attempts"][0]["charge"] = 500
        res_ov = q5.evaluate_probe_outcome(exit_code=0, probe_report=overage_rep)
        self.assertFalse(res_ov["ok"])
        self.assertEqual(res_ov["status"], "UNEXPECTED_OVERAGE_CHARGE")

        # Earlier attempt with positive charge or float charge must not be hidden by clean last attempt.
        prior_charge_rep = copy.deepcopy(_valid_probe_report())
        prior_charge_rep["attempts"].insert(0, {"charge": 10, "billing_source": "go"})
        res_prior = q5.evaluate_probe_outcome(exit_code=0, probe_report=prior_charge_rep)
        self.assertFalse(res_prior["ok"])
        self.assertEqual(res_prior["status"], "UNEXPECTED_OVERAGE_CHARGE")

        float_charge_rep = copy.deepcopy(_valid_probe_report())
        float_charge_rep["attempts"][0]["charge"] = 0.5
        res_float = q5.evaluate_probe_outcome(exit_code=0, probe_report=float_charge_rep)
        self.assertFalse(res_float["ok"])
        self.assertEqual(res_float["status"], "UNEXPECTED_OVERAGE_CHARGE")

        # Wrong billing/enforcement contour on route must fail loudly.
        for field_name, bad_val in (("billing", "api_usage"), ("enforcement", "api_hard")):
            bad_route = copy.deepcopy(_valid_probe_report())
            bad_route["route"][field_name] = bad_val
            res_route = q5.evaluate_probe_outcome(exit_code=0, probe_report=bad_route)
            self.assertFalse(res_route["ok"])
            self.assertEqual(res_route["status"], "ROUTE_MISMATCH")

        # Non-SETTLED charge_state or empty/None explicit finish must fail loudly.
        unsettled = copy.deepcopy(_valid_probe_report())
        unsettled["attempts"][0]["charge_state"] = "UNKNOWN"
        res_unsettled = q5.evaluate_probe_outcome(exit_code=0, probe_report=unsettled)
        self.assertFalse(res_unsettled["ok"])
        self.assertEqual(res_unsettled["status"], "INVALID_STRUCTURED_REPLY")

        for bad_finish in ("", None, "truncated"):
            bad_fin_rep = copy.deepcopy(_valid_probe_report())
            bad_fin_rep["attempts"][0]["finish"] = bad_finish
            res_fin = q5.evaluate_probe_outcome(exit_code=0, probe_report=bad_fin_rep)
            self.assertFalse(res_fin["ok"])
            self.assertEqual(res_fin["status"], "INVALID_STRUCTURED_REPLY")

        # Free-text failure strings must never leak secrets/reasoning into returned reason.
        secret_fail = copy.deepcopy(_valid_probe_report())
        secret_fail["failure"] = "Bearer TOPSECRET_CANARY reasoning text"
        res_secret = q5.evaluate_probe_outcome(exit_code=2, probe_report=secret_fail)
        self.assertFalse(res_secret["ok"])
        self.assertNotIn("TOPSECRET_CANARY", json.dumps(res_secret))

        attempt_fail = copy.deepcopy(_valid_probe_report())
        attempt_fail["attempts"][0]["failure"] = "Bearer ATTEMPT_SECRET_CANARY"
        res_afail = q5.evaluate_probe_outcome(exit_code=0, probe_report=attempt_fail)
        self.assertFalse(res_afail["ok"])
        self.assertNotIn("ATTEMPT_SECRET_CANARY", json.dumps(res_afail))

        # Wire check rejects unexpected response_format or max_tokens fields.
        for bad_wire_field in ("has_response_format", "has_max_tokens"):
            bad_wire = dict(_valid_wire_request(), **{bad_wire_field: True})
            ok_w, _ = q5.evaluate_wire_request(bad_wire)
            self.assertFalse(ok_w)

        # extract_doctor_probe_json picks the trailing JSON object even with earlier `{` noise.
        noisy = 'ok   note: {not json\nok   config: valid\n{"probe": "cheap_go", "valid": true}\n'
        self.assertEqual(q5.extract_doctor_probe_json(noisy), {"probe": "cheap_go", "valid": True})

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

            # Verify binary-to-archive binding rejects tampered binaries.
            bin_bytes = b"#!/bin/sh\necho sych 0.5.0\n"
            sych_bin = Path(tmp) / "sych"
            sych_bin.write_bytes(bin_bytes)
            tar_path = Path(tmp) / "sych-0.5.0.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tf:
                tf.add(sych_bin, arcname="sych-0.5.0/sych")
            self.assertEqual(
                q5.verify_binary_matches_archive(tar_path, sych_bin),
                hashlib.sha256(bin_bytes).hexdigest(),
            )
            tampered_bin = Path(tmp) / "sych-tampered"
            tampered_bin.write_bytes(b"different-binary")
            with self.assertRaises(q5.Q5VerificationError):
                q5.verify_binary_matches_archive(tar_path, tampered_bin)

    def test_candidate_config_boundary_does_not_alter_live_ci(self):
        candidate_lines = [
            line.strip() for line in q5.CANDIDATE_CONFIG.read_text(encoding="utf-8").splitlines()
        ]
        self.assertIn("reasoning_effort: max", candidate_lines)
        self.assertIn("model: deepseek-v4.1-flash", candidate_lines)
        self.assertIn("overage_disabled: true", candidate_lines)
        self.assertIn("wait_for_usage_reset: false", candidate_lines)
        self.assertIn("raw_prompts: false", candidate_lines)
        self.assertIn("raw_responses: false", candidate_lines)
        # Live production config remains byte-for-byte identical to the Q6 baseline until #214 (Q10).
        live_bytes = (q5.ROOT / "scripts/sych-ci.yaml").read_bytes()
        self.assertEqual(hashlib.sha256(live_bytes).hexdigest(), budget.BASE_SHA)
        self.assertNotIn(b"reasoning_effort:", live_bytes)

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
            records = recv.records_since(0)
            self.assertEqual(len(records), 1)
            ok, reason = q5.evaluate_wire_request(records[0])
            self.assertTrue(ok, reason)
            self.assertNotIn("dummy-test-token", json.dumps(records[0]))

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
