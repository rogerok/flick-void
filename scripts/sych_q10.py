#!/usr/bin/env python3
"""Q10 (#214) live paired comparison harness: isolate Sych 0.3.0 -> 0.5.0 -> 0.5.0 max.

Reuses the Q2/Q8 paired corpus (`tests/sych-eval/pairs.toml`) and sanitized source base
(`ev.BASE` / `ev.SOURCE_REF`), holding the promoted live Q9 policy (`VOID-01..08, VOID-10`)
fixed across all three arms:

  - `sych030_default`: pinned Sych 0.3.0 + baseline `scripts/sych-ci.yaml` (effort unset)
  - `sych050_default`: verified Sych 0.5.0 + identical baseline config (isolates binary change)
  - `sych050_max`:     verified Sych 0.5.0 + `reasoning_effort: max` at unchanged limits

Keeps raw review outputs strictly in a caller-specified private scratch directory outside Git.
Uses only the Python 3 standard library.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import random
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import sych_budget as budget
import sych_eval as ev
import sych_q5_probe as q5
import sych_q8 as q8
from sych_eval import digest, git, require

# Immutable main commit carrying the live Q9 policy (.sych/), baseline sych-ci.yaml,
# and Q5 candidate sych-q5-candidate.yaml before Q10 modifies live CI config.
Q10_POLICY_REV = "c3f178b73c979273dbfde1eeabb6e3d9161e5c8e"
Q9_POLICY_TREE = "f2f07baa437a70da512e2623a4be9e9f265546aa"
BASELINE_CONFIG_SHA256 = "db98af6de77a8aa9fb33c5fd571537cb9eb5397f892bb5e89f2ff1ac36d79bd4"
MAX_CONFIG_SHA256 = "e6562666e026cbca1d95d6d5cd70ed376fd71886e11baa88a6ecd5f1d8155d86"

ENGINE_030 = ev.ENGINE
ENGINE_050 = "0.5.0+5deccb64a8589566c3b0a0f9b4b68e677462124b"

EXPECTED_ADAPTER = q8.EXPECTED_ADAPTER
LIVE_REVIEW_TIMEOUT_SECONDS = 960
COST_RESERVE_MICRO_USD = 500_000
MAX_CONSECUTIVE_ANOMALIES = 2

ARMS = ("sych030_default", "sych050_default", "sych050_max")
PILOT_CASES = ("N1", "R1", "T1", "P1")
DEV_REMAINING_CASES = ("W1", "W2", "T2", "P2", "D1", "A1", "A2", "M1")
HOLDOUT_CASES = ("N2", "R2", "D2", "M2")

VERSION_LEAK_RE = re.compile(r"\bv?0\.[35]\.0(?:\+[0-9a-f]+)?\b")


@dataclass(frozen=True)
class ArmSpec:
    name: str
    engine_version: str
    binary_kind: str  # "0.3.0" or "0.5.0"
    config_rel_path: str
    expected_original_config_sha256: str
    requested_effort: str | None


ARM_SPECS: dict[str, ArmSpec] = {
    "sych030_default": ArmSpec(
        name="sych030_default",
        engine_version=ENGINE_030,
        binary_kind="0.3.0",
        config_rel_path="scripts/sych-ci.yaml",
        expected_original_config_sha256=BASELINE_CONFIG_SHA256,
        requested_effort=None,
    ),
    "sych050_default": ArmSpec(
        name="sych050_default",
        engine_version=ENGINE_050,
        binary_kind="0.5.0",
        config_rel_path="scripts/sych-ci.yaml",
        expected_original_config_sha256=BASELINE_CONFIG_SHA256,
        requested_effort=None,
    ),
    "sych050_max": ArmSpec(
        name="sych050_max",
        engine_version=ENGINE_050,
        binary_kind="0.5.0",
        config_rel_path="scripts/sych-q5-candidate.yaml",
        expected_original_config_sha256=MAX_CONFIG_SHA256,
        requested_effort="max",
    ),
}


def _frozen_bytes(rev: str, rel_path: str, env: dict[str, str]) -> bytes:
    try:
        return git(ev.ROOT, "show", f"{rev}:{rel_path}", env=env)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise ValueError(f"failed to read {rev}:{rel_path}: {detail}") from exc


def load_arm_config(spec: ArmSpec, env: dict[str, str]) -> tuple[bytes, str]:
    """Load the pinned config for an arm and redirect artifact storage into scratch."""
    raw = _frozen_bytes(Q10_POLICY_REV, spec.config_rel_path, env)
    require(
        digest(raw) == spec.expected_original_config_sha256,
        f"unexpected original config digest for {spec.name}: "
        f"expected {spec.expected_original_config_sha256}, got {digest(raw)}",
    )
    scratch_cfg = raw.replace(b'"/tmp/sych-ci-artifacts"', b'"./artifacts"')
    require(digest(scratch_cfg) != digest(raw), "artifact storage override missing")
    return scratch_cfg, digest(scratch_cfg)


def build_q9_policy_commit(repo: Path, env: dict[str, str]) -> tuple[str, str]:
    """Create a sibling policy commit in scratch carrying the exact live Q9 `.sych/` tree."""
    tree_hash = git(ev.ROOT, "rev-parse", f"{Q10_POLICY_REV}:.sych", env=env).decode().strip()
    require(
        tree_hash == Q9_POLICY_TREE,
        f"unexpected Q9 policy tree at {Q10_POLICY_REV}: expected {Q9_POLICY_TREE}, got {tree_hash}",
    )

    policy_dir = repo / ".sych"
    if policy_dir.exists():
        shutil.rmtree(policy_dir)
    policy_dir.mkdir(parents=True, exist_ok=True)

    archive_bytes = git(ev.ROOT, "archive", Q10_POLICY_REV, "--", ".sych", env=env)
    with tarfile.open(fileobj=io.BytesIO(archive_bytes)) as archive:
        for member in archive:
            if not member.isfile():
                continue
            extracted = archive.extractfile(member)
            assert extracted is not None
            dest = repo / member.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(extracted.read())

    git(repo, "add", "-A", "-f", ".sych", env=env)
    tree = git(repo, "write-tree", env=env).decode().strip()
    policy_ref = (
        git(repo, "commit-tree", tree, "-p", ev.SOURCE_REF, "-m", "Policy Q9", env=env)
        .decode()
        .strip()
    )
    # Restore baseline .sych in working tree/index before constructing any reviewed diff.
    git(repo, "restore", "--source=HEAD", "--staged", "--worktree", ".sych", env=env)
    # Clean untracked .sych files added by Q9 (e.g., contracts/void-08.md, void-10.md)
    git(repo, "clean", "-fd", "--", ".sych", env=env)
    actual_policy_tree = (
        git(repo, "rev-parse", f"{tree}:.sych", env=env).decode().strip()
    )
    require(
        actual_policy_tree == Q9_POLICY_TREE,
        f"reconstructed Q9 policy tree mismatch: {actual_policy_tree} != {Q9_POLICY_TREE}",
    )
    return policy_ref, actual_policy_tree


def checked_live_review(
    data: dict[str, Any],
    *,
    base: str,
    head: str,
    target: dict[str, Any],
    config_sha256: str,
    policy_ref: str,
    expected_engine: str,
    when_utc: datetime,
) -> dict[str, Any]:
    """Verify live provenance (exact engine, config, policy, zero fallback) and extract metrics."""
    result = data["review_result"]
    policy = data["policy"]
    require(
        policy["source"]["kind"] == "trusted_ref"
        and policy["source"]["commit"] == "sha1:" + policy_ref,
        f"wrong policy ref: {policy['source']}",
    )
    layers = data["policy_review"]["provenance"]
    require(
        any(
            x["layer"] == "server" and x["sha256"] == "sha256:" + config_sha256
            for x in layers
        ),
        "wrong server config digest",
    )
    prov = result["provenance"]
    require(
        prov["engine_version"] == expected_engine,
        f"engine mismatch: expected {expected_engine}, got {prov['engine_version']}",
    )
    adapters = prov["model_adapters"]
    require(
        adapters == [EXPECTED_ADAPTER],
        f"unexpected model adapter (no fallback allowed): {adapters}",
    )

    diff = data["diff_manifest"]
    require(
        diff["head"] == "sha1:" + head and diff["diff_base"] == "sha1:" + base,
        "unexpected comparison",
    )
    (file_entry,) = diff["files"]
    require(
        file_entry["new"]["path"] == target["path"] and not file_entry["generated"],
        "unexpected review path",
    )
    require(
        any(
            h["new_lines"]
            and h["new_start"] <= target["end"]
            and h["new_start"] + h["new_lines"] > target["start"]
            for h in file_entry["hunks"]
        ),
        "expected hunk absent",
    )
    refs = [
        fragment["code_ref"]
        for packet in data["context_packets"]
        for fragment in packet["fragments"]
        if fragment.get("code_ref")
    ]
    require(
        any(
            r["side"] == "HEAD"
            and r["path"] == target["path"]
            and r["start_line"] <= target["end"]
            and r["end_line"] >= target["start"]
            for r in refs
        ),
        "target did not reach a context packet",
    )

    coverage = q8.map_coverage(result.get("coverage"))
    gaps = q8.extract_gaps(data, coverage)
    obligations = [o for o in (result.get("obligations") or []) if isinstance(o, dict)]
    applicable = [o for o in obligations if o.get("applicability") == "APPLIES"]
    unknown_obs = [o["rule_id"] for o in applicable if o.get("status") == "UNKNOWN"]
    violated_obs = [o["rule_id"] for o in applicable if o.get("status") == "VIOLATED"]
    satisfied_obs = [o["rule_id"] for o in applicable if o.get("status") == "SATISFIED"]

    usage = result["usage_summary"]
    inp = int(usage.get("input_tokens", 0))
    cached = int(usage.get("cached_input_tokens", 0))
    out = int(usage.get("output_tokens", 0))
    reasoning = int(usage.get("reasoning_tokens", 0))
    cached_clamped = min(max(cached, 0), inp)
    reasoning_clamped = min(max(reasoning, 0), out)
    factor = budget.multiplier(budget.DEEPSEEK, when_utc)
    modeled_micro_usd = (
        budget.cost(budget.DEEPSEEK, inp, cached_clamped, out, reasoning_clamped) * factor
    )
    cost_obj = usage.get("cost") or {}
    open_findings = [
        f
        for f in (result.get("findings") or [])
        if isinstance(f, dict) and f.get("lifecycle", "OPEN") == "OPEN"
    ]
    routes = usage.get("routes") if isinstance(usage.get("routes"), list) else []
    sanitized_routes = []
    for r in routes:
        if isinstance(r, dict):
            sanitized_routes.append(
                {
                    "profile": r.get("profile"),
                    "model": r.get("model"),
                    "billing": r.get("billing"),
                    "attempts": r.get("attempts"),
                    "known_cost": r.get("known_cost"),
                    "reference_estimate": r.get("reference_estimate"),
                }
            )

    return {
        "engine_version": prov["engine_version"],
        "execution_outcome": result.get("execution_outcome"),
        "recommendation": result.get("recommendation"),
        "raw_coverage": result.get("coverage"),
        "coverage": coverage,
        "gaps": gaps,
        "policy_hash": policy["id"],
        "rules_hash": policy["rules_hash"],
        "applicable_obligations": [o["rule_id"] for o in applicable],
        "unknown_obligations": unknown_obs,
        "violated_obligations": violated_obs,
        "satisfied_obligations": satisfied_obs,
        "open_findings_count": len(open_findings),
        "usage": {
            "model_attempts": int(usage.get("model_attempts", 0)),
            "input_tokens": inp,
            "cached_input_tokens": cached,
            "output_tokens": out,
            "reasoning_tokens": reasoning,
            "unknown_usage_attempts": int(usage.get("unknown_usage_attempts", 0)),
            "unknown_cost_attempts": int(cost_obj.get("unknown_cost_attempts", 0)),
            "known_cost_micro_usd": int(cost_obj.get("known", 0)),
            "reference_estimate_micro_usd": int(cost_obj.get("reference_estimate", 0)),
            "rate_factor": factor,
            "modeled_micro_usd": modeled_micro_usd,
            "routes": sanitized_routes,
        },
        "unresolved_questions_count": len(result.get("unresolved_questions") or []),
    }


def run_live_review(
    *,
    sych_bin: str,
    spec: ArmSpec,
    work: Path,
    env: dict[str, str],
    base: str,
    head: str,
    target: dict[str, Any],
    config_sha256: str,
    policy_ref: str,
    raw_out: Path,
    timeout: int = LIVE_REVIEW_TIMEOUT_SECONDS,
) -> tuple[dict[str, Any], str | None, bool]:
    """Execute one isolated live Sych review for a Q10 arm and store raw JSON outside Git."""
    started = time.monotonic()
    when_utc = datetime.now(UTC)
    raw_out.unlink(missing_ok=True)
    db_url = f"sqlite://{work}/sych.db"
    run_env = {
        **env,
        "SYCH_DATABASE_URL": db_url,
        "SYCH_OPENCODE_GO_KEY": os.environ["SYCH_OPENCODE_GO_KEY"],
    }
    try:
        subprocess.run(
            [sych_bin, "db", "migrate", "--config", "../config.yaml"],
            cwd=work / "repo",
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        metrics = q8._failed_metrics("MIGRATE_TIMEOUT", "timeout", when_utc, started)
        metrics["engine_version"] = spec.engine_version
        return metrics, None, False
    except subprocess.CalledProcessError as exc:
        metrics = q8._failed_metrics(f"MIGRATE_EXIT_{exc.returncode}", "failed", when_utc, started)
        metrics["engine_version"] = spec.engine_version
        return metrics, None, False
    try:
        proc = subprocess.run(
            [
                sych_bin,
                "review",
                "--repo",
                ".",
                "--base",
                base,
                "--head",
                head,
                "--policy-ref",
                policy_ref,
                "--config",
                "../config.yaml",
                "--models",
                "cheap_go",
                "--semantic",
                "off",
                "--schema-lint",
                "off",
                "--format",
                "json",
            ],
            cwd=work / "repo",
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stderr_raw = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else str(exc.stderr or "")
        )
        quota_hit = q8.detect_quota_error(stderr_raw, None)
        metrics = q8._failed_metrics("TIMEOUT", "timeout", when_utc, started)
        metrics["engine_version"] = spec.engine_version
        return metrics, quota_hit, False

    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        quota_hit = q8.detect_quota_error(stderr_text, None)
        metrics = q8._failed_metrics(f"EXIT_{proc.returncode}", "failed", when_utc, started)
        metrics["engine_version"] = spec.engine_version
        return metrics, quota_hit, False

    try:
        data = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        quota_hit = q8.detect_quota_error(stderr_text, None)
        metrics = q8._failed_metrics("INVALID_JSON", "failed", when_utc, started)
        metrics["engine_version"] = spec.engine_version
        return metrics, quota_hit, False

    quota_hit = q8.detect_quota_error(stderr_text, data)
    checked = checked_live_review(
        data,
        base=base,
        head=head,
        target=target,
        config_sha256=config_sha256,
        policy_ref=policy_ref,
        expected_engine=spec.engine_version,
        when_utc=when_utc,
    )
    checked["latency_ms"] = round(1000 * (time.monotonic() - started))
    raw_out.parent.mkdir(parents=True, exist_ok=True)
    raw_out.write_bytes(proc.stdout)
    return checked, quota_hit, True


def _version_matches(version_output: str, expected: str) -> bool:
    return bool(
        re.search(
            rf"(?:^|\s)sych\s+{re.escape(expected)}(?:\+[0-9a-f]+)?(?:\s|$)",
            version_output.strip(),
        )
    )


def _resolve_binaries(
    sych_030_bin: str | None,
    sych_050_bin: str | None,
    verify_050_archive: Path | None,
    needed_arms: tuple[str, ...],
) -> dict[str, str]:
    bins: dict[str, str] = {}
    need_030 = any(ARM_SPECS[a].binary_kind == "0.3.0" for a in needed_arms)
    need_050 = any(ARM_SPECS[a].binary_kind == "0.5.0" for a in needed_arms)
    if need_030:
        resolved = sych_030_bin or shutil.which("sych")
        require(resolved is not None and Path(resolved).is_file(), "sych 0.3.0 binary required")
        assert resolved is not None
        out = subprocess.check_output([resolved, "--version"], text=True).strip()
        require(_version_matches(out, "0.3.0"), f"expected sych 0.3.0, got {out!r}")
        bins["0.3.0"] = resolved
    if need_050:
        resolved = sych_050_bin or os.environ.get("SYCH_050_BIN")
        require(
            resolved is not None and Path(resolved).is_file(),
            "sych 0.5.0 binary required (pass --sych-050-bin or SYCH_050_BIN)",
        )
        assert resolved is not None
        out = subprocess.check_output([resolved, "--version"], text=True).strip()
        require(_version_matches(out, "0.5.0"), f"expected sych 0.5.0, got {out!r}")
        if verify_050_archive is not None:
            q5.verify_archive_digest(verify_050_archive, q5.SYCH_050_LINUX_X86_64_SHA256)
            q5.verify_binary_matches_archive(verify_050_archive, Path(resolved))
        bins["0.5.0"] = resolved
    return bins


def build_blind_bundle(
    runs: list[dict[str, Any]],
    raw_dir: Path,
    cases_by_id: dict[str, dict[str, Any]],
    seed: int = 214,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Strip arm, binary version, effort, policy, and rule IDs; shuffle under opaque blind_ids."""
    packet, key_map = q8.build_blind_bundle(runs, raw_dir, cases_by_id, seed=seed)
    # Also redact any incidental Sych engine version token (0.3.0 / 0.5.0) from prose fields
    for item in packet["items"]:
        for finding in item["findings"]:
            for key in ("title", "explanation", "consequence", "suggested_action"):
                val = finding.get(key)
                if isinstance(val, str):
                    finding[key] = VERSION_LEAK_RE.sub("[ENGINE]", val)
            if isinstance(finding.get("triggering_conditions"), list):
                finding["triggering_conditions"] = [
                    VERSION_LEAK_RE.sub("[ENGINE]", c) if isinstance(c, str) else c
                    for c in finding["triggering_conditions"]
                ]
    return packet, key_map


