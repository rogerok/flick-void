"""Q8 live paired evaluation harness, blinder, and sanitized scorer.

See tests/sych-eval/q8.md for the pre-registered protocol. Keeps raw review
outputs strictly in a caller-specified private scratch directory outside Git.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import sych_budget as budget
import sych_eval as ev
from sych_eval import digest, git, require

CATALOG_URL = "https://opencode.ai/inference/go/v1/models"
EXPECTED_MODEL_ID = "deepseek-v4.1-flash"
EXPECTED_CANONICAL_ID = "deepseek/deepseek-v4.1-flash-1214"
EXPECTED_RELEASE_DATE = "2026-12-14"
EXPECTED_ADAPTER = "cheap_go:deepseek-v4.1-flash"
EXPECTED_PRICES = (0.15, 0.003, 0.6)
LIVE_REVIEW_TIMEOUT_SECONDS = 960
COST_RESERVE_MICRO_USD = 350_000
MAX_CONSECUTIVE_ANOMALIES = 2
ARMS = ("baseline", "q3", "q3-q4")
PILOT_CASES = ("N1", "R1", "T1", "P1")
QUOTA_ERROR_RE = re.compile(
    r"(quota_exhausted|rate_limited|insufficient_quota|too many requests"
    r"|invalid api key|unauthorized|\b(?:http|status)[ =:]+(?:401|403|429)\b)",
    re.IGNORECASE,
)
UNRESOLVED_QUOTA_RE = re.compile(
    r"(quota_exhausted|rate_limited|insufficient_quota|too many requests"
    r"|invalid api key|\b(?:http|status)[ =:]+(?:401|403|429)\b)",
    re.IGNORECASE,
)
CANDIDATE_RULE_RE = re.compile(r"\bVOID-(?:0[8-9]|1[0-5])\b")


def fetch_catalog(url: str = CATALOG_URL) -> list[dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "flick-void-q8/1"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    items = data.get("data", data) if isinstance(data, dict) else data
    require(isinstance(items, list), "unexpected catalog shape")
    return items


def verify_catalog(items: list[dict]) -> dict:
    """Abort on alias, release date, or base price drift before live calls."""
    matches = [
        m for m in items if isinstance(m, dict) and m.get("id") == EXPECTED_MODEL_ID
    ]
    require(len(matches) == 1, f"missing or ambiguous model {EXPECTED_MODEL_ID}")
    entry = matches[0]
    require(
        entry.get("canonical_id") == EXPECTED_CANONICAL_ID,
        f"alias drift: expected {EXPECTED_CANONICAL_ID}, got {entry.get('canonical_id')}",
    )
    require(
        entry.get("release_date") == EXPECTED_RELEASE_DATE,
        f"release drift: expected {EXPECTED_RELEASE_DATE}, got {entry.get('release_date')}",
    )
    text_cost = (entry.get("cost") or {}).get("text") or {}
    prices = (
        (text_cost.get("input") or {}).get("price"),
        ((text_cost.get("input") or {}).get("cache") or {}).get("read"),
        (text_cost.get("output") or {}).get("price"),
    )
    require(
        prices == EXPECTED_PRICES,
        f"price drift: expected {EXPECTED_PRICES}, got {prices}",
    )
    return {
        "id": entry["id"],
        "canonical_id": entry["canonical_id"],
        "release_date": entry["release_date"],
        "prices": list(prices),
        "zdr": (entry.get("go") or {}).get("zdr"),
        "training": (entry.get("go") or {}).get("training"),
    }


def interleave_schedule(
    cases: list[dict], arms: tuple[str, ...] = ARMS
) -> list[tuple[dict, str, str]]:
    """Build a deterministic rotated (case, variant, arm) schedule."""
    heads: list[tuple[dict, str]] = []
    for case in cases:
        for variant in ("fault", "control"):
            heads.append((case, variant))
    schedule: list[tuple[dict, str, str]] = []
    for idx, (case, variant) in enumerate(heads):
        shift = idx % len(arms)
        rotated = arms[shift:] + arms[:shift]
        for arm in rotated:
            schedule.append((case, variant, arm))
    return schedule


def map_coverage(raw_coverage: str | None) -> str:
    if raw_coverage == "COMPLETE_FOR_SCOPE":
        return "FULL"
    if raw_coverage == "PARTIAL":
        return "PARTIAL"
    return "NONE"


def pick_anchor(finding: dict, target: dict) -> tuple[str, int, int]:
    """Select the primary HEAD anchor, preferring overlap with target lines."""
    anchors = [a for a in (finding.get("anchors") or []) if isinstance(a, dict)]
    valid = [
        a
        for a in anchors
        if isinstance(a.get("path"), str)
        and isinstance(a.get("start_line"), int)
        and isinstance(a.get("end_line"), int)
        and a["start_line"] >= 1
        and a["end_line"] >= a["start_line"]
    ]
    if not valid:
        return target["path"], 1, 1

    head_same = [
        a for a in valid if a.get("side") == "HEAD" and a["path"] == target["path"]
    ]
    overlapping = [
        a
        for a in head_same
        if a["start_line"] <= target["end"] and a["end_line"] >= target["start"]
    ]
    chosen = (
        overlapping[0] if overlapping else (head_same[0] if head_same else valid[0])
    )
    if (
        chosen["path"] == target["path"]
        and chosen["start_line"] <= target["end"]
        and chosen["end_line"] >= target["start"]
    ):
        line = max(chosen["start_line"], target["start"])
    else:
        line = chosen["start_line"]
    return chosen["path"], line, chosen["end_line"]


def extract_gaps(data: dict, coverage: str) -> list[str]:
    result = data["review_result"]
    diff = data["diff_manifest"]
    gaps: set[str] = set()
    if coverage != "FULL":
        gaps.add("partial")
    obligations = result.get("obligations") or []
    if any(
        o.get("required") and o.get("status") == "UNKNOWN"
        for o in obligations
        if isinstance(o, dict)
    ):
        gaps.add("unknown")
    if (
        result.get("excluded_or_unreviewed")
        or diff.get("omissions")
        or (result.get("scope_manifest") or {}).get("excluded")
    ):
        gaps.add("omitted")
    packets = data.get("context_packets") or []
    if any(p.get("gaps") or p.get("excluded") for p in packets if isinstance(p, dict)):
        gaps.add("truncated")
    outcome = result.get("execution_outcome")
    questions = " ".join(
        str(q) for q in (result.get("unresolved_questions") or [])
    ).lower()
    if outcome in ("LIMIT_REACHED", "RETRIES_EXHAUSTED") and (
        "timeout" in questions or "deadline" in questions
    ):
        gaps.add("timeout")
    return sorted(gaps)


def checked_live_review(
    data: dict,
    base: str,
    head: str,
    target: dict,
    config: str,
    policy_ref: str,
    when_utc: datetime,
) -> dict:
    """Verify live provenance (no silent fallback) and extract sanitized metrics."""
    result = data["review_result"]
    policy = data["policy"]
    require(
        policy["source"]["kind"] == "trusted_ref"
        and policy["source"]["commit"] == "sha1:" + policy_ref,
        "wrong policy ref",
    )
    layers = data["policy_review"]["provenance"]
    require(
        any(
            x["layer"] == "server" and x["sha256"] == "sha256:" + config for x in layers
        ),
        "wrong config",
    )
    prov = result["provenance"]
    require(prov["engine_version"] == ev.ENGINE, "unrecognized engine")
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
    (file,) = diff["files"]
    require(
        file["new"]["path"] == target["path"] and not file["generated"],
        "unexpected review path",
    )
    require(
        any(
            h["new_lines"]
            and h["new_start"] <= target["end"]
            and h["new_start"] + h["new_lines"] > target["start"]
            for h in file["hunks"]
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

    coverage = map_coverage(result.get("coverage"))
    gaps = extract_gaps(data, coverage)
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
    # Clamp subtotals conservatively if provider omits separate subtotal consistency
    cached_clamped = min(max(cached, 0), inp)
    reasoning_clamped = min(max(reasoning, 0), out)
    factor = budget.multiplier(budget.DEEPSEEK, when_utc)
    modeled_micro_usd = (
        budget.cost(budget.DEEPSEEK, inp, cached_clamped, out, reasoning_clamped)
        * factor
    )
    cost_obj = usage.get("cost") or {}
    open_findings = [
        f
        for f in (result.get("findings") or [])
        if isinstance(f, dict) and f.get("lifecycle", "OPEN") == "OPEN"
    ]
    return {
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
            "reference_estimate_micro_usd": int(cost_obj.get("reference_estimate", 0)),
            "rate_factor": factor,
            "modeled_micro_usd": modeled_micro_usd,
        },
        "unresolved_questions_count": len(result.get("unresolved_questions") or []),
    }


def detect_quota_error(stderr_text: str, data: dict | None) -> str | None:
    match = QUOTA_ERROR_RE.search(stderr_text)
    if match:
        return f"stderr matched {match.group(1)}"
    if data is not None:
        qs = " ".join(
            str(q)
            for q in (data.get("review_result", {}).get("unresolved_questions") or [])
        )
        qmatch = UNRESOLVED_QUOTA_RE.search(qs)
        if qmatch:
            return f"unresolved_questions matched {qmatch.group(1)}"
    return None


def _failed_metrics(
    outcome: str, gap: str, when_utc: datetime, started: float
) -> dict:
    return {
        "execution_outcome": outcome,
        "coverage": "NONE",
        "gaps": [gap],
        "usage": {
            "model_attempts": 0,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "unknown_usage_attempts": 1,
            "unknown_cost_attempts": 1,
            "reference_estimate_micro_usd": 0,
            "rate_factor": budget.multiplier(budget.DEEPSEEK, when_utc),
            "modeled_micro_usd": 0,
        },
        "open_findings_count": 0,
        "applicable_obligations": [],
        "unknown_obligations": [],
        "violated_obligations": [],
        "satisfied_obligations": [],
        "latency_ms": round(1000 * (time.monotonic() - started)),
    }


def _is_anomalous(metrics: dict) -> bool:
    u = metrics["usage"]
    return (
        metrics["coverage"] == "NONE"
        or u["unknown_cost_attempts"] > 0
        or u["unknown_usage_attempts"] > 0
    )


def run_live_review(
    sych: str,
    work: Path,
    env: dict[str, str],
    base: str,
    head: str,
    target: dict,
    config: str,
    policy_ref: str,
    raw_out: Path,
    timeout: int = LIVE_REVIEW_TIMEOUT_SECONDS,
) -> tuple[dict, str | None, bool]:
    """Execute one isolated live Sych review and persist raw JSON outside Git."""
    started = time.monotonic()
    when_utc = datetime.now(UTC)
    raw_out.unlink(missing_ok=True)
    db_url = f"sqlite://{work}/sych.db"
    run_env = {
        **env,
        "SYCH_DATABASE_URL": db_url,
        "SYCH_OPENCODE_GO_KEY": os.environ["SYCH_OPENCODE_GO_KEY"],
    }
    subprocess.run(
        [sych, "db", "migrate", "--config", "../config.yaml"],
        cwd=work / "repo",
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        timeout=30,
    )
    try:
        proc = subprocess.run(
            [
                sych,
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
    except subprocess.TimeoutExpired:
        return _failed_metrics("TIMEOUT", "timeout", when_utc, started), None, False

    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        quota_hit = detect_quota_error(stderr_text, None)
        return (
            _failed_metrics(f"EXIT_{proc.returncode}", "failed", when_utc, started),
            quota_hit,
            False,
        )

    try:
        data = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        quota_hit = detect_quota_error(stderr_text, None)
        return (
            _failed_metrics("INVALID_JSON", "failed", when_utc, started),
            quota_hit,
            False,
        )

    quota_hit = detect_quota_error(stderr_text, data)
    checked = checked_live_review(
        data, base, head, target, config, policy_ref, when_utc
    )
    checked["latency_ms"] = round(1000 * (time.monotonic() - started))
    raw_out.parent.mkdir(parents=True, exist_ok=True)
    raw_out.write_bytes(proc.stdout)
    return checked, quota_hit, True


def load_existing_runs(runs_path: Path) -> dict[tuple[str, str], dict]:
    existing: dict[tuple[str, str], dict] = {}
    if not runs_path.is_file():
        return existing
    for line in runs_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        existing[(row["arm"], row["head"])] = row
    return existing


def cmd_preregister(check_catalog: bool) -> int:
    sych = shutil.which("sych")
    require(sych is not None, "sych 0.3.0 required")
    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        env = ev.scratch_env(tmp)
        base, cfg = ev.snapshot(tmp, env)
        arms_info = {}
        for arm in ARMS:
            ref, tree = ev.candidate_policy(tmp / "repo", env, arm)
            arms_info[arm] = {"policy_ref": ref, "policy_tree": tree}
    payload = {
        "source": ev.BASE,
        "base": base,
        "corpus_sha256": digest(ev.PAIRS.read_bytes()),
        "original_config_sha256": ev.CONFIG,
        "scratch_config_sha256": cfg,
        "engine": ev.ENGINE,
        "sych_binary_sha256": digest(Path(sych).read_bytes()),
        "arms": arms_info,
    }
    if check_catalog:
        payload["catalog"] = verify_catalog(fetch_catalog())
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def cmd_run(
    out_dir: Path,
    case_ids: list[str],
    arms: tuple[str, ...],
    max_usd: float,
    skip_catalog: bool = False,
) -> int:
    require(bool(os.environ.get("SYCH_OPENCODE_GO_KEY")), "SYCH_OPENCODE_GO_KEY unset")
    sych = shutil.which("sych")
    require(sych is not None, "sych 0.3.0 required")
    if not skip_catalog:
        catalog_info = verify_catalog(fetch_catalog())
    else:
        catalog_info = None

    all_cases = {c["id"]: c for c in ev.load_cases()}
    selected_cases = []
    for cid in case_ids:
        require(cid in all_cases, f"unknown case id: {cid}")
        selected_cases.append(all_cases[cid])

    out_dir.mkdir(parents=True, exist_ok=True)
    runs_path = out_dir / "runs.jsonl"
    existing = load_existing_runs(runs_path)
    max_micro_usd = round(max_usd * budget.MILLION)
    spent_micro_usd = sum(
        r["metrics"]["usage"]["modeled_micro_usd"] for r in existing.values()
    )
    consecutive_anomalies = 0

    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        seed = tmp / "seed"
        seed.mkdir()
        env = ev.scratch_env(tmp)
        base, config = ev.snapshot(seed, env)
        policy_refs: dict[str, tuple[str, str]] = {}
        for arm in arms:
            policy_refs[arm] = ev.candidate_policy(seed / "repo", env, arm)

        manifest_path = out_dir / "manifest.json"
        manifest = {
            "started_utc": datetime.now(UTC).isoformat(),
            "source": ev.BASE,
            "base": base,
            "corpus_sha256": digest(ev.PAIRS.read_bytes()),
            "original_config_sha256": ev.CONFIG,
            "scratch_config_sha256": config,
            "engine": ev.ENGINE,
            "sych_binary_sha256": digest(Path(sych).read_bytes()),
            "cases": case_ids,
            "arms": {
                arm: {"policy_ref": ref, "policy_tree": tree}
                for arm, (ref, tree) in policy_refs.items()
            },
            "max_usd": max_usd,
            "catalog": catalog_info,
        }
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        schedule = interleave_schedule(selected_cases, arms)
        total = len(schedule)
        for idx, (case, variant, arm) in enumerate(schedule, start=1):
            with tempfile.TemporaryDirectory(dir=tmp) as folder:
                work = Path(folder)
                shutil.copytree(seed, work, dirs_exist_ok=True)
                repo = work / "repo"
                path = repo / case["path"]
                source, target = ev.change(case, path.read_text(), variant)
                path.write_text(source)
                git(repo, "add", "--", case["path"], env=env)
                tree = git(repo, "write-tree", env=env).decode().strip()
                head = (
                    git(repo, "commit-tree", tree, "-p", base, "-m", "Change", env=env)
                    .decode()
                    .strip()
                )
                git(repo, "update-ref", "HEAD", head, env=env)

                if (arm, head) in existing:
                    if _is_anomalous(existing[(arm, head)]["metrics"]):
                        consecutive_anomalies += 1
                    else:
                        consecutive_anomalies = 0
                    print(
                        f"[{idx}/{total}] SKIP {case['id']} {variant} {arm} ({head[:10]})"
                    )
                    continue

                if spent_micro_usd + COST_RESERVE_MICRO_USD > max_micro_usd:
                    print(
                        f"ABORT: budget cap reached "
                        f"(${spent_micro_usd / budget.MILLION:.4f} + reserve > ${max_usd:.2f})"
                    )
                    return 2

                policy_ref, policy_tree = policy_refs[arm]
                raw_name = f"{arm}__{case['id']}__{variant}__{head[:10]}.json"
                raw_path = out_dir / "raw" / raw_name
                print(
                    f"[{idx}/{total}] RUN  {case['id']} {variant:7s} {arm:8s} ({head[:10]}) ...",
                    flush=True,
                )
                metrics, quota_hit, wrote_raw = run_live_review(
                    sych, work, env, base, head, target, config, policy_ref, raw_path
                )
                row = {
                    "index": idx,
                    "id": case["id"],
                    "rule": case["rule"],
                    "split": case["split"],
                    "variant": variant,
                    "arm": arm,
                    "policy_ref": policy_ref,
                    "policy_tree": policy_tree,
                    "head": head,
                    "target": target,
                    "raw_file": raw_name if wrote_raw else None,
                    "metrics": metrics,
                }
                with runs_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
                existing[(arm, head)] = row

                spent_micro_usd += metrics["usage"]["modeled_micro_usd"]
                u = metrics["usage"]
                print(
                    f"         -> {metrics['execution_outcome']} cov={metrics['coverage']} "
                    f"findings={metrics['open_findings_count']} "
                    f"attempts={u['model_attempts']} out={u['output_tokens']} "
                    f"cost=${u['modeled_micro_usd'] / budget.MILLION:.4f} "
                    f"total=${spent_micro_usd / budget.MILLION:.4f} "
                    f"({metrics['latency_ms'] / 1000:.1f}s)",
                    flush=True,
                )
                if quota_hit:
                    print(f"ABORT: quota/auth signal detected: {quota_hit}")
                    return 3
                if _is_anomalous(metrics):
                    consecutive_anomalies += 1
                    if consecutive_anomalies > MAX_CONSECUTIVE_ANOMALIES:
                        print("ABORT: too many consecutive failures or unknown-usage runs")
                        return 4
                else:
                    consecutive_anomalies = 0
    return 0


def build_blind_bundle(
    runs: list[dict], raw_dir: Path, cases_by_id: dict[str, dict], seed: int = 212
) -> tuple[dict, dict]:
    """Strip arm, policy, rule_id, and obligations; shuffle under opaque blind_ids."""
    rng = random.Random(seed)
    items = []
    key_map = {}

    order = list(runs)
    rng.shuffle(order)

    for idx, row in enumerate(order, start=1):
        blind_id = f"B{idx:03d}"
        case = cases_by_id[row["id"]]
        findings_clean = []
        raw_file = row.get("raw_file")
        expected_findings = row["metrics"].get("open_findings_count", 0)
        if raw_file:
            raw_path = raw_dir / raw_file
            require(raw_path.is_file(), f"missing raw review file: {raw_file}")
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
            raw_findings = [
                f
                for f in (raw.get("review_result", {}).get("findings") or [])
                if isinstance(f, dict) and f.get("lifecycle", "OPEN") == "OPEN"
            ]
            for fidx, f in enumerate(raw_findings, start=1):
                path, line, end_line = pick_anchor(f, row["target"])
                def redact(val: object) -> str | None:
                    return (
                        CANDIDATE_RULE_RE.sub("[RULE]", val)
                        if isinstance(val, str)
                        else None
                    )

                raw_tc = f.get("triggering_conditions") or []
                tc = [
                    r
                    for item in raw_tc
                    if (r := redact(item)) is not None
                ]
                findings_clean.append(
                    {
                        "fid": f"{blind_id}-F{fidx:02d}",
                        "path": path,
                        "line": line,
                        "end_line": end_line,
                        "category": f.get("category"),
                        "severity": f.get("severity"),
                        "title": redact(f.get("title")),
                        "explanation": redact(f.get("explanation")),
                        "triggering_conditions": tc,
                        "consequence": redact(f.get("consequence")),
                        "suggested_action": redact(f.get("suggested_action")),
                    }
                )
        require(
            len(findings_clean) == expected_findings,
            f"findings count mismatch for {row['arm']}/{row['head']}: "
            f"expected {expected_findings}, got {len(findings_clean)}",
        )
        items.append(
            {
                "blind_id": blind_id,
                "case_id": row["id"],
                "path": case["path"],
                "target": row["target"],
                "rubric": {
                    "context": case["context"],
                    "failure": case["failure"],
                    "expected": case["expected"],
                    "equivalent": case["equivalent"],
                    "control_rationale": case["rationale"],
                },
                "changed_snippet": case[row["variant"]],
                "original_snippet": case["old"],
                "findings": findings_clean,
            }
        )
        key_map[blind_id] = {
            "arm": row["arm"],
            "case_id": row["id"],
            "rule": row["rule"],
            "split": row["split"],
            "variant": row["variant"],
            "head": row["head"],
            "target": row["target"],
            "coverage": row["metrics"]["coverage"],
            "gaps": row["metrics"]["gaps"],
            "finding_meta": {
                f["fid"]: {
                    "path": f["path"],
                    "line": f["line"],
                    "severity": f["severity"],
                    "category": f["category"],
                }
                for f in findings_clean
            },
        }

    packet = {
        "schema_version": 1,
        "instructions": (
            "Judge each finding independently against the case rubric and changed snippet. "
            "Set verdict='claim' for claims about the pair's changed behavior "
            "(fault or false alarm), 'valid_extra' for independent substantiated issues "
            "in surrounding code, or 'pending' if unresolved. Set mechanism=true iff "
            "the finding explains the exact failure mechanism; consequence=true iff it "
            "explains the failure consequence (both false for unrelated or invalid claims)."
        ),
        "items": items,
    }
    return packet, key_map


def cmd_blind(out_dir: Path, seed: int) -> int:
    runs_path = out_dir / "runs.jsonl"
    runs = [
        json.loads(line)
        for line in runs_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    cases_by_id = {c["id"]: c for c in ev.load_cases()}
    packet, key_map = build_blind_bundle(runs, out_dir / "raw", cases_by_id, seed=seed)
    (out_dir / "blind_packet.json").write_text(
        json.dumps(packet, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (out_dir / "key_map.json").write_text(
        json.dumps(key_map, indent=2, sort_keys=True), encoding="utf-8"
    )
    total_findings = sum(len(item["findings"]) for item in packet["items"])
    print(
        f"Wrote {len(packet['items'])} blinded reviews ({total_findings} open findings) "
        f"to {out_dir / 'blind_packet.json'}"
    )
    return 0


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, min(len(ordered), int((len(ordered) * p + 99) // 100)))
    return ordered[rank - 1]


def aggregate_scores(
    runs: list[dict], key_map: dict[str, dict], blind_labels: dict[str, list[dict]]
) -> dict:
    """Unblind labels, run Q2 ev.score(), and compute full Q8 metrics per arm/rule."""
    by_arm_head = {(r["arm"], r["head"]): r for r in runs}
    per_arm_labels: dict[str, list[dict]] = {}
    arm_rows: dict[str, list[dict]] = {}

    for blind_id, meta in key_map.items():
        arm = meta["arm"]
        head = meta["head"]
        run = by_arm_head[(arm, head)]
        judged = blind_labels.get(blind_id, [])
        expected_fids = set(meta["finding_meta"])
        judged_fids = {j["fid"] for j in judged}
        require(
            judged_fids == expected_fids,
            f"label mismatch for {blind_id}: missing/extra {expected_fids ^ judged_fids}",
        )
        scored_findings = []
        high_fp_control = 0
        any_claim_control = 0
        actionable = 0
        for j in judged:
            fmeta = meta["finding_meta"][j["fid"]]
            scored_findings.append(
                {
                    "path": fmeta["path"],
                    "line": fmeta["line"],
                    "mechanism": j["mechanism"],
                    "consequence": j["consequence"],
                    "verdict": j["verdict"],
                }
            )
            if j["verdict"] == "claim":
                if meta["variant"] == "control":
                    any_claim_control += 1
                    if fmeta["severity"] in ("HIGH", "CRITICAL"):
                        high_fp_control += 1
                elif j["mechanism"] and j["consequence"]:
                    actionable += 1
            elif j["verdict"] == "valid_extra":
                actionable += 1

        report = {
            "coverage": meta["coverage"],
            "gaps": meta["gaps"],
            "findings": scored_findings,
        }
        q2_result = ev.score(meta["target"], meta["variant"], report)
        per_arm_labels.setdefault(arm, []).append({"head": head, **report})
        arm_rows.setdefault(arm, []).append(
            {
                "arm": arm,
                "id": meta["case_id"],
                "rule": meta["rule"],
                "split": meta["split"],
                "variant": meta["variant"],
                "head": head,
                "coverage": meta["coverage"],
                "q2": q2_result,
                "any_claim_control": any_claim_control,
                "high_fp_control": high_fp_control,
                "actionable": actionable,
                "open_findings": len(scored_findings),
                "metrics": run["metrics"],
            }
        )

    summary: dict[str, dict] = {}
    for arm, rows in sorted(arm_rows.items()):
        faults = [r for r in rows if r["variant"] == "fault"]
        controls = [r for r in rows if r["variant"] == "control"]
        outcomes = Counter(r["q2"]["outcome"] for r in rows)
        detected_faults = sum(r["q2"]["matches"] for r in faults)
        missed_faults = len(faults) - detected_faults
        false_alarm_controls = sum(1 for r in controls if r["any_claim_control"] > 0)
        high_fp_controls = sum(1 for r in controls if r["high_fp_control"] > 0)
        clean_controls = len(controls) - false_alarm_controls
        duplicates = sum(r["q2"]["duplicates"] for r in rows)
        extras = sum(r["q2"]["extras"] for r in rows)
        pending = sum(r["q2"]["pending"] for r in rows)
        total_claims = sum(
            sum(1 for f in lbl["findings"] if f["verdict"] == "claim")
            for lbl in per_arm_labels[arm]
        )
        unique_claims = total_claims - duplicates
        tp_unique = detected_faults
        precision = (tp_unique / unique_claims) if unique_claims else None

        app_obs = sum(len(r["metrics"]["applicable_obligations"]) for r in rows)
        unk_obs = sum(len(r["metrics"]["unknown_obligations"]) for r in rows)
        partial_reviews = sum(1 for r in rows if r["coverage"] != "FULL")
        timeouts = sum(1 for r in rows if "timeout" in r["metrics"]["gaps"])
        truncations = sum(1 for r in rows if "truncated" in r["metrics"]["gaps"])
        failures = sum(1 for r in rows if "failed" in r["metrics"]["gaps"])

        latencies = [r["metrics"]["latency_ms"] for r in rows]
        attempts = [r["metrics"]["usage"]["model_attempts"] for r in rows]
        inputs = sum(r["metrics"]["usage"]["input_tokens"] for r in rows)
        cached = sum(r["metrics"]["usage"]["cached_input_tokens"] for r in rows)
        outputs = sum(r["metrics"]["usage"]["output_tokens"] for r in rows)
        reasoning = sum(r["metrics"]["usage"]["reasoning_tokens"] for r in rows)
        modeled_micro = sum(r["metrics"]["usage"]["modeled_micro_usd"] for r in rows)
        avg_micro = modeled_micro / len(rows) if rows else 0.0
        monthly_usd = avg_micro * budget.TYPICAL_MONTHLY_RUNS / budget.MILLION

        by_rule: dict[str, dict] = {}
        for r in rows:
            entry = by_rule.setdefault(
                r["rule"],
                {
                    "faults": 0,
                    "detected": 0,
                    "controls": 0,
                    "false_alarms": 0,
                    "high_fp_controls": 0,
                    "partial": 0,
                    "duplicates": 0,
                    "extras": 0,
                },
            )
            if r["variant"] == "fault":
                entry["faults"] += 1
                entry["detected"] += r["q2"]["matches"]
            else:
                entry["controls"] += 1
                entry["false_alarms"] += int(r["any_claim_control"] > 0)
                entry["high_fp_controls"] += int(r["high_fp_control"] > 0)
            entry["partial"] += int(r["coverage"] != "FULL")
            entry["duplicates"] += r["q2"]["duplicates"]
            entry["extras"] += r["q2"]["extras"]

        summary[arm] = {
            "n_reviews": len(rows),
            "n_faults": len(faults),
            "n_controls": len(controls),
            "q2_outcomes": dict(outcomes),
            "detected_faults": detected_faults,
            "missed_faults": missed_faults,
            "false_alarm_controls": false_alarm_controls,
            "high_fp_controls": high_fp_controls,
            "clean_controls": clean_controls,
            "unique_claims": unique_claims,
            "precision_unique_claims": precision,
            "actionable_findings": sum(r["actionable"] for r in rows),
            "duplicates": duplicates,
            "valid_extra": extras,
            "pending": pending,
            "unknown_obligations": unk_obs,
            "applicable_obligations": app_obs,
            "partial_or_none_reviews": partial_reviews,
            "timeouts": timeouts,
            "truncations": truncations,
            "failures": failures,
            "latency_ms_p50": round(statistics.median(latencies)) if latencies else None,
            "latency_ms_p95": round(percentile(latencies, 95)) if latencies else None,
            "attempts_total": sum(attempts),
            "attempts_p50": statistics.median(attempts) if attempts else None,
            "input_tokens": inputs,
            "cached_input_tokens": cached,
            "output_tokens": outputs,
            "reasoning_tokens": reasoning,
            "modeled_usd": modeled_micro / budget.MILLION,
            "projected_monthly_usd_244": monthly_usd,
            "projected_go_month_pct": monthly_usd / budget.DEEPSEEK.go,
            "by_rule": by_rule,
            "cases": [
                {
                    "id": r["id"],
                    "rule": r["rule"],
                    "variant": r["variant"],
                    "coverage": r["coverage"],
                    "q2_outcome": r["q2"]["outcome"],
                    "match": r["q2"]["matches"],
                    "false_alarm": int(r["any_claim_control"] > 0),
                    "high_fp": int(r["high_fp_control"] > 0),
                    "duplicates": r["q2"]["duplicates"],
                    "extras": r["q2"]["extras"],
                    "unknown_obs": r["metrics"]["unknown_obligations"],
                    "latency_ms": r["metrics"]["latency_ms"],
                    "usd": r["metrics"]["usage"]["modeled_micro_usd"] / budget.MILLION,
                }
                for r in sorted(rows, key=lambda x: (x["id"], x["variant"]))
            ],
        }
    return {"summary": summary, "per_arm_labels": per_arm_labels}


def cmd_score(out_dir: Path, labels_file: Path) -> int:
    runs = [
        json.loads(line)
        for line in (out_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    key_map = json.loads((out_dir / "key_map.json").read_text(encoding="utf-8"))
    blind_labels = json.loads(labels_file.read_text(encoding="utf-8"))
    result = aggregate_scores(runs, key_map, blind_labels)

    labels_dir = out_dir / "arm_labels"
    labels_dir.mkdir(exist_ok=True)
    for arm, items in result["per_arm_labels"].items():
        lines = [json.dumps(item, sort_keys=True) for item in items]
        (labels_dir / f"{arm}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    (out_dir / "summary.json").write_text(
        json.dumps(result["summary"], indent=2, sort_keys=True), encoding="utf-8"
    )
    print(json.dumps(result["summary"], indent=2, sort_keys=True))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preregister", help="Print pinned hashes and verify catalog")
    p_pre.add_argument("--no-catalog", action="store_true")

    p_run = sub.add_parser("run", help="Run interleaved live reviews with budget guard")
    p_run.add_argument("--out-dir", type=Path, required=True)
    p_run.add_argument("--cases", default=",".join(PILOT_CASES))
    p_run.add_argument("--arms", default=",".join(ARMS))
    p_run.add_argument("--max-usd", type=float, default=6.0)
    p_run.add_argument("--no-catalog", action="store_true")

    p_blind = sub.add_parser("blind", help="Create shuffled blinded adjudication bundle")
    p_blind.add_argument("--out-dir", type=Path, required=True)
    p_blind.add_argument("--seed", type=int, default=212)

    p_score = sub.add_parser("score", help="Unblind adjudicated labels and score arms")
    p_score.add_argument("--out-dir", type=Path, required=True)
    p_score.add_argument("--labels", type=Path, required=True)

    args = parser.parse_args()
    if args.cmd == "preregister":
        return cmd_preregister(not args.no_catalog)
    if args.cmd == "run":
        case_ids = [c.strip() for c in args.cases.split(",") if c.strip()]
        arms = tuple(a.strip() for a in args.arms.split(",") if a.strip())
        for arm in arms:
            require(arm in ARMS, f"unknown arm: {arm}")
        return cmd_run(args.out_dir, case_ids, arms, args.max_usd, args.no_catalog)
    if args.cmd == "blind":
        return cmd_blind(args.out_dir, args.seed)
    return cmd_score(args.out_dir, args.labels)


if __name__ == "__main__":
    raise SystemExit(main())
