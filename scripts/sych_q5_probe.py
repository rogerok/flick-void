#!/usr/bin/env python3
"""Q5 (#209) verification harness for DeepSeek V4.1 Flash 1214 `max` in Sych 0.5.0.

Provides:
1. Live/offline OpenCode Go catalog & alias-drift verification (ordinary vs Fast route).
2. Archive SHA256 verification for pinned `bondiano/sych` releases.
3. Redacted wire-request assertions and negative-control outcome classification.
4. Isolated local loopback HTTP receiver proving literal `reasoning_effort: "max"`
   across all five Sych roles, `--models cheap_go` vs `--models roles`, zero fallback,
   negative controls, and `scripts/sych-pr-review.py` report compatibility.
5. Opt-in authorized minimal public OpenCode Go probe (`--live-probe`), strictly
   redacted (never prints/logs credentials, raw prompts, or reasoning text).

Uses only the Python 3 standard library.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import socketserver
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.request
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CANDIDATE_CONFIG = ROOT / "scripts/sych-q5-candidate.yaml"
PUBLISHER_PATH = ROOT / "scripts/sych-pr-review.py"

CATALOG_URL = "https://opencode.ai/inference/go/v1/models"
OPENCODE_GO_ENDPOINT = "https://opencode.ai/inference/go/openai/v1"

EXPECTED_MODEL_ID = "deepseek-v4.1-flash"
EXPECTED_FAST_MODEL_ID = "deepseek-v4.1-flash-fast"
EXPECTED_CANONICAL_ID = "deepseek/deepseek-v4.1-flash-1214"
EXPECTED_RELEASE_DATE = "2026-12-14"
EXPECTED_EFFORTS = ("low", "high", "max")
EXPECTED_REASONING_FIELD = "reasoning_content"
EXPECTED_ORDINARY_PRICES = (0.15, 0.003, 0.6)
EXPECTED_ORDINARY_GO_MONTHLY = 100

OPTIONAL_GLM_MODEL_ID = "glm-5.3"
OPTIONAL_GLM_CANONICAL_ID = "zhipuai/glm-5.3"

SYCH_050_TAG = "v0.5.0"
SYCH_050_COMMIT = "5deccb64a8589566c3b0a0f9b4b68e677462124b"
SYCH_050_LINUX_X86_64_SHA256 = (
    "89a280537ddb110cad609005b5df8a21c47b9091765b142a0ab9580c9e879a8f"
)

ALL_ROLES = ("reviewer", "verifier", "risk_auditor", "explainer", "followup")
VALID_OPENCODE_GO_EFFORTS = frozenset({"low", "high", "max"})
FORBIDDEN_LOG_KEYS = frozenset(
    {
        "reasoning",
        "reasoning_content",
        "authorization",
        "api_key",
        "secret",
        "messages",
        "prompt",
    }
)


class Q5VerificationError(ValueError):
    """Raised when catalog, digest, wire, or probe verification detects a violation."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise Q5VerificationError(message)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_archive_digest(archive_path: Path, expected_sha256: str) -> str:
    """Verify an archive's SHA256 digest cryptographically before executing it."""
    actual = sha256_file(archive_path)
    expected = expected_sha256.strip().lower()
    if expected.startswith("sha256:"):
        expected = expected[len("sha256:") :]
    _require(
        len(expected) == 64 and all(c in "0123456789abcdef" for c in expected),
        f"invalid expected SHA256 format: {expected_sha256!r}",
    )
    _require(
        actual == expected,
        f"archive digest mismatch for {archive_path.name}: expected {expected}, got {actual}",
    )
    return actual


def verify_binary_matches_archive(archive_path: Path, sych_bin: Path) -> str:
    """Verify that `sych_bin` matches the `sych` executable inside the verified tar.gz archive."""
    _require(sych_bin.is_file(), f"sych binary not found: {sych_bin}")
    bin_sha = sha256_file(sych_bin)
    with tarfile.open(archive_path, "r:gz") as tf:
        sych_members = [
            m
            for m in tf.getmembers()
            if m.isfile() and Path(m.name).name == "sych"
        ]
        _require(
            len(sych_members) == 1,
            f"expected 1 `sych` binary inside {archive_path.name}, found {len(sych_members)}",
        )
        extracted = tf.extractfile(sych_members[0])
        _require(extracted is not None, "failed to read `sych` member from archive")
        assert extracted is not None
        h = hashlib.sha256()
        for chunk in iter(lambda: extracted.read(65536), b""):
            h.update(chunk)
        archive_bin_sha = h.hexdigest()
    _require(
        bin_sha == archive_bin_sha,
        f"sych binary digest mismatch against verified archive {archive_path.name}: "
        f"archive has {archive_bin_sha}, binary has {bin_sha}",
    )
    return bin_sha


def strip_reasoning_text(obj: Any) -> Any:
    """Recursively strip reasoning/secret fields so they can never be logged or saved."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in FORBIDDEN_LOG_KEYS:
                continue
            cleaned[k] = strip_reasoning_text(v)
        return cleaned
    if isinstance(obj, list):
        return [strip_reasoning_text(item) for item in obj]
    return obj


def fetch_catalog(url: str = CATALOG_URL, timeout: int = 20) -> list[dict[str, Any]]:
    req = urllib.request.Request(url, headers={"User-Agent": "flick-void-q5/1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    data = json.loads(raw)
    items = data.get("data", data) if isinstance(data, dict) else data
    _require(isinstance(items, list), "unexpected OpenCode Go catalog payload shape")
    return [item for item in items if isinstance(item, dict)]


def _extract_prices(entry: dict[str, Any]) -> tuple[Any, Any, Any]:
    text_cost = (entry.get("cost") or {}).get("text") or {}
    input_cost = text_cost.get("input") or {}
    cache_cost = input_cost.get("cache") or {}
    output_cost = text_cost.get("output") or {}
    return (input_cost.get("price"), cache_cost.get("read"), output_cost.get("price"))


def verify_deepseek_catalog(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify DeepSeek V4.1 Flash 1214 ordinary route metadata and abort on alias drift."""
    matches = [m for m in items if m.get("id") == EXPECTED_MODEL_ID]
    _require(
        len(matches) == 1,
        f"expected exactly 1 catalog entry for {EXPECTED_MODEL_ID}, found {len(matches)}",
    )
    entry = matches[0]

    canonical_id = entry.get("canonical_id")
    _require(
        canonical_id == EXPECTED_CANONICAL_ID,
        f"alias drift detected: {EXPECTED_MODEL_ID} resolved to {canonical_id!r}, "
        f"expected {EXPECTED_CANONICAL_ID!r}",
    )

    release_date = entry.get("release_date")
    _require(
        release_date == EXPECTED_RELEASE_DATE,
        f"release date drift detected: expected {EXPECTED_RELEASE_DATE!r}, got {release_date!r}",
    )

    caps = entry.get("capabilities") or {}
    reasoning = caps.get("reasoning") or {}
    _require(reasoning.get("supported") is True, "reasoning is not marked supported")
    efforts = tuple(reasoning.get("effort") or ())
    _require(
        efforts == EXPECTED_EFFORTS,
        f"reasoning effort list drifted: expected {list(EXPECTED_EFFORTS)}, got {list(efforts)}",
    )
    _require(
        caps.get("structured_output") is True,
        "structured_output capability is not true",
    )

    chat_api = (entry.get("api") or {}).get("chat-completions") or {}
    base_url = chat_api.get("base_url")
    _require(
        base_url == OPENCODE_GO_ENDPOINT,
        f"chat-completions endpoint drifted: expected {OPENCODE_GO_ENDPOINT!r}, got {base_url!r}",
    )
    reasoning_field = (chat_api.get("compatibility") or {}).get("reasoning_field")
    _require(
        reasoning_field == EXPECTED_REASONING_FIELD,
        f"reasoning compatibility field drifted: expected {EXPECTED_REASONING_FIELD!r}, "
        f"got {reasoning_field!r}",
    )

    prices = _extract_prices(entry)
    _require(
        prices == EXPECTED_ORDINARY_PRICES,
        f"ordinary route price drift detected (or Fast route confused): "
        f"expected {EXPECTED_ORDINARY_PRICES}, got {prices}",
    )

    go_meta = entry.get("go") or {}
    monthly_go = (go_meta.get("monthly_usage") or {}).get("go")
    _require(
        monthly_go == EXPECTED_ORDINARY_GO_MONTHLY,
        f"ordinary Go monthly usage drifted: expected {EXPECTED_ORDINARY_GO_MONTHLY}, got {monthly_go!r}",
    )
    _require(go_meta.get("zdr") is True, f"zdr is not true: {go_meta.get('zdr')!r}")
    _require(
        go_meta.get("training") is False,
        f"training is not false: {go_meta.get('training')!r}",
    )
    _require(
        go_meta.get("limited_regions") is False,
        f"limited_regions is not false: {go_meta.get('limited_regions')!r}",
    )

    fast_matches = [m for m in items if m.get("id") == EXPECTED_FAST_MODEL_ID]
    fast_summary: dict[str, Any] | None = None
    if len(fast_matches) == 1:
        fm = fast_matches[0]
        fast_summary = {
            "id": fm.get("id"),
            "canonical_id": fm.get("canonical_id"),
            "prices": list(_extract_prices(fm)),
            "monthly_usage_go": ((fm.get("go") or {}).get("monthly_usage") or {}).get("go"),
            "featured": (fm.get("go") or {}).get("featured"),
        }

    return {
        "id": entry["id"],
        "name": entry.get("name"),
        "canonical_id": canonical_id,
        "release_date": release_date,
        "last_updated": entry.get("last_updated"),
        "endpoint": base_url,
        "recommended_api": entry.get("recommended_api"),
        "reasoning_efforts": list(efforts),
        "reasoning_field": reasoning_field,
        "structured_output": True,
        "limits": entry.get("limit") or {},
        "prices_per_1m_usd": {
            "input": prices[0],
            "cached_read": prices[1],
            "output": prices[2],
        },
        "peak_multipliers": (entry.get("cost") or {}).get("multipliers") or [],
        "go": {
            "featured": go_meta.get("featured"),
            "limited_regions": go_meta.get("limited_regions"),
            "training": go_meta.get("training"),
            "zdr": go_meta.get("zdr"),
            "monthly_usage": go_meta.get("monthly_usage") or {},
        },
        "fast_route_distinction": fast_summary,
    }