def evaluate_gates(summary: dict[str, Any], baseline_arm: str, candidate_arm: str) -> dict[str, Any]:
    """Check Q8/Q10 rollout gates comparing candidate_arm against baseline_arm."""
    if baseline_arm not in summary or candidate_arm not in summary:
        return {"comparable": False, "passed": False, "reasons": ["missing arm in summary"]}
    base = summary[baseline_arm]
    cand = summary[candidate_arm]
    checks: dict[str, dict[str, Any]] = {}

    # Gate 1: Preserve baseline true positives for required invariants (VOID-08, VOID-10)
    # and check overall fault detections.
    req_rules = ("VOID-08", "VOID-10")
    req_regressed = []
    for r in req_rules:
        b_det = (base.get("by_rule") or {}).get(r, {}).get("detected", 0)
        c_det = (cand.get("by_rule") or {}).get(r, {}).get("detected", 0)
        if c_det < b_det:
            req_regressed.append(f"{r}: {b_det}->{c_det}")
    checks["preserve_required_invariants"] = {
        "pass": len(req_regressed) == 0,
        "regressed": req_regressed,
    }

    # Gate 2: Zero new confirmed HIGH/CRITICAL FP on controls
    checks["no_new_high_fp_controls"] = {
        "pass": cand["high_fp_controls"] <= base["high_fp_controls"],
        "baseline": base["high_fp_controls"],
        "candidate": cand["high_fp_controls"],
    }

    # Gate 3: No increase in incomplete-review rate (PARTIAL/NONE)
    base_n = base.get("n_reviews") or 0
    cand_n = cand.get("n_reviews") or 0
    if base_n > 0 and cand_n > 0:
        base_rate = base["partial_or_none_reviews"] / base_n
        cand_rate = cand["partial_or_none_reviews"] / cand_n
        incomplete_pass = cand_rate <= base_rate
        incomplete_improved = cand_rate < base_rate
    else:
        base_rate = None
        cand_rate = None
        incomplete_pass = cand["partial_or_none_reviews"] <= base["partial_or_none_reviews"]
        incomplete_improved = cand["partial_or_none_reviews"] < base["partial_or_none_reviews"]
    checks["no_incomplete_rate_increase"] = {
        "pass": incomplete_pass,
        "baseline": base["partial_or_none_reviews"],
        "candidate": cand["partial_or_none_reviews"],
        "baseline_rate": round(base_rate, 4) if base_rate is not None else None,
        "candidate_rate": round(cand_rate, 4) if cand_rate is not None else None,
    }

    # Gate 4: Zero failures/timeouts regression
    cand_err = cand["timeouts"] + cand["failures"]
    base_err = base["timeouts"] + base["failures"]
    checks["no_reliability_regression"] = {
        "pass": cand_err <= base_err,
        "baseline_errors": base_err,
        "candidate_errors": cand_err,
    }

    # Gate 5: Useful additional detection OR lower cost at equivalent/better quality
    better_or_equal_det = cand["detected_faults"] >= base["detected_faults"]
    useful_gain = (
        cand["detected_faults"] > base["detected_faults"]
        or (
            cand["detected_faults"] == base["detected_faults"]
            and (
                cand["actionable_findings"] > base["actionable_findings"]
                or incomplete_improved
                or cand["unknown_obligations"] < base["unknown_obligations"]
                or cand["modeled_usd"] < base["modeled_usd"]
            )
        )
    )
    checks["useful_improvement_or_lower_cost"] = {
        "pass": better_or_equal_det and useful_gain,
        "baseline_detected": base["detected_faults"],
        "candidate_detected": cand["detected_faults"],
        "baseline_actionable": base["actionable_findings"],
        "candidate_actionable": cand["actionable_findings"],
        "baseline_usd": round(base["modeled_usd"], 4),
        "candidate_usd": round(cand["modeled_usd"], 4),
    }

    # Gate 6: Monthly projection stays well within $200/month ceiling (and Go $100 reference)
    checks["within_monthly_ceiling"] = {
        "pass": cand["projected_monthly_usd_244"] <= 200.0,
        "projected_monthly_usd_244": round(cand["projected_monthly_usd_244"], 2),
        "ceiling_usd": 200.0,
    }

    passed = all(c["pass"] for c in checks.values())
    return {
        "comparable": True,
        "baseline": baseline_arm,
        "candidate": candidate_arm,
        "passed": passed,
        "checks": checks,
    }


