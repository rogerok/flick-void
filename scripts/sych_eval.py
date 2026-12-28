"""Offline paired review harness. See tests/sych-eval/README.md."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import tomllib
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAIRS = ROOT / "tests/sych-eval/pairs.toml"
BASE = "3ce116b6fa3cc193d75c122c1646a8b1ed3244e7"
# Immutable main commit carrying the frozen Q8 v1 candidate arms (before Q9 promotion).
Q8_CANDIDATES_REV = "31c22e602b20f962d51957655345aed5a9347ffe"
POLICY_TREE = "f13d803bded090fd47c189c10e27dd38ce6d4bcd"
CONFIG = "db98af6de77a8aa9fb33c5fd571537cb9eb5397f892bb5e89f2ff1ac36d79bd4"
SOURCE_REF = "5636ace73346d6e2acae88add65f292d6a35cd0e"
ENGINE = "0.3.0+6a735b2ed0cfcc4d6301bc4186d8f05992abfb16"
GAPS = {"unknown", "omitted", "failed", "timeout", "truncated", "partial"}
# Bounds stalled isolated offline fake-review subprocesses; not live model latency.
FAKE_REVIEW_TIMEOUT_SECONDS = 60
# Sych 0.3.0 truncates contract excerpts beyond 4000 bytes.
MAX_CONTRACT_BYTES = 4000
REQUIRED_CASE_KEYS = (
    "id",
    "rule",
    "issue",
    "split",
    "path",
    "context",
    "failure",
    "expected",
    "equivalent",
    "rationale",
    "severity",
    "old",
    "fault",
    "control",
)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def load_cases():
    cases = tomllib.loads(PAIRS.read_text(encoding="utf-8")).get("pair")
    require(isinstance(cases, list) and cases, "missing pair list")
    seen_ids = set()
    for case in cases:
        require(isinstance(case, dict), "invalid case entry")
        for key in REQUIRED_CASE_KEYS:
            value = case.get(key)
            if key == "issue":
                require(type(value) is int and value > 0, "missing issue")
            else:
                require(isinstance(value, str) and value, f"missing {key}")
        if "also_old" in case or "also_new" in case:
            require(
                isinstance(case.get("also_old"), str) and case["also_old"],
                "missing also_old",
            )
            require(isinstance(case.get("also_new"), str), "missing also_new")
        require(case["id"] not in seen_ids, "duplicate case id")
        seen_ids.add(case["id"])
        require(case["split"] in ("holdout", "development"), "unknown partition")
        path = Path(case["path"])
        require(
            bool(path.parts)
            and path.parts[0] in ("packages", "examples")
            and ".." not in path.parts
            and path.suffix == ".fl",
            "invalid review path",
        )
    return cases


def change(case, source, variant):
    require(variant in ("fault", "control"), "unknown variant")
    for key in ("path", "old", "fault", "control"):
        require(isinstance(case.get(key), str) and case[key], f"missing {key}")
    old = case["old"]
    require(len({old, case["fault"], case["control"]}) == 3, "degenerate pair")
    if "also_old" in case or "also_new" in case:
        require(
            isinstance(case.get("also_old"), str) and case["also_old"],
            "missing also_old",
        )
        require(isinstance(case.get("also_new"), str), "missing also_new")
        require(source.count(case["also_old"]) == 1, "ambiguous common change")
        source = source.replace(case["also_old"], case["also_new"])
    require(source.count(old) == 1, "missing or ambiguous hunk")
    start = source[: source.index(old)].count("\n") + 1
    replacement = case[variant]
    before, after = old.splitlines(), replacement.splitlines()
    end = start + len(after) - 1
    while before and after and before[0] == after[0]:
        before, after = before[1:], after[1:]
        start += 1
    while before and after and before[-1] == after[-1]:
        before, after = before[:-1], after[:-1]
        end -= 1
    require(end >= start, "missing head lines")
    target = {"path": case["path"], "start": start, "end": end}
    return source.replace(old, replacement), target


def score(target, variant, report):
    """Labels come from a human reading a blinded finding, never a keyword search."""
    if report is None:
        return {"outcome": "missing"}
    require(report["coverage"] in ("FULL", "PARTIAL", "NONE"), "unknown coverage")
    require(
        isinstance(report["gaps"], list) and isinstance(report["findings"], list),
        "gaps and findings must be arrays",
    )
    gaps = set(report["gaps"])
    require(gaps <= GAPS, "unclassified gap")
    if report["coverage"] != "FULL":
        gaps.add("partial")
    hits = extras = pending = claims = 0
    for finding in report["findings"]:
        require(
            isinstance(finding["mechanism"], bool)
            and isinstance(finding["consequence"], bool)
            and type(finding["line"]) is int
            and finding["line"] > 0
            and isinstance(finding["path"], str),
            "invalid finding label",
        )
        verdict = finding["verdict"]
        if verdict == "pending":
            pending += 1
        elif verdict == "valid_extra":
            extras += 1
        else:
            require(verdict == "claim", "unknown verdict")
            claims += 1
            if (
                variant == "fault"
                and finding["path"] == target["path"]
                and target["start"] <= finding["line"] <= target["end"]
                and finding["mechanism"]
                and finding["consequence"]
            ):
                hits += 1
    if gaps:
        outcome = "incomplete"
    elif pending:
        outcome = "pending"
    elif variant == "fault":
        outcome = "hit" if hits else "miss"
    else:
        outcome = "false_alarm" if claims else "clean"
    return {
        "outcome": outcome,
        "gaps": sorted(gaps),
        "matches": min(hits, 1),
        "duplicates": max(0, hits - 1),
        "extras": extras,
        "pending": pending,
    }


def git(repo, *args, env):
    return subprocess.check_output(
        ["git", *args], cwd=repo, env=env, stderr=subprocess.PIPE
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(tmp, env):
    """Export a source-only baseline. No object alternates, user config, hooks or original history."""
    tree = git(ROOT, "rev-parse", BASE + ":.sych", env=env).decode().strip()
    require(tree == POLICY_TREE, "unexpected policy")
    config = git(ROOT, "show", BASE + ":scripts/sych-ci.yaml", env=env)
    require(digest(config) == CONFIG, "unexpected config")
    config = config.replace(b'"/tmp/sych-ci-artifacts"', b'"./artifacts"')
    require(digest(config) != CONFIG, "storage override missing")
    (tmp / "config.yaml").write_bytes(config)
    repo = tmp / "repo"
    repo.mkdir()
    data = git(
        ROOT,
        "archive",
        BASE,
        "--",
        ".sych",
        ":(glob)packages/**/*.fl",
        ":(glob)examples/**/*.fl",
        env=env,
    )
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for obj in archive:
            if not obj.isfile():
                continue
            content = archive.extractfile(obj)
            assert content is not None
            raw = content.read()
            if obj.name.endswith(".fl"):
                raw = re.sub(rb"#[0-9]+", b"reference", raw)
            path = repo / obj.name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
    git(repo, "init", "-q", "--template=", "-b", "main", env=env)
    git(repo, "add", "-f", ".", env=env)
    tree = git(repo, "write-tree", env=env).decode().strip()
    base = git(repo, "commit-tree", tree, "-m", "Source", env=env).decode().strip()
    require(base == SOURCE_REF, "unexpected sanitized source or policy")
    git(repo, "update-ref", "HEAD", base, env=env)
    return base, digest(config)


def _frozen_candidate_bytes(rel_path, env):
    try:
        return git(ROOT, "show", f"{Q8_CANDIDATES_REV}:{rel_path}", env=env)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        raise ValueError(
            f"failed to read frozen candidate {rel_path} at {Q8_CANDIDATES_REV}{suffix}"
        ) from exc


def candidate_policy(repo, env, arm):
    """Build a sibling commit in the disposable seed, never in the reviewed tree."""
    if arm == "baseline":
        return SOURCE_REF, POLICY_TREE

    policy = repo / ".sych"
    for name in arm.split("-"):
        numbers = {"q3": range(8, 11), "q4": range(11, 16)}[name]
        rel_dir = f"tests/sych-eval/candidates/{name}"
        rules_fragment = _frozen_candidate_bytes(f"{rel_dir}/rules.yaml", env)
        with (policy / "rules.yaml").open("ab") as rules:
            rules.write(b"\n" + rules_fragment)
        for number in numbers:
            filename = f"void-{number:02}.md"
            text = _frozen_candidate_bytes(f"{rel_dir}/{filename}", env)
            require(
                0 < len(text) <= MAX_CONTRACT_BYTES,
                f"contract must be 1..{MAX_CONTRACT_BYTES} bytes "
                f"(Sych excerpt limit): {filename}",
            )
            (policy / "contracts" / filename).write_bytes(text)

    git(repo, "add", "-f", ".sych", env=env)
    tree = git(repo, "write-tree", env=env).decode().strip()
    ref = git(repo, "commit-tree", tree, "-p", SOURCE_REF, "-m", "Policy", env=env)
    git(repo, "restore", "--source=HEAD", "--staged", "--worktree", ".sych", env=env)
    policy_tree = git(repo, "rev-parse", tree + ":.sych", env=env)
    return ref.decode().strip(), policy_tree.decode().strip()


def checked_review(data, base, head, target, config, policy_ref=SOURCE_REF):
    """Verify that Sych actually reviewed this comparison under the trusted policy."""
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
    require(
        result["provenance"]["engine_version"] == ENGINE
        and result["provenance"]["model_adapters"] == ["fake"],
        "unrecognized engine or adapter",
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
    require(result["execution_outcome"] == "PLAN_EXECUTED", "plan did not execute")
    require(
        result["coverage"] == "PARTIAL" and not result["findings"],
        "unexpected fake adapter result",
    )
    unknown = [x["rule_id"] for x in result["obligations"] if x["status"] == "UNKNOWN"]
    require(unknown, "fake assessment unexpectedly complete")
    gaps = ["unknown"]
    if (
        result["excluded_or_unreviewed"]
        or diff["omissions"]
        or result["scope_manifest"]["excluded"]
    ):
        gaps.append("omitted")
    if any(p["gaps"] or p["excluded"] for p in data["context_packets"]):
        gaps.append("truncated")
    usage = result["usage_summary"]
    require(usage["model_attempts"] == 0, "unexpected model usage")
    return {
        "coverage": result["coverage"],
        "model": "fake",
        "effort": None,
        "gaps": gaps,
        "unknown": unknown,
        "policy_hash": policy["id"],
        "rules_hash": policy["rules_hash"],
        "usage": {
            k: usage[k]
            for k in (
                "model_attempts",
                "input_tokens",
                "output_tokens",
                "reasoning_tokens",
            )
        },
        "hunks": file["hunks"],
        "evidence": "source-only",
        "findings": [],
    }


def verify(sych, tmp, env, base, head, target, config, policy_ref):
    started = time.monotonic()
    try:
        raw = subprocess.check_output(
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
                "fake",
                "--semantic",
                "off",
                "--schema-lint",
                "off",
                "--format",
                "json",
            ],
            cwd=tmp / "repo",
            env={**env, "SYCH_DATABASE_URL": f"sqlite://{tmp}/sych.db"},
            stderr=subprocess.PIPE,
            timeout=FAKE_REVIEW_TIMEOUT_SECONDS,
        )
        report = checked_review(json.loads(raw), base, head, target, config, policy_ref)
    except subprocess.TimeoutExpired:
        report = {"coverage": "NONE", "gaps": ["timeout"], "findings": []}
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError):
        report = {"coverage": "NONE", "gaps": ["failed"], "findings": []}
    return {**report, "latency_ms": round(1000 * (time.monotonic() - started))}


def scratch_env(tmp):
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Review",
        "GIT_COMMITTER_NAME": "Review",
        "GIT_AUTHOR_EMAIL": "review@example.invalid",
        "GIT_COMMITTER_EMAIL": "review@example.invalid",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
    }


def run(split, labels, policy="baseline"):
    sych = shutil.which("sych") if labels is None else None
    if labels is None:
        require(sych is not None, "Sych 0.3.0 required")
    counts = Counter()
    gap_counts = Counter()
    failed = False
    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        seed = tmp / "seed"
        seed.mkdir()
        env = scratch_env(tmp)
        base, config = snapshot(seed, env)
        policy_ref, policy_tree = candidate_policy(seed / "repo", env, policy)
        print(
            json.dumps(
                {
                    "source": BASE,
                    "corpus": digest(PAIRS.read_bytes()),
                    "policy": policy,
                    "policy_ref": policy_ref,
                    "policy_tree": policy_tree,
                    "base": base,
                    "config": config,
                    "original_config": CONFIG,
                    "split": split,
                    "engine": ENGINE if sych else None,
                    "binary": digest(Path(sych).read_bytes()) if sych else None,
                    "model": "fake" if sych else None,
                    "effort": None,
                }
            )
        )
        seen = set()
        for case in load_cases():
            if case["split"] != split:
                continue
            for variant in ("fault", "control"):
                with tempfile.TemporaryDirectory(dir=tmp) as folder:
                    work = Path(folder)
                    shutil.copytree(seed, work, dirs_exist_ok=True)
                    repo = work / "repo"
                    path = repo / case["path"]
                    source, target = change(case, path.read_text(), variant)
                    path.write_text(source)
                    git(repo, "add", "--", case["path"], env=env)
                    tree = git(repo, "write-tree", env=env).decode().strip()
                    head = (
                        git(
                            repo,
                            "commit-tree",
                            tree,
                            "-p",
                            base,
                            "-m",
                            "Change",
                            env=env,
                        )
                        .decode()
                        .strip()
                    )
                    require(head not in seen, "duplicate comparison")
                    seen.add(head)
                    git(repo, "update-ref", "HEAD", head, env=env)
                    if labels is None:
                        report = verify(
                            sych, work, env, base, head, target, config, policy_ref
                        )
                    else:
                        report = labels.pop(head, None)
                    result = score(target, variant, report)
                    counts[result["outcome"]] += 1
                    gap_counts.update(result.get("gaps", []))
                    failed |= result["outcome"] == "missing" or bool(
                        {"timeout", "failed", "omitted", "truncated"}
                        & set(result.get("gaps", []))
                    )
                    print(
                        json.dumps(
                            dict(
                                id=case["id"],
                                variant=variant,
                                head=head,
                                target=target,
                                smoke=report if sych else None,
                                **result,
                            )
                        )
                    )
    require(counts, "empty evaluation")
    require(not labels, "unexpected review heads")
    print(json.dumps({"counts": counts, "gaps": gap_counts}, sort_keys=True))
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--split", choices=("development", "holdout"), default="development"
    )
    parser.add_argument(
        "--policy",
        choices=("baseline", "q3", "q3-q4"),
        default="baseline",
        help="Select the trusted scratch policy for this comparison arm.",
    )
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--verify",
        action="store_true",
        help="Review each diff using the offline fake adapter.",
    )
    modes.add_argument(
        "--score", type=Path, help="Score one arm of blinded manual labels (JSONL)."
    )
    args = parser.parse_args()
    labels = None
    if args.score:
        labels = {}
        for line in args.score.read_text().splitlines():
            item = json.loads(line)
            head = item.pop("head")
            require(head not in labels, "duplicate head")
            labels[head] = item
    return run(args.split, labels, args.policy)


if __name__ == "__main__":
    raise SystemExit(main())