def extract_glm_catalog_metadata(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Extract optional GLM-5.3 catalog metadata for reference only (non-production)."""
    matches = [m for m in items if m.get("id") == OPTIONAL_GLM_MODEL_ID]
    if len(matches) != 1:
        return None
    entry = matches[0]
    caps = entry.get("capabilities") or {}
    reasoning = caps.get("reasoning") or {}
    go_meta = entry.get("go") or {}
    prices = _extract_prices(entry)
    return {
        "id": entry.get("id"),
        "name": entry.get("name"),
        "canonical_id": entry.get("canonical_id"),
        "release_date": entry.get("release_date"),
        "endpoint": ((entry.get("api") or {}).get("chat-completions") or {}).get("base_url"),
        "reasoning_efforts": list(reasoning.get("effort") or ()),
        "structured_output": caps.get("structured_output"),
        "limits": entry.get("limit") or {},
        "prices_per_1m_usd": {
            "input": prices[0],
            "cached_read": prices[1],
            "output": prices[2],
        },
        "go": {
            "featured": go_meta.get("featured"),
            "limited_regions": go_meta.get("limited_regions"),
            "training": go_meta.get("training"),
            "zdr": go_meta.get("zdr"),
            "monthly_usage": go_meta.get("monthly_usage") or {},
        },
    }


def redact_wire_request(
    path: str,
    headers: dict[str, str],
    body: dict[str, Any],
) -> dict[str, Any]:
    """Retain ONLY redacted structural fields from an emitted Chat Completions request."""
    lower_headers = {k.lower(): v for k, v in headers.items()}
    auth = lower_headers.get("authorization", "")
    session = lower_headers.get("x-opencode-session", "")
    stream_options = body.get("stream_options")
    messages = body.get("messages")
    return {
        "path": path,
        "model": body.get("model"),
        "reasoning_effort": body.get("reasoning_effort"),
        "has_reasoning_effort": "reasoning_effort" in body,
        "stream": body.get("stream"),
        "include_usage": (
            stream_options.get("include_usage")
            if isinstance(stream_options, dict)
            else None
        ),
        "has_response_format": "response_format" in body,
        "has_max_tokens": "max_tokens" in body or "max_completion_tokens" in body,
        "has_bearer_auth": auth.startswith("Bearer ") and len(auth) > len("Bearer "),
        "has_opencode_session": bool(session.strip()),
        "user_agent": lower_headers.get("user-agent"),
        "message_count": len(messages) if isinstance(messages, list) else 0,
    }


def evaluate_wire_request(
    redacted: dict[str, Any],
    *,
    expected_model: str = EXPECTED_MODEL_ID,
    expected_effort: str = "max",
) -> tuple[bool, str]:
    """Validate redacted wire fields strictly; never pass omitted/wrong effort."""
    if expected_effort not in VALID_OPENCODE_GO_EFFORTS:
        return False, f"UNSUPPORTED_EFFORT_ENUM: {expected_effort!r}"
    if redacted.get("model") != expected_model:
        return (
            False,
            f"MODEL_MISMATCH: expected {expected_model!r}, got {redacted.get('model')!r}",
        )
    if not redacted.get("has_reasoning_effort"):
        return False, "WIRE_EFFORT_OMITTED: reasoning_effort missing from request body"
    if redacted.get("reasoning_effort") != expected_effort:
        return (
            False,
            f"WIRE_EFFORT_MISMATCH: expected {expected_effort!r}, "
            f"got {redacted.get('reasoning_effort')!r}",
        )
    if redacted.get("stream") is not True:
        return False, f"STREAM_NOT_ENABLED: got {redacted.get('stream')!r}"
    if redacted.get("include_usage") is not True:
        return False, f"USAGE_NOT_REQUESTED: got {redacted.get('include_usage')!r}"
    if redacted.get("has_response_format") is not False:
        return False, "UNEXPECTED_RESPONSE_FORMAT_FIELD"
    if redacted.get("has_max_tokens") is not False:
        return False, "UNEXPECTED_MAX_TOKENS_FIELD"
    if not redacted.get("has_opencode_session"):
        return False, "MISSING_OPENCODE_SESSION_HEADER"
    if not redacted.get("has_bearer_auth"):
        return False, "MISSING_BEARER_AUTH_HEADER"
    return True, "WIRE_OK"


def extract_doctor_probe_json(stdout_text: str) -> dict[str, Any] | None:
    """Extract the trailing JSON report printed by `sych doctor --probe-model`."""
    positions = [m.start() + 1 for m in re.finditer(r"\n\{", stdout_text)]
    if stdout_text.lstrip().startswith("{"):
        positions.insert(0, stdout_text.find("{"))
    for pos in reversed(positions):
        try:
            parsed = json.loads(stdout_text[pos:])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def evaluate_probe_outcome(
    *,
    exit_code: int,
    probe_report: dict[str, Any] | None,
    wire_request: dict[str, Any] | None = None,
    http_status: int | None = None,
    expected_model: str = EXPECTED_MODEL_ID,
    expected_effort: str = "max",
) -> dict[str, Any]:
    """Classify a probe outcome; negative controls can never return status == 'MAX_SUCCESS'."""
    if wire_request is not None:
        wire_ok, wire_reason = evaluate_wire_request(
            wire_request,
            expected_model=expected_model,
            expected_effort=expected_effort,
        )
        if not wire_ok:
            return {"status": "WIRE_EFFORT_MISMATCH", "ok": False, "reason": wire_reason}

    if http_status in (401, 403):
        return {
            "status": "DENIED_AUTH_OR_REGION",
            "ok": False,
            "reason": f"HTTP {http_status} auth/entitlement/region refusal",
        }
    if http_status in (402, 429):
        return {
            "status": "QUOTA_OR_RATE_LIMITED",
            "ok": False,
            "reason": f"HTTP {http_status} quota or rate limit",
        }

    if probe_report is None:
        return {
            "status": "INVALID_PROBE_REPORT",
            "ok": False,
            "reason": f"missing or unparseable probe JSON (exit_code={exit_code})",
        }

    safe_report = strip_reasoning_text(probe_report)
    failure = safe_report.get("failure")
    if isinstance(failure, dict):
        kind = str(failure.get("kind") or "").lower()
        if kind in ("auth", "entitlement"):
            return {
                "status": "DENIED_AUTH_OR_REGION",
                "ok": False,
                "reason": f"provider failure kind={kind}",
            }
        if kind in ("rate_limited", "quota_exhausted"):
            return {
                "status": "QUOTA_OR_RATE_LIMITED",
                "ok": False,
                "reason": f"provider failure kind={kind}",
            }
        if kind:
            return {
                "status": "PROVIDER_OR_SCHEMA_FAILURE",
                "ok": False,
                "reason": f"failure kind={kind}",
            }
        # Tagged enum forms like {"Provider": {"kind": "rate_limited", ...}} or {"InvalidOutput": ...}
        if "Provider" in failure and isinstance(failure["Provider"], dict):
            pkind = str(failure["Provider"].get("kind") or "").lower()
            if pkind in ("auth", "entitlement"):
                return {
                    "status": "DENIED_AUTH_OR_REGION",
                    "ok": False,
                    "reason": f"provider failure kind={pkind}",
                }
            if pkind in ("rate_limited", "quota_exhausted"):
                return {
                    "status": "QUOTA_OR_RATE_LIMITED",
                    "ok": False,
                    "reason": f"provider failure kind={pkind}",
                }
            return {
                "status": "PROVIDER_OR_SCHEMA_FAILURE",
                "ok": False,
                "reason": f"provider failure kind={pkind or 'unknown'}",
            }
        return {
            "status": "INVALID_STRUCTURED_REPLY",
            "ok": False,
            "reason": f"probe failure keys={sorted(failure.keys())}",
        }
    if failure is not None:
        return {
            "status": "INVALID_STRUCTURED_REPLY",
            "ok": False,
            "reason": "non-null probe failure",
        }

    if exit_code != 0:
        return {
            "status": "NON_ZERO_EXIT",
            "ok": False,
            "reason": f"sych exited with code {exit_code}",
        }

    route = safe_report.get("route") or {}
    if (
        route.get("model") != expected_model
        or route.get("adapter") != "opencode_go"
        or route.get("billing") != "subscription_quota"
        or route.get("enforcement") != "subscription_observable"
    ):
        return {
            "status": "ROUTE_MISMATCH",
            "ok": False,
            "reason": "route model, adapter, billing, or enforcement mismatch",
        }

    if safe_report.get("valid") is not True or safe_report.get("echo_matches") is not True:
        return {
            "status": "INVALID_STRUCTURED_REPLY",
            "ok": False,
            "reason": (
                f"structured probe validation failed: "
                f"valid={safe_report.get('valid') is True}, "
                f"echo_matches={safe_report.get('echo_matches') is True}"
            ),
        }

    attempts = safe_report.get("attempts") or []
    if not isinstance(attempts, list) or not attempts or not all(
        isinstance(a, dict) for a in attempts
    ):
        return {
            "status": "MISSING_USAGE_ACCOUNTING",
            "ok": False,
            "reason": "no valid attempt accounting records returned",
        }

    # Check every attempt for unexpected charges or non-subscription billing sources.
    for attempt in attempts:
        charge = attempt.get("charge")
        if charge is not None and (type(charge) is not int or charge != 0):
            return {
                "status": "UNEXPECTED_OVERAGE_CHARGE",
                "ok": False,
                "reason": "non-zero or non-integer marginal charge reported on subscription route",
            }
        raw_billing_source = attempt.get("billing_source")
        if raw_billing_source not in ("go", "go-plus"):
            return {
                "status": "UNEXPECTED_BILLING_SOURCE",
                "ok": False,
                "reason": "billing_source is missing or outside OpenCode Go subscription sources",
            }

    last = attempts[-1]
    usage = last.get("usage") or {}
    in_tok = usage.get("input_tokens")
    out_tok = usage.get("output_tokens")
    if (
        type(in_tok) is not int
        or in_tok <= 0
        or type(out_tok) is not int
        or out_tok <= 0
    ):
        return {
            "status": "MISSING_USAGE_ACCOUNTING",
            "ok": False,
            "reason": "missing positive integer token counters",
        }
    if "finish" in last:
        finish = str(last.get("finish") or "").lower()
        if finish != "complete":
            return {
                "status": "INVALID_STRUCTURED_REPLY",
                "ok": False,
                "reason": f"incomplete finish state: {finish!r}",
            }
    if last.get("charge_state") != "SETTLED":
        return {
            "status": "INVALID_STRUCTURED_REPLY",
            "ok": False,
            "reason": "attempt charge_state is not SETTLED",
        }
    if last.get("failure") is not None:
        return {
            "status": "INVALID_STRUCTURED_REPLY",
            "ok": False,
            "reason": "attempt recorded non-null failure",
        }
    resolved_model = last.get("resolved_model")
    allowed_resolved = {expected_model}
    if expected_model == EXPECTED_MODEL_ID:
        allowed_resolved.add(EXPECTED_CANONICAL_ID)
    if not isinstance(resolved_model, str) or resolved_model not in allowed_resolved:
        return {
            "status": "MODEL_MISMATCH",
            "ok": False,
            "reason": "resolved_model does not match expected model or canonical revision",
        }

    billed_to_subscription = True

    return {
        "status": "MAX_SUCCESS",
        "ok": True,
        "requested": {
            "profile": route.get("profile"),
            "adapter": route.get("adapter"),
            "model": route.get("model"),
            "reasoning_effort": expected_effort,
        },
        "independently_confirmed": {
            "http_accepted": True,
            "structured_json_valid": True,
            "echo_matches": True,
            "resolved_model": last.get("resolved_model"),
            "generation_id_present": bool(last.get("generation_id")),
            "charge_state": last.get("charge_state"),
            "zero_marginal_charge": True,
            "billed_to_subscription": billed_to_subscription,
            "attempts_count": len(attempts),
            "usage": {
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "reasoning_tokens": usage.get("reasoning_tokens"),
            },
            "billing_kind": route.get("billing"),
            "enforcement": route.get("enforcement"),
            "allowance_micro_usd": last.get("allowance"),
        },
        "limitations": [
            "OpenCode Go does not echo the executed reasoning_effort level back in the HTTP response; "
            "wire-level delivery of reasoning_effort='max' is independently proven on the same binary "
            "and config via the isolated loopback receiver, while this live probe proves provider "
            "acceptance (HTTP 200), resolved_model, valid structured JSON output, and usage accounting.",
        ],
    }


def _detect_schema_reply(body: dict[str, Any], emit_candidate: bool) -> tuple[dict[str, Any], bool]:
    """Build a minimal schema-valid reply for Sych's structured prompts without logging prompts."""
    messages = body.get("messages") or []
    combined = "\n".join(
        str(m.get("content") or "") for m in messages if isinstance(m, dict)
    )

    if '"echo"' in combined and "owl-probe" in combined:
        return {"echo": "owl-probe"}, False

    if '"verdicts"' in combined and '"candidate_id"' in combined:
        cand_ids = re.findall(r"\bcand-\d+\b", combined)
        ref_ids = re.findall(r"\b(?:ref-\d+|span-\d+|S\d+)\b", combined)
        ev_ids = re.findall(r"\b(?:ev-\d+|E\d+)\b", combined)
        if cand_ids:
            return {
                "verdicts": [
                    {
                        "candidate_id": cand_ids[0],
                        "verdict": "CONFIRMED",
                        "category": "DEFECT",
                        "severity": "MEDIUM",
                        "support": "SEMANTIC_ARGUMENT",
                        "title": "Synthetic Q5 boundary defect",
                        "explanation": "Synthetic candidate confirmed for loopback role proof.",
                        "anchors": [
                            {
                                "ref_id": ref_ids[0] if ref_ids else "ref-1",
                                "start_line": 1,
                                "end_line": 1,
                            }
                        ],
                        "evidence_ids": ev_ids[:1] or ["ev-1"],
                        "alternatives_checked": ["checked synthetic caller guard"],
                        "suggested_action": "Add explicit synthetic non-negative check.",
                        "validation_expectation": "Unit test negative synthetic input.",
                        "limitations": [],
                        "suggested_change": None,
                        "unverified_external_assumptions": [],
                    }
                ],
                "context_requests": [],
            }, False
        return {"verdicts": [], "context_requests": []}, False

    if '"themes"' in combined and '"summary"' in combined:
        return {"summary": "Synthetic Q5 project synthesis.", "themes": []}, False

    if '"steps"' in combined and '"stop_id"' in combined:
        stops = sorted(set(re.findall(r"\bstop-\d+\b", combined)))
        return {
            "intent": "Synthetic Q5 tour intent.",
            "steps": [
                {
                    "stop_id": sid,
                    "title": f"Stop {sid}",
                    "purpose": "Synthetic Q5 stop purpose.",
                    "explanation": "Synthetic Q5 stop explanation.",
                    "question": None,
                    "example_snippets": [],
                }
                for sid in stops
            ],
        }, False

    if '"hypotheses"' in combined and '"answer"' in combined:
        return {
            "answer": "Synthetic Q5 follow-up answer.",
            "anchors": [],
            "hypotheses": [],
            "context_requests": [],
        }, False

    if '"assessments"' in combined and '"candidates"' not in combined:
        return {"assessments": []}, False

    candidates: list[dict[str, Any]] = []
    emitted = False
    if emit_candidate and '"candidates"' in combined:
        ref_ids = re.findall(r"\b(?:ref-\d+|span-\d+|S\d+)\b", combined)
        ev_ids = re.findall(r"\b(?:ev-\d+|E\d+)\b", combined)
        ob_ids = re.findall(r"\bob-[0-9a-f-]+\b", combined)
        ref_id = ref_ids[0] if ref_ids else "ref-1"
        candidates.append(
            {
                "category": "DEFECT",
                "claim": "Synthetic candidate to trigger verifier role.",
                "conditions": ["Input equals synthetic boundary"],
                "causal_chain": ["Changed line returns unchecked value"],
                "consequence": "Synthetic verification check invoked.",
                "anchors": [
                    {
                        "ref_id": ref_id,
                        "start_line": 1,
                        "end_line": 1,
                    }
                ],
                "evidence_ids": ev_ids[:1] or ["ev-1"],
                "obligation_ids": ob_ids[:1],
                "preference_ids": [],
                "proposed_severity": "MEDIUM",
                "disproof_question": "Does a guard prevent this synthetic value?",
            }
        )
        emitted = True

    if '"assessments"' in combined and '"candidates"' in combined:
        return {
            "assessments": [],
            "candidates": candidates,
            "context_requests": [],
            "unresolved_questions": [],
        }, emitted

    return {
        "candidates": candidates,
        "context_requests": [],
        "unresolved_questions": [],
    }, emitted


@dataclass
class FaultSpec:
    http_status: int = 200
    raw_content: str | None = None
    finish_reason: str = "stop"
    error_body: dict[str, Any] | None = None
    emit_candidate_paths: set[str] = field(default_factory=set)


class _ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class LoopbackReceiver:
    """Isolated 127.0.0.1 OpenAI-compatible SSE stub that retains only redacted wire metadata."""

    def __init__(self, fault: FaultSpec | None = None) -> None:
        self.fault = fault or FaultSpec()
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        self._emitted_candidate_once = False
        self._server: _ThreadingServer | None = None
        self._thread: threading.Thread | None = None

    def record_count(self) -> int:
        with self._lock:
            return len(self._records)

    def records_since(self, index: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._records[index:])

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def reset_candidate_gate(self) -> None:
        with self._lock:
            self._emitted_candidate_once = False

    def __enter__(self) -> LoopbackReceiver:
        receiver = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    parsed = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    parsed = {}
                if not isinstance(parsed, dict):
                    parsed = {}

                headers_dict = {k: v for k, v in self.headers.items()}
                redacted = redact_wire_request(self.path, headers_dict, parsed)

                fault = receiver.fault
                reply_obj: dict[str, Any] | None = None
                with receiver._lock:
                    receiver._records.append(redacted)
                    if fault.http_status == 200 and fault.raw_content is None:
                        allow_candidate = (
                            not receiver._emitted_candidate_once
                            and self.path in fault.emit_candidate_paths
                        )
                        reply_obj, emitted = _detect_schema_reply(
                            parsed, emit_candidate=allow_candidate
                        )
                        if emitted:
                            receiver._emitted_candidate_once = True

                if fault.http_status != 200:
                    err = fault.error_body or {
                        "error": {
                            "code": fault.http_status,
                            "message": f"synthetic HTTP {fault.http_status}",
                        }
                    }
                    payload = json.dumps(err).encode("utf-8")
                    self.send_response(fault.http_status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                content = (
                    fault.raw_content
                    if fault.raw_content is not None
                    else json.dumps(reply_obj)
                )

                chunk = {
                    "id": "gen-q5-loopback",
                    "model": EXPECTED_CANONICAL_ID,
                    "provider": "OpenCodeGoLoopback",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": fault.finish_reason,
                            "delta": {"content": content},
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 120,
                        "completion_tokens": 24,
                        "completion_tokens_details": {"reasoning_tokens": 12},
                        "opencode": {
                            "billing_source": "go",
                            "allowance": 0.000042,
                            "list_cost": 0.000042,
                        },
                    },
                }
                sse = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)

        self._server = _ThreadingServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _clean_env(tmp_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_dir / "home"),
        "XDG_CONFIG_HOME": str(tmp_dir / "xdg-config"),
        "XDG_DATA_HOME": str(tmp_dir / "xdg-data"),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "SYCH_DATABASE_URL": f"sqlite://{tmp_dir}/sych.db",
        "SYCH_OPENCODE_GO_KEY": "dummy-q5-loopback-key",
    }
    if extra:
        env.update(extra)
    return env