def cmd_preregister(
    sych_030_bin: str | None,
    sych_050_bin: str | None,
    verify_050_archive: Path | None,
    check_catalog: bool,
) -> int:
    bins = _resolve_binaries(sych_030_bin, sych_050_bin, verify_050_archive, ARMS)
    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        env = ev.scratch_env(tmp)
        base, _ = ev.snapshot(tmp, env)
        policy_ref, policy_tree = build_q9_policy_commit(tmp / "repo", env)
        arms_info = {}
        for arm in ARMS:
            spec = ARM_SPECS[arm]
            _, scratch_cfg_sha = load_arm_config(spec, env)
            arms_info[arm] = {
                "engine_version": spec.engine_version,
                "binary_sha256": digest(Path(bins[spec.binary_kind]).read_bytes()),
                "original_config_sha256": spec.expected_original_config_sha256,
                "scratch_config_sha256": scratch_cfg_sha,
                "requested_effort": spec.requested_effort,
                "policy_ref": policy_ref,
                "policy_tree": policy_tree,
            }
    payload: dict[str, Any] = {
        "source": ev.BASE,
        "base": base,
        "policy_rev": Q10_POLICY_REV,
        "policy_ref": policy_ref,
        "policy_tree": policy_tree,
        "corpus_sha256": digest(ev.PAIRS.read_bytes()),
        "arms": arms_info,
    }
    if check_catalog:
        payload["catalog"] = q5.verify_deepseek_catalog(q5.fetch_catalog())
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def cmd_run(
    *,
    out_dir: Path,
    case_ids: list[str],
    arms: tuple[str, ...],
    max_usd: float,
    workers: int,
    sych_030_bin: str | None,
    sych_050_bin: str | None,
    verify_050_archive: Path | None,
    skip_catalog: bool = False,
) -> int:
    require(bool(os.environ.get("SYCH_OPENCODE_GO_KEY")), "SYCH_OPENCODE_GO_KEY unset")
    require(workers >= 1, "workers must be >= 1")
    bins = _resolve_binaries(sych_030_bin, sych_050_bin, verify_050_archive, arms)
    catalog_info = None if skip_catalog else q5.verify_deepseek_catalog(q5.fetch_catalog())

    all_cases = {c["id"]: c for c in ev.load_cases()}
    selected_cases = []
    for cid in case_ids:
        require(cid in all_cases, f"unknown case id: {cid}")
        selected_cases.append(all_cases[cid])

    out_dir.mkdir(parents=True, exist_ok=True)
    runs_path = out_dir / "runs.jsonl"
    existing = q8.load_existing_runs(runs_path)
    max_micro_usd = round(max_usd * budget.MILLION)
    spent_micro_usd = sum(
        int((r.get("metrics") or {}).get("usage", {}).get("modeled_micro_usd") or 0)
        for r in existing.values()
    )

    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        seed = tmp / "seed"
        seed.mkdir()
        env = ev.scratch_env(tmp)
        base, _ = ev.snapshot(seed, env)
        policy_ref, policy_tree = build_q9_policy_commit(seed / "repo", env)
        arm_configs: dict[str, tuple[bytes, str]] = {}
        for arm in arms:
            arm_configs[arm] = load_arm_config(ARM_SPECS[arm], env)

        # Precompute head SHAs deterministically in the seed repo for skip detection
        schedule_raw = q8.interleave_schedule(selected_cases, arms)
        total = len(schedule_raw)

        manifest = {
            "started_utc": datetime.now(UTC).isoformat(),
            "source": ev.BASE,
            "base": base,
            "policy_rev": Q10_POLICY_REV,
            "policy_ref": policy_ref,
            "policy_tree": policy_tree,
            "corpus_sha256": digest(ev.PAIRS.read_bytes()),
            "cases": case_ids,
            "workers": workers,
            "arms": {
                arm: {
                    "engine_version": ARM_SPECS[arm].engine_version,
                    "binary_sha256": digest(Path(bins[ARM_SPECS[arm].binary_kind]).read_bytes()),
                    "original_config_sha256": ARM_SPECS[arm].expected_original_config_sha256,
                    "scratch_config_sha256": arm_configs[arm][1],
                    "requested_effort": ARM_SPECS[arm].requested_effort,
                }
                for arm in arms
            },
            "max_usd": max_usd,
            "catalog": catalog_info,
        }
        (out_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )

        # Build work items with exact heads so we can skip already-completed runs cleanly
        head_cache: dict[tuple[str, str], tuple[str, dict[str, Any], str]] = {}
        for case in selected_cases:
            for variant in ("fault", "control"):
                with tempfile.TemporaryDirectory(dir=tmp) as folder:
                    w = Path(folder)
                    shutil.copytree(seed / "repo", w / "repo")
                    repo = w / "repo"
                    p = repo / case["path"]
                    new_source, target = ev.change(case, p.read_text(), variant)
                    p.write_text(new_source)
                    git(repo, "add", "--", case["path"], env=env)
                    tree = git(repo, "write-tree", env=env).decode().strip()
                    head = (
                        git(repo, "commit-tree", tree, "-p", base, "-m", "Change", env=env)
                        .decode()
                        .strip()
                    )
                    head_cache[(case["id"], variant)] = (head, target, new_source)

        lock = threading.Lock()
        state: dict[str, Any] = {
            "spent_micro_usd": spent_micro_usd,
            "in_flight_reserve": 0,
            "consecutive_anomalies": 0,
            "abort_code": 0,
            "abort_reason": None,
        }

        pending_tasks: list[tuple[int, dict[str, Any], str, str, str, dict[str, Any], str]] = []
        for idx, (case, variant, arm) in enumerate(schedule_raw, start=1):
            head, target, new_source = head_cache[(case["id"], variant)]
            if (arm, head) in existing:
                print(
                    f"[{idx}/{total}] SKIP {case['id']} {variant:7s} {arm:15s} ({head[:10]})",
                    flush=True,
                )
                continue
            pending_tasks.append((idx, case, variant, arm, head, target, new_source))

        def execute_one(
            item: tuple[int, dict[str, Any], str, str, str, dict[str, Any], str]
        ) -> None:
            idx, case, variant, arm, head, target, new_source = item
            spec = ARM_SPECS[arm]
            with lock:
                if state["abort_code"] != 0:
                    return
                if (
                    state["spent_micro_usd"]
                    + state["in_flight_reserve"]
                    + COST_RESERVE_MICRO_USD
                    > max_micro_usd
                ):
                    state["abort_code"] = 2
                    state["abort_reason"] = (
                        f"budget cap reached (${state['spent_micro_usd'] / budget.MILLION:.4f} "
                        f"+ reserve > ${max_usd:.2f})"
                    )
                    return
                state["in_flight_reserve"] += COST_RESERVE_MICRO_USD

            cfg_bytes, cfg_sha = arm_configs[arm]
            raw_name = f"{arm}__{case['id']}__{variant}__{head[:10]}.json"
            raw_path = out_dir / "raw" / raw_name
            print(
                f"[{idx}/{total}] RUN  {case['id']} {variant:7s} {arm:15s} ({head[:10]}) ...",
                flush=True,
            )

            settled = False
            try:
                with tempfile.TemporaryDirectory(dir=tmp) as folder:
                    work = Path(folder)
                    shutil.copytree(seed / "repo", work / "repo")
                    (work / "config.yaml").write_bytes(cfg_bytes)
                    repo = work / "repo"
                    p = repo / case["path"]
                    p.write_text(new_source)
                    git(repo, "add", "--", case["path"], env=env)
                    tree = git(repo, "write-tree", env=env).decode().strip()
                    actual_head = (
                        git(repo, "commit-tree", tree, "-p", base, "-m", "Change", env=env)
                        .decode()
                        .strip()
                    )
                    require(actual_head == head, "head mismatch in worker")
                    git(repo, "update-ref", "HEAD", head, env=env)

                    metrics, quota_hit, wrote_raw = run_live_review(
                        sych_bin=bins[spec.binary_kind],
                        spec=spec,
                        work=work,
                        env=env,
                        base=base,
                        head=head,
                        target=target,
                        config_sha256=cfg_sha,
                        policy_ref=policy_ref,
                        raw_out=raw_path,
                    )

                row = {
                    "index": idx,
                    "id": case["id"],
                    "rule": case["rule"],
                    "split": case["split"],
                    "variant": variant,
                    "arm": arm,
                    "engine_version": spec.engine_version,
                    "requested_effort": spec.requested_effort,
                    "policy_ref": policy_ref,
                    "policy_tree": policy_tree,
                    "head": head,
                    "target": target,
                    "raw_file": raw_name if wrote_raw else None,
                    "metrics": metrics,
                }
                # Atomically release in_flight_reserve and record actual spend under the same lock
                # so concurrent workers can never slip past max_micro_usd between release and settle.
                with lock:
                    state["in_flight_reserve"] -= COST_RESERVE_MICRO_USD
                    settled = True
                    with runs_path.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(row) + "\n")
                    existing[(arm, head)] = row
                    state["spent_micro_usd"] += metrics["usage"]["modeled_micro_usd"]
                    u = metrics["usage"]
                    print(
                        f"[{idx}/{total}] DONE {case['id']} {variant:7s} {arm:15s} -> "
                        f"{metrics['execution_outcome']} cov={metrics['coverage']} "
                        f"findings={metrics['open_findings_count']} "
                        f"attempts={u['model_attempts']} out={u['output_tokens']} "
                        f"(reas={u['reasoning_tokens']}) "
                        f"cost=${u['modeled_micro_usd'] / budget.MILLION:.4f} "
                        f"total=${state['spent_micro_usd'] / budget.MILLION:.4f} "
                        f"({metrics['latency_ms'] / 1000:.1f}s)",
                        flush=True,
                    )
                    if quota_hit and state["abort_code"] == 0:
                        state["abort_code"] = 3
                        state["abort_reason"] = f"quota/auth signal detected: {quota_hit}"
                    elif q8._is_anomalous(metrics):
                        state["consecutive_anomalies"] += 1
                        if (
                            state["consecutive_anomalies"] > MAX_CONSECUTIVE_ANOMALIES
                            and state["abort_code"] == 0
                        ):
                            state["abort_code"] = 4
                            state["abort_reason"] = (
                                "too many consecutive failures or unknown-usage runs"
                            )
                    else:
                        state["consecutive_anomalies"] = 0
            finally:
                if not settled:
                    with lock:
                        state["in_flight_reserve"] -= COST_RESERVE_MICRO_USD

        if workers == 1:
            for item in pending_tasks:
                execute_one(item)
                if state["abort_code"] != 0:
                    break
        else:
            # Rolling worker pool: keep up to `workers` reviews in flight without wave barriers,
            # while stopping new submissions immediately on budget/quota/anomaly abort.
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                pending_iter = iter(pending_tasks)
                in_flight: set[concurrent.futures.Future[None]] = set()
                while True:
                    with lock:
                        aborted = state["abort_code"] != 0
                    while not aborted and len(in_flight) < workers:
                        try:
                            nxt = next(pending_iter)
                        except StopIteration:
                            break
                        in_flight.add(pool.submit(execute_one, nxt))
                    if not in_flight:
                        break
                    done, in_flight = concurrent.futures.wait(
                        in_flight, return_when=concurrent.futures.FIRST_COMPLETED
                    )
                    for fut in done:
                        fut.result()

        if state["abort_code"] != 0:
            print(f"ABORT: {state['abort_reason']}", flush=True)
            return int(state["abort_code"])
    return 0