def _git(repo: Path, env: dict[str, str], *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Q5 Test",
            "-c",
            "user.email=q5@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_synthetic_repo(repo: Path, env: dict[str, str]) -> tuple[str, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, env, "init", "-q", "-b", "main")

    (repo / ".sych").mkdir(parents=True, exist_ok=True)
    (repo / ".sych/config.yaml").write_text(
        "schema_version: 1\n"
        "review:\n"
        "  language: en\n"
        "  profiles: [correctness, project_rules]\n"
        "architecture:\n"
        "  enabled: false\n",
        encoding="utf-8",
    )
    (repo / ".sych/rules.yaml").write_text(
        "schema_version: 1\n"
        "rules:\n"
        "  - id: Q5-SYNTH-01\n"
        "    version: 1\n"
        '    owner: "maintainers"\n'
        '    title: "Reject negative synthetic values"\n'
        "    kind: invariant\n"
        "    required: true\n"
        "    severity_on_violation: high\n"
        "    applies_to:\n"
        '      paths: ["src/**"]\n'
        '    statement: "Changed functions in src/ must reject negative values."\n'
        '    rationale: "Synthetic high-risk invariant to exercise risk_auditor routing."\n'
        "    acceptance:\n"
        "      evidence_kinds:\n"
        "        - source\n"
        "      criteria:\n"
        '        - "Inspect the changed function body."\n',
        encoding="utf-8",
    )
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src/app.py").write_text(
        "def compute(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    _git(repo, env, "add", ".")
    _git(repo, env, "commit", "-q", "-m", "base")
    base_sha = _git(repo, env, "rev-parse", "HEAD")

    (repo / "src/app.py").write_text(
        "def compute(x: int) -> int:\n    return x - 1\n",
        encoding="utf-8",
    )
    _git(repo, env, "add", "src/app.py")
    _git(repo, env, "commit", "-q", "-m", "change")
    head_sha = _git(repo, env, "rev-parse", "HEAD")
    return base_sha, head_sha


def _render_loopback_config(
    base_url: str,
    artifact_dir: Path,
    *,
    role_efforts: dict[str, str | None] | None = None,
    cheap_go_effort: str | None = "max",
    extra_profile_effort: str | None = "max",
    glm_verifier_arm: bool = False,
) -> str:
    efforts: dict[str, str | None] = {role: "max" for role in ALL_ROLES}
    if role_efforts:
        efforts.update(role_efforts)

    def effort_line(val: str | None) -> str:
        return f"      reasoning_effort: {val}\n" if val is not None else ""

    providers = [
        "    opencode_go:\n"
        "      adapter: opencode_go\n"
        f'      endpoint: "{base_url}/cheap_go"\n'
        "      api_key_env: SYCH_OPENCODE_GO_KEY\n"
        "      allowed_modes: [personal_local]\n"
        "      overage_disabled: true\n"
        "      fixed_fee: { amount_micro_usd: 10000000, allocated_micro_usd: 10000000 }\n"
    ]
    profiles = [
        "    cheap_go:\n"
        "      provider: opencode_go\n"
        f"      model: {EXPECTED_MODEL_ID}\n"
        + effort_line(cheap_go_effort)
        + "      billing_kind: subscription_quota\n"
        "      enforcement: subscription_observable\n"
    ]
    roles_lines = []
    for role in ALL_ROLES:
        providers.append(
            f"    go_{role}:\n"
            "      adapter: opencode_go\n"
            f'      endpoint: "{base_url}/{role}"\n'
            "      api_key_env: SYCH_OPENCODE_GO_KEY\n"
            "      allowed_modes: [personal_local]\n"
            "      overage_disabled: true\n"
            "      fixed_fee: { amount_micro_usd: 10000000, allocated_micro_usd: 10000000 }\n"
        )
        model_id = (
            OPTIONAL_GLM_MODEL_ID
            if glm_verifier_arm and role in ("verifier", "risk_auditor")
            else EXPECTED_MODEL_ID
        )
        profiles.append(
            f"    prof_{role}:\n"
            f"      provider: go_{role}\n"
            f"      model: {model_id}\n"
            + effort_line(efforts[role])
            + "      billing_kind: subscription_quota\n"
            "      enforcement: subscription_observable\n"
        )
        roles_lines.append(f"    {role}: prof_{role}\n")

    if extra_profile_effort is not None:
        profiles.append(
            "    extra_unused:\n"
            "      provider: opencode_go\n"
            f"      model: {EXPECTED_MODEL_ID}\n"
            + effort_line(extra_profile_effort)
            + "      billing_kind: subscription_quota\n"
            "      enforcement: subscription_observable\n"
        )

    return (
        "schema_version: 1\n"
        "mode: personal\n"
        "default_models: cheap_go\n"
        "storage:\n"
        "  database_url_env: SYCH_DATABASE_URL\n"
        "  artifact_store:\n"
        "    kind: local\n"
        f'    path: "{artifact_dir}"\n'
        "http:\n"
        '  bind: "127.0.0.1:8080"\n'
        "  public_base_url: null\n"
        "workers:\n"
        "  concurrency: 1\n"
        "  lease_seconds: 60\n"
        "  heartbeat_seconds: 15\n"
        "models:\n"
        "  providers:\n"
        + "".join(providers)
        + "  profiles:\n"
        + "".join(profiles)
        + "  roles:\n"
        + "".join(roles_lines)
        + "  fallback:\n"
        "    on: [quota_exhausted, rate_limited, transient, timeout, unsupported_capability]\n"
        "    chains:\n"
        "      profiles: {}\n"
        "      roles: {}\n"
        "      providers: {}\n"
        "    cooldown_seconds: 30\n"
        "    revert_policy: cooldown_expiry\n"
        "    wait_for_usage_reset: false\n"
        "budgets:\n"
        "  analysis:\n"
        "    max_cost_micro_usd: 600000\n"
        "    max_attempts: 40\n"
        "    max_input_tokens: 2000000\n"
        "    max_output_tokens: 24000\n"
        "    max_output_tokens_per_request: 4000\n"
        "    max_parallel_calls: 2\n"
        "    active_deadline_seconds: 900\n"
        "  project:\n"
        "    max_cost_micro_usd: 600000\n"
        "    max_attempts: 20\n"
        "    max_input_tokens: 2000000\n"
        "    max_output_tokens: 24000\n"
        "    max_output_tokens_per_request: 4000\n"
        "    max_parallel_calls: 2\n"
        "    active_deadline_seconds: 900\n"
        "  tour:\n"
        "    max_cost_micro_usd: 100000\n"
        "    max_attempts: 2\n"
        "  followup_session:\n"
        "    max_cost_micro_usd: 150000\n"
        "  tenant_daily:\n"
        "    max_cost_micro_usd: 3000000\n"
        "  tenant_monthly:\n"
        "    max_cost_micro_usd: 60000000\n"
        "execution:\n"
        "  enabled: false\n"
        "  allowed_profiles: []\n"
        "tooling:\n"
        "  dependency_install: false\n"
        "  sandbox:\n"
        "    backends: [bwrap, docker]\n"
        "    on_unavailable: degrade\n"
        "publication:\n"
        "  mode: advisory\n"
        "  max_new_inline_comments: 8\n"
        "  publish_check: false\n"
        "logging:\n"
        "  raw_prompts: false\n"
        "  raw_responses: false\n"
        "redaction:\n"
        "  token_prefixes: []\n"
        "  secret_keys: []\n"
        "  patterns: []\n"
    )


def _check_publisher_compatibility(report_path: Path, head_sha: str) -> dict[str, Any]:
    """Verify `scripts/sych-pr-review.py` parses and renders a Sych 0.5.0 `review.json`."""
    spec = importlib.util.spec_from_file_location("sych_pr_review_q5", PUBLISHER_PATH)
    _require(spec is not None and spec.loader is not None, "cannot load sych-pr-review.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    class _StubGH:
        def current_login(self) -> str:
            return "github-actions[bot]"

        def get_json(self, path: str) -> dict[str, Any]:
            return {"head": {"sha": head_sha}, "base": {"ref": "main"}}

        def get_paginated(self, path: str, max_pages: int = 30) -> list[dict[str, Any]]:
            if path.endswith("/files"):
                return [
                    {
                        "filename": "src/app.py",
                        "status": "modified",
                        "patch": "@@ -1,2 +1,2 @@\n def compute(x: int) -> int:\n-    return x + 1\n+    return x - 1\n",
                    }
                ]
            return []

    buf = io.StringIO()
    orig_resolve = mod.resolve_token
    orig_client = mod.GitHubClient
    try:
        mod.resolve_token = lambda: "dummy-gh-token"
        mod.GitHubClient = lambda _tok: _StubGH()
        with redirect_stdout(buf):
            rc = mod.main(
                [
                    "209",
                    "--repo",
                    "rogerok/flick-void",
                    "--from-json",
                    str(report_path),
                    "--dry-run",
                ]
            )
    finally:
        mod.resolve_token = orig_resolve
        mod.GitHubClient = orig_client

    rendered = buf.getvalue()
    _require(rc == 0, f"sych-pr-review.py exited with {rc}")
    _require("<!-- sych:pr-summary -->" in rendered, "missing summary marker")
    _require("0.5.0" in rendered, "missing Sych 0.5.0 engine_version in rendered summary")
    return {
        "exit_code": rc,
        "has_summary_marker": True,
        "mentions_050_engine": True,
    }


def run_loopback_suite(sych_bin: str) -> dict[str, Any]:
    """Run full isolated loopback wire-level proofs & negative controls with real `sych 0.5.0`."""
    version_out = subprocess.check_output([sych_bin, "--version"], text=True).strip()
    _require(version_out == "sych 0.5.0", f"expected 'sych 0.5.0', got {version_out!r}")

    results: dict[str, Any] = {
        "sych_version": version_out,
        "candidate_validate": {},
        "config_negative_controls": {},
        "role_profile_probes": {},
        "roles_workflow_wire_proof": {},
        "pinned_cheap_go_proof": {},
        "zero_fallback_proof": {},
        "provider_negative_controls": {},
        "publisher_compatibility": {},
    }

    with tempfile.TemporaryDirectory(prefix="sych-q5-") as scratch:
        tmp = Path(scratch)
        env = _clean_env(tmp)
        artifacts = tmp / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        repo = tmp / "repo"
        base_sha, head_sha = _create_synthetic_repo(repo, env)

        # 1. Validate the committed candidate config against this repository.
        val_proc = subprocess.run(
            [sych_bin, "config", "validate", "--config", str(CANDIDATE_CONFIG), "--repo", str(ROOT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        val_json = json.loads(val_proc.stdout)
        cheap_profile = val_json["server"]["models"]["profiles"]["cheap_go"]
        _require(
            cheap_profile.get("model") == EXPECTED_MODEL_ID
            and cheap_profile.get("reasoning_effort") == "max",
            f"candidate profile mismatch: {cheap_profile!r}",
        )
        doc_proc = subprocess.run(
            [sych_bin, "doctor", "--config", str(CANDIDATE_CONFIG), "--repo", str(ROOT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        results["candidate_validate"] = {
            "config_hash": val_json["config_hash"],
            "rules_hash": val_json["rules_hash"],
            "cheap_go_model": cheap_profile["model"],
            "cheap_go_reasoning_effort": cheap_profile["reasoning_effort"],
            "roles": val_json["server"]["models"]["roles"],
            "fallback_chains": val_json["server"]["models"]["fallback"]["chains"],
            "wait_for_usage_reset": val_json["server"]["models"]["fallback"]["wait_for_usage_reset"],
            "doctor_exit_code": doc_proc.returncode,
        }

        # 2. Validate optional GLM-5.3 verifier/risk_auditor scratch config (zero fallback).
        glm_cfg = tmp / "glm-optional.yaml"
        glm_cfg.write_text(
            _render_loopback_config("http://127.0.0.1:9", artifacts, glm_verifier_arm=True),
            encoding="utf-8",
        )
        glm_val = subprocess.run(
            [sych_bin, "config", "validate", "--config", str(glm_cfg), "--repo", str(repo)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        glm_parsed = json.loads(glm_val.stdout)["server"]["models"]["profiles"]
        _require(
            glm_parsed["prof_verifier"]["model"] == OPTIONAL_GLM_MODEL_ID
            and glm_parsed["prof_risk_auditor"]["model"] == OPTIONAL_GLM_MODEL_ID
            and glm_parsed["prof_reviewer"]["model"] == EXPECTED_MODEL_ID,
            "optional GLM verifier/risk_auditor arm config did not validate as expected",
        )
        results["candidate_validate"]["optional_glm_arm_validates"] = True

        # 3. Config negative controls.
        bad_enum_cfg = tmp / "bad-enum.yaml"
        bad_enum_cfg.write_text(
            CANDIDATE_CONFIG.read_text(encoding="utf-8").replace(
                "reasoning_effort: max", "reasoning_effort: extreme"
            ),
            encoding="utf-8",
        )
        p_enum = subprocess.run(
            [sych_bin, "config", "validate", "--config", str(bad_enum_cfg), "--repo", str(ROOT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        _require(p_enum.returncode != 0, "unsupported reasoning_effort enum was accepted!")

        bad_non_go_cfg = tmp / "bad-non-go.yaml"
        bad_non_go_cfg.write_text(
            "schema_version: 1\n"
            "mode: personal\n"
            "models:\n"
            "  providers:\n"
            "    openrouter:\n"
            "      adapter: openrouter\n"
            '      endpoint: "https://openrouter.ai/api/v1"\n'
            "      api_key_env: SYCH_OPENCODE_GO_KEY\n"
            "      allowed_modes: [personal_local]\n"
            "  profiles:\n"
            "    or_max:\n"
            "      provider: openrouter\n"
            "      model: deepseek/deepseek-v4.1-flash-1214\n"
            "      upstreams: [deepseek]\n"
            "      reasoning_effort: max\n"
            "      billing_kind: api_usage\n"
            "      enforcement: api_hard\n"
            "  roles:\n"
            "    reviewer: or_max\n",
            encoding="utf-8",
        )
        p_nongo = subprocess.run(
            [sych_bin, "config", "validate", "--config", str(bad_non_go_cfg), "--repo", str(ROOT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        _require(p_nongo.returncode != 0, "max reasoning_effort was accepted on openrouter!")

        bad_wait_cfg = tmp / "bad-wait.yaml"
        bad_wait_cfg.write_text(
            CANDIDATE_CONFIG.read_text(encoding="utf-8").replace(
                "wait_for_usage_reset: false", "wait_for_usage_reset: true"
            ),
            encoding="utf-8",
        )
        p_wait = subprocess.run(
            [sych_bin, "config", "validate", "--config", str(bad_wait_cfg), "--repo", str(ROOT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        _require(p_wait.returncode != 0, "wait_for_usage_reset: true was accepted!")

        results["config_negative_controls"] = {
            "unsupported_effort_enum_rejected": p_enum.returncode != 0,
            "max_on_openrouter_rejected": p_nongo.returncode != 0,
            "wait_for_usage_reset_rejected": p_wait.returncode != 0,
        }

        # 4. Isolated loopback receiver: ALL 5 roles (`doctor --probe-model`, `review --models roles`,
        # `review --project --models roles`, `tour --models roles`, `ask --models roles`).
        with LoopbackReceiver(
            FaultSpec(emit_candidate_paths={"/reviewer/chat/completions"})
        ) as recv:
            loop_cfg = tmp / "loopback.yaml"
            loop_cfg.write_text(
                _render_loopback_config(recv.base_url, artifacts),
                encoding="utf-8",
            )
            subprocess.run(
                [sych_bin, "db", "migrate", "--config", str(loop_cfg)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )

            # 4a. Probe every single role profile (`prof_reviewer` .. `prof_followup`).
            for role in ALL_ROLES:
                before = recv.record_count()
                proc = subprocess.run(
                    [
                        sych_bin,
                        "doctor",
                        "--config",
                        str(loop_cfg),
                        "--repo",
                        str(repo),
                        "--probe-model",
                        f"prof_{role}",
                    ],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
                probe_json = extract_doctor_probe_json(proc.stdout)
                new_recs = recv.records_since(before)
                _require(len(new_recs) == 1, f"expected 1 wire call for prof_{role}, got {len(new_recs)}")
                _require(
                    new_recs[0]["path"] == f"/{role}/chat/completions",
                    f"role {role} hit wrong path: {new_recs[0]['path']}",
                )
                outcome = evaluate_probe_outcome(
                    exit_code=proc.returncode,
                    probe_report=probe_json,
                    wire_request=new_recs[0],
                )
                _require(outcome["ok"], f"role probe failed for {role}: {outcome}")
                results["role_profile_probes"][role] = {
                    "profile": f"prof_{role}",
                    "wire": new_recs[0],
                    "status": outcome["status"],
                }

            # 4b. Change review (`--models roles`): proves reviewer, risk_auditor, and verifier live.
            before_rev = recv.record_count()
            out_dir = tmp / "review-out"
            rev_proc = subprocess.run(
                [
                    sych_bin,
                    "review",
                    "--repo",
                    str(repo),
                    "--base",
                    base_sha,
                    "--head",
                    head_sha,
                    "--config",
                    str(loop_cfg),
                    "--models",
                    "roles",
                    "--semantic",
                    "off",
                    "--schema-lint",
                    "off",
                    "--out-dir",
                    str(out_dir),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            rev_recs = recv.records_since(before_rev)
            rev_paths = sorted({r["path"] for r in rev_recs})
            for required_role in ("reviewer", "risk_auditor", "verifier"):
                expected_path = f"/{required_role}/chat/completions"
                role_calls = [r for r in rev_recs if r["path"] == expected_path]
                _require(
                    len(role_calls) >= 1,
                    f"sych review --models roles did not call {expected_path}; saw {rev_paths}",
                )
                for call in role_calls:
                    ok, reason = evaluate_wire_request(call)
                    _require(ok, f"bad wire request on {expected_path}: {reason}")

            run_dirs = [p for p in out_dir.iterdir() if p.is_dir()]
            _require(len(run_dirs) == 1, f"expected 1 out-dir run folder, found {len(run_dirs)}")
            review_json_path = run_dirs[0] / "review.json"
            review_doc = json.loads(review_json_path.read_text(encoding="utf-8"))
            run_id = review_doc["review_result"]["run_id"]

            # Verify publisher (`scripts/sych-pr-review.py`) parses 0.5.0 review.json cleanly.
            results["publisher_compatibility"] = _check_publisher_compatibility(
                review_json_path, head_sha
            )
            results["publisher_compatibility"]["review_stdout_len"] = len(rev_proc.stdout)

            # 4c. Whole-project review (`--project --models roles`): proves explainer live.
            recv.reset_candidate_gate()
            before_proj = recv.record_count()
            subprocess.run(
                [
                    sych_bin,
                    "review",
                    "--project",
                    "--repo",
                    str(repo),
                    "--head",
                    head_sha,
                    "--config",
                    str(loop_cfg),
                    "--models",
                    "roles",
                    "--semantic",
                    "off",
                    "--schema-lint",
                    "off",
                    "--format",
                    "json",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            proj_recs = recv.records_since(before_proj)
            explainer_calls = [r for r in proj_recs if r["path"] == "/explainer/chat/completions"]
            _require(
                len(explainer_calls) >= 1,
                f"sych review --project --models roles did not call /explainer/chat/completions; "
                f"saw {sorted({r['path'] for r in proj_recs})}",
            )
            for call in explainer_calls:
                ok, reason = evaluate_wire_request(call)
                _require(ok, f"bad wire request on /explainer/chat/completions: {reason}")

            # 4d. Tour (`sych tour --models roles`) and follow-up (`sych ask --models roles`).
            before_tour = recv.record_count()
            tour_proc = subprocess.run(
                [
                    sych_bin,
                    "tour",
                    "--run",
                    run_id,
                    "--config",
                    str(loop_cfg),
                    "--repo",
                    str(repo),
                    "--models",
                    "roles",
                    "--format",
                    "json",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            tour_recs = recv.records_since(before_tour)
            _require(len(tour_recs) >= 1, "sych tour made no model request")
            for call in tour_recs:
                ok, reason = evaluate_wire_request(call)
                _require(ok, f"bad wire request in sych tour: {reason}")
            tour_json = json.loads(tour_proc.stdout)
            tour_steps = (tour_json.get("tour") or {}).get("steps") or []
            _require(bool(tour_steps), "sych tour produced no steps; cannot exercise sych ask")
            step_id = tour_steps[0]["id"]
            before_ask = recv.record_count()
            subprocess.run(
                [
                    sych_bin,
                    "ask",
                    "--run",
                    run_id,
                    "--step",
                    step_id,
                    "--question",
                    "Why was this synthetic change flagged?",
                    "--config",
                    str(loop_cfg),
                    "--repo",
                    str(repo),
                    "--models",
                    "roles",
                    "--format",
                    "json",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            ask_recs = recv.records_since(before_ask)
            _require(len(ask_recs) >= 1, "sych ask made no model request")
            for call in ask_recs:
                ok, reason = evaluate_wire_request(call)
                _require(ok, f"bad wire request in sych ask: {reason}")

            results["roles_workflow_wire_proof"] = {
                "change_review_paths": sorted({r["path"] for r in rev_recs}),
                "change_review_call_count": len(rev_recs),
                "project_review_paths": sorted({r["path"] for r in proj_recs}),
                "explainer_call_count": len(explainer_calls),
                "tour_paths": sorted({r["path"] for r in tour_recs}),
                "ask_paths": sorted({r["path"] for r in ask_recs}),
                "all_calls_sent_max": all(
                    r.get("reasoning_effort") == "max" and r.get("model") == EXPECTED_MODEL_ID
                    for r in (rev_recs + proj_recs + tour_recs + ask_recs)
                ),
            }

            # 4e. Single-profile pinning (`--models cheap_go`) routes ALL review calls to `/cheap_go`.
            before_pin = recv.record_count()
            subprocess.run(
                [
                    sych_bin,
                    "review",
                    "--repo",
                    str(repo),
                    "--base",
                    base_sha,
                    "--head",
                    head_sha,
                    "--config",
                    str(loop_cfg),
                    "--models",
                    "cheap_go",
                    "--semantic",
                    "off",
                    "--schema-lint",
                    "off",
                    "--format",
                    "json",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            pin_recs = recv.records_since(before_pin)
            _require(len(pin_recs) >= 1, "--models cheap_go made no model request")
            pin_paths = sorted({r["path"] for r in pin_recs})
            _require(
                pin_paths == ["/cheap_go/chat/completions"],
                f"--models cheap_go leaked to non-pinned paths: {pin_paths}",
            )
            for call in pin_recs:
                ok, reason = evaluate_wire_request(call)
                _require(ok, f"bad wire request for --models cheap_go: {reason}")
            results["pinned_cheap_go_proof"] = {
                "paths": pin_paths,
                "call_count": len(pin_recs),
                "all_calls_sent_max": True,
            }

        # 5. Negative control: omitted `reasoning_effort` when profile leaves it unset.
        with LoopbackReceiver() as omit_recv:
            omit_cfg = tmp / "omitted-effort.yaml"
            omit_cfg.write_text(
                _render_loopback_config(omit_recv.base_url, artifacts, cheap_go_effort=None),
                encoding="utf-8",
            )
            p_omit = subprocess.run(
                [
                    sych_bin,
                    "doctor",
                    "--config",
                    str(omit_cfg),
                    "--repo",
                    str(repo),
                    "--probe-model",
                    "cheap_go",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            omit_recs = omit_recv.records_since(0)
            _require(len(omit_recs) == 1, "expected 1 call for omitted-effort test")
            omit_outcome = evaluate_probe_outcome(
                exit_code=p_omit.returncode,
                probe_report=extract_doctor_probe_json(p_omit.stdout),
                wire_request=omit_recs[0],
            )
            _require(
                not omit_outcome["ok"] and omit_outcome["status"] == "WIRE_EFFORT_MISMATCH",
                f"omitted effort was not caught: {omit_outcome}",
            )

        # 6. Negative controls against real `sych 0.5.0`: 401, 403, 429 (also proves zero fallback),
        # and malformed structured JSON reply.
        neg_specs = [
            ("http_401_auth", FaultSpec(http_status=401), "DENIED_AUTH_OR_REGION"),
            (
                "http_403_denied_region",
                FaultSpec(
                    http_status=403,
                    error_body={"error": {"code": 403, "message": "region not permitted"}},
                ),
                "DENIED_AUTH_OR_REGION",
            ),
            (
                "http_429_quota",
                FaultSpec(
                    http_status=429,
                    error_body={"error": {"code": 429, "message": "rate limit exceeded"}},
                ),
                "QUOTA_OR_RATE_LIMITED",
            ),
            (
                "malformed_structured_json",
                FaultSpec(http_status=200, raw_content="not valid json {{{"),
                "INVALID_STRUCTURED_REPLY",
            ),
            (
                "truncated_length_reply",
                FaultSpec(http_status=200, raw_content='{"echo": "owl-probe"}', finish_reason="length"),
                "INVALID_STRUCTURED_REPLY",
            ),
        ]
        neg_results: dict[str, Any] = {
            "omitted_effort_rejected": True,
        }
        for name, spec, expected_status in neg_specs:
            with LoopbackReceiver(spec) as f_recv:
                f_cfg = tmp / f"{name}.yaml"
                f_cfg.write_text(
                    _render_loopback_config(f_recv.base_url, artifacts),
                    encoding="utf-8",
                )
                f_proc = subprocess.run(
                    [
                        sych_bin,
                        "doctor",
                        "--config",
                        str(f_cfg),
                        "--repo",
                        str(repo),
                        "--probe-model",
                        "cheap_go",
                    ],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
                f_recs = f_recv.records_since(0)
                parsed_out = extract_doctor_probe_json(f_proc.stdout)
                outcome = evaluate_probe_outcome(
                    exit_code=f_proc.returncode,
                    probe_report=parsed_out,
                    wire_request=f_recs[0] if f_recs else None,
                )
                _require(
                    not outcome["ok"] and outcome["status"] == expected_status,
                    f"negative control {name} produced {outcome}, expected {expected_status}",
                )
                if name == "http_429_quota":
                    _require(
                        len(f_recs) == 1
                        and f_recs[0]["path"] == "/cheap_go/chat/completions",
                        f"429 triggered unexpected fallback/retry: {f_recs}",
                    )
                    results["zero_fallback_proof"] = {
                        "attempts_on_429": len(f_recs),
                        "paths_called": [r["path"] for r in f_recs],
                        "switched_profile": False,
                    }
                neg_results[name] = {
                    "exit_code": f_proc.returncode,
                    "classified_status": outcome["status"],
                    "wire_calls": len(f_recs),
                }
        results["provider_negative_controls"] = neg_results

    return strip_reasoning_text(results)


def run_live_probe(sych_bin: str, config_path: Path = CANDIDATE_CONFIG) -> dict[str, Any]:
    """Run ONE authorized minimal public OpenCode Go probe after catalog & alias-drift verification."""
    _require(
        bool(os.environ.get("SYCH_OPENCODE_GO_KEY", "").strip()),
        "SYCH_OPENCODE_GO_KEY is not set; refusing live probe",
    )
    version_out = subprocess.check_output([sych_bin, "--version"], text=True).strip()
    _require(version_out == "sych 0.5.0", f"expected 'sych 0.5.0', got {version_out!r}")
    catalog_items = fetch_catalog()
    catalog_verified = verify_deepseek_catalog(catalog_items)
    glm_meta = extract_glm_catalog_metadata(catalog_items)

    with tempfile.TemporaryDirectory(prefix="sych-q5-live-") as scratch:
        tmp = Path(scratch)
        env = {
            **os.environ,
            "SYCH_DATABASE_URL": f"sqlite://{tmp}/sych-live-probe.db",
        }
        val_proc = subprocess.run(
            [sych_bin, "config", "validate", "--config", str(config_path), "--repo", str(ROOT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=30,
        )
        _require(val_proc.returncode == 0, "candidate config failed `sych config validate`")
        val_doc = json.loads(val_proc.stdout)
        cheap_profile = val_doc["server"]["models"]["profiles"].get("cheap_go") or {}
        _require(
            cheap_profile.get("model") == EXPECTED_MODEL_ID
            and cheap_profile.get("reasoning_effort") == "max",
            "candidate config cheap_go profile must pin deepseek-v4.1-flash with reasoning_effort: max",
        )
        try:
            proc = subprocess.run(
                [
                    sych_bin,
                    "doctor",
                    "--config",
                    str(config_path),
                    "--repo",
                    str(ROOT),
                    "--probe-model",
                    "cheap_go",
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
                timeout=180,
            )
        except subprocess.TimeoutExpired as exc:
            raise Q5VerificationError("live OpenCode Go probe timed out after 180s") from exc
        parsed = extract_doctor_probe_json(proc.stdout)
        outcome = evaluate_probe_outcome(
            exit_code=proc.returncode,
            probe_report=parsed,
            expected_model=EXPECTED_MODEL_ID,
            expected_effort="max",
        )
        return strip_reasoning_text(
            {
                "catalog": catalog_verified,
                "optional_glm_catalog_metadata": glm_meta,
                "live_probe": outcome,
            }
        )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-catalog",
        action="store_true",
        help="Fetch and verify live OpenCode Go catalog & alias-drift guard.",
    )
    parser.add_argument(
        "--verify-archive",
        type=Path,
        help="Verify a downloaded sych archive against --expected-sha256.",
    )
    parser.add_argument(
        "--expected-sha256",
        default=SYCH_050_LINUX_X86_64_SHA256,
        help="Expected SHA256 hex digest for --verify-archive.",
    )
    parser.add_argument(
        "--loopback-suite",
        action="store_true",
        help="Run isolated local loopback wire proofs & negative controls with --sych-bin.",
    )
    parser.add_argument(
        "--live-probe",
        action="store_true",
        help="Run ONE authorized minimal public OpenCode Go probe with --sych-bin.",
    )
    parser.add_argument(
        "--sych-bin",
        default=os.environ.get("SYCH_050_BIN", "sych"),
        help="Path to the verified Sych 0.5.0 binary.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=CANDIDATE_CONFIG,
        help="Candidate Sych config path for --live-probe.",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    output: dict[str, Any] = {}
    if args.verify_archive:
        output["verified_archive_sha256"] = verify_archive_digest(
            args.verify_archive, args.expected_sha256
        )
        if args.loopback_suite or args.live_probe:
            output["verified_binary_sha256"] = verify_binary_matches_archive(
                args.verify_archive, Path(args.sych_bin)
            )
    if args.check_catalog:
        items = fetch_catalog()
        output["catalog"] = verify_deepseek_catalog(items)
        output["optional_glm_catalog_metadata"] = extract_glm_catalog_metadata(items)
    if args.loopback_suite:
        output["loopback_suite"] = run_loopback_suite(args.sych_bin)
    exit_code = 0
    if args.live_probe:
        live_result = run_live_probe(args.sych_bin, args.config)
        output["live_probe_run"] = live_result
        if not live_result["live_probe"].get("ok"):
            exit_code = 1

    if not output:
        print(
            "No action selected; pass --check-catalog, --verify-archive, "
            "--loopback-suite, or --live-probe.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(strip_reasoning_text(output), indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Q5VerificationError as exc:
        print(f"[sych_q5_probe] VERIFICATION FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