def cmd_blind(out_dir: Path, seed: int, split: str | None) -> int:
    runs = [
        json.loads(line)
        for line in (out_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if split:
        runs = [r for r in runs if r["split"] == split]
    cases_by_id = {c["id"]: c for c in ev.load_cases()}
    packet, key_map = build_blind_bundle(runs, out_dir / "raw", cases_by_id, seed=seed)
    suffix = f"_{split}" if split else ""
    packet_path = out_dir / f"blind_packet{suffix}.json"
    keymap_path = out_dir / f"key_map{suffix}.json"
    packet_path.write_text(json.dumps(packet, indent=2, ensure_ascii=False), encoding="utf-8")
    keymap_path.write_text(json.dumps(key_map, indent=2, sort_keys=True), encoding="utf-8")
    total_findings = sum(len(item["findings"]) for item in packet["items"])
    print(
        f"Wrote {len(packet['items'])} blinded reviews ({total_findings} open findings) "
        f"to {packet_path}"
    )
    return 0


def cmd_score(out_dir: Path, labels_file: Path, split: str | None) -> int:
    runs = [
        json.loads(line)
        for line in (out_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    suffix = f"_{split}" if split else ""
    if split:
        runs = [r for r in runs if r["split"] == split]
    key_map = json.loads((out_dir / f"key_map{suffix}.json").read_text(encoding="utf-8"))
    blind_labels = json.loads(labels_file.read_text(encoding="utf-8"))
    result = q8.aggregate_scores(runs, key_map, blind_labels)

    labels_dir = out_dir / f"arm_labels{suffix}"
    labels_dir.mkdir(exist_ok=True)
    for arm, items in result["per_arm_labels"].items():
        lines = [json.dumps(item, sort_keys=True) for item in items]
        (labels_dir / f"{arm}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    gates = {
        "binary_upgrade_030_to_050": evaluate_gates(
            result["summary"], "sych030_default", "sych050_default"
        ),
        "effort_default_to_max_on_050": evaluate_gates(
            result["summary"], "sych050_default", "sych050_max"
        ),
        "end_to_end_030_to_050_max": evaluate_gates(
            result["summary"], "sych030_default", "sych050_max"
        ),
    }
    output = {"summary": result["summary"], "gates": gates}
    (out_dir / f"summary{suffix}.json").write_text(
        json.dumps(output, indent=2, sort_keys=True), encoding="utf-8"
    )
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preregister", help="Print pinned Q10 hashes and verify catalog")
    p_pre.add_argument("--sych-030-bin")
    p_pre.add_argument("--sych-050-bin")
    p_pre.add_argument("--verify-050-archive", type=Path)
    p_pre.add_argument("--no-catalog", action="store_true")

    p_run = sub.add_parser("run", help="Run interleaved Q10 live reviews with budget guard")
    p_run.add_argument("--out-dir", type=Path, required=True)
    p_run.add_argument("--cases", default=",".join(PILOT_CASES))
    p_run.add_argument("--arms", default=",".join(ARMS))
    p_run.add_argument("--max-usd", type=float, default=10.0)
    p_run.add_argument("--workers", type=int, default=1)
    p_run.add_argument("--sych-030-bin")
    p_run.add_argument("--sych-050-bin")
    p_run.add_argument("--verify-050-archive", type=Path)
    p_run.add_argument("--no-catalog", action="store_true")

    p_blind = sub.add_parser("blind", help="Create shuffled blinded adjudication bundle")
    p_blind.add_argument("--out-dir", type=Path, required=True)
    p_blind.add_argument("--seed", type=int, default=214)
    p_blind.add_argument("--split", choices=("development", "holdout"))

    p_score = sub.add_parser("score", help="Unblind labels, score arms, and evaluate gates")
    p_score.add_argument("--out-dir", type=Path, required=True)
    p_score.add_argument("--labels", type=Path, required=True)
    p_score.add_argument("--split", choices=("development", "holdout"))

    args = parser.parse_args()
    if args.cmd == "preregister":
        return cmd_preregister(
            args.sych_030_bin,
            args.sych_050_bin,
            args.verify_050_archive,
            not args.no_catalog,
        )
    if args.cmd == "run":
        case_ids = [c.strip() for c in args.cases.split(",") if c.strip()]
        arms = tuple(a.strip() for a in args.arms.split(",") if a.strip())
        for arm in arms:
            require(arm in ARMS, f"unknown arm: {arm}")
        return cmd_run(
            out_dir=args.out_dir,
            case_ids=case_ids,
            arms=arms,
            max_usd=args.max_usd,
            workers=args.workers,
            sych_030_bin=args.sych_030_bin,
            sych_050_bin=args.sych_050_bin,
            verify_050_archive=args.verify_050_archive,
            skip_catalog=args.no_catalog,
        )
    if args.cmd == "blind":
        return cmd_blind(args.out_dir, args.seed, args.split)
    return cmd_score(args.out_dir, args.labels, args.split)


if __name__ == "__main__":
    raise SystemExit(main())
