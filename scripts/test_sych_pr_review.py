"""Unit tests for scripts/sych-pr-review.py (offline) and live Q9 .sych/ policy validation (requires `sych`)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PUBLISHER_PATH = ROOT / "scripts/sych-pr-review.py"


def _load_publisher():
    spec = importlib.util.spec_from_file_location("sych_pr_review", PUBLISHER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


pub = _load_publisher()


def _sample_pr_files():
    return [
        {
            "filename": "examples/conduit/server/src/Conduit/Server/Publishing.fl",
            "status": "modified",
            "patch": (
                "@@ -99,3 +99,6 @@\n"
                "   | Some id ->\n"
                "+    if id < (-9223372036854775807n - 1n) then\n"
                "+      ResourceMissing\n"
                "+    else\n"
                "       match Comments.find (Auth.reader ()) article_id id with\n"
                "@@ -140,2 +143,3 @@\n"
                " let helper x =\n"
                "+  x + 1\n"
                "   x\n"
            ),
        }
    ]


def _make_finding(
    fid: str,
    *,
    path: str = "examples/conduit/server/src/Conduit/Server/Publishing.fl",
    side: str = "HEAD",
    start_line: int = 100,
    end_line: int = 102,
    severity: str = "HIGH",
    category: str = "RULE_VIOLATION",
    rule_id: str | None = "VOID-08",
    title: str = "VOID-08 violated: Preserve numeric meaning across representation boundaries",
    explanation: str = "Changed numeric paths must preserve the contracted value.",
    triggering_conditions: list[str] | None = None,
    consequence: str = "Out-of-range value reaches SQL.",
    action: str = "Check upper bound before Comments.find.",
):
    return {
        "id": fid,
        "fingerprint": f"fp-{fid}",
        "lifecycle": "OPEN",
        "category": category,
        "severity": severity,
        "rule_id": rule_id,
        "title": title,
        "explanation": explanation,
        "triggering_conditions": triggering_conditions or [],
        "consequence": consequence,
        "suggested_action": action,
        "anchors": [
            {
                "side": side,
                "path": path,
                "start_line": start_line,
                "end_line": end_line,
            }
        ],
    }


def _make_report(
    findings=None,
    obligations=None,
    *,
    coverage="COMPLETE_FOR_SCOPE",
    rec=None,
    head="a" * 40,
    unresolved=None,
    excluded=None,
    policy=None,
):
    findings = findings or []
    obligations = obligations or []
    if rec is None:
        rec = "ATTENTION_REQUIRED" if findings else "NO_BLOCKING_FINDINGS_IN_SCOPE"
    report = {
        "snapshot": {"head": f"sha1:{head}", "target_ref": "main"},
        "review_result": {
            "language": "ru",
            "recommendation": rec,
            "coverage": coverage,
            "execution_outcome": "PLAN_EXECUTED",
            "run_id": "test-run-1",
            "findings": findings,
            "obligations": obligations,
            "unresolved_questions": list(unresolved or []),
            "excluded_or_unreviewed": list(excluded or []),
            "usage_summary": {"model_attempts": 3, "input_tokens": 1000, "output_tokens": 500},
            "provenance": {
                "engine_version": "0.3.0+6a735b2ed0cfcc4d6301bc4186d8f05992abfb16",
                "model_adapters": ["cheap_go:deepseek-v4.1-flash"],
            },
        },
    }
    if policy is not None:
        report["policy"] = policy
    return report


class FakeGitHubClient:
    """In-memory stub for GitHubClient verifying comment upsert, dedup, and head updates."""

    def __init__(self, pr_files, head_sha="a" * 40, issue_comments=None, inline_comments=None):
        self.pr_files = pr_files
        self.head_sha = head_sha
        self.issue_comments = list(issue_comments or [])
        self.inline_comments = list(inline_comments or [])
        self.requests: list[tuple[str, str, dict | None]] = []
        self._next_id = 100

    def current_login(self):
        return "github-actions[bot]"

    def get_json(self, path):
        return {"head": {"sha": self.head_sha}, "base": {"ref": "main"}}

    def get_paginated(self, path, max_pages=30):
        if path.endswith("/files"):
            return list(self.pr_files)
        if path.endswith("/issues/42/comments"):
            return list(self.issue_comments)
        if path.endswith("/pulls/42/comments"):
            return list(self.inline_comments)
        return []

    def request(self, method, path_or_url, payload=None):
        self.requests.append((method, path_or_url, payload))
        if method == "POST" and path_or_url.endswith("/pulls/42/reviews"):
            for c in (payload or {}).get("comments") or []:
                self.inline_comments.append({"body": c["body"], "path": c["path"], "line": c["line"]})
            return 200, {}, {"id": 1}
        if method == "POST" and path_or_url.endswith("/issues/42/comments"):
            self._next_id += 1
            rec = {"id": self._next_id, "user": {"login": "github-actions[bot]"}, "body": payload["body"]}
            self.issue_comments.append(rec)
            return 201, {}, rec
        if method == "PATCH" and "/issues/comments/" in path_or_url:
            cid = int(path_or_url.rsplit("/", 1)[1])
            for c in self.issue_comments:
                if c["id"] == cid:
                    c["body"] = payload["body"]
            return 200, {}, {"id": cid}
        return 200, {}, {}


class PublisherTests(unittest.TestCase):
    def test_triggering_conditions_rendered_in_inline_and_summary_only_and_neutralized(self):
        tc = [
            'При raw_id = "9223372036854775808"\n(см. @maintainers) <b>обойдёт</b> проверку.',
        ]
        f = _make_finding("1", triggering_conditions=tc)
        body = pub.format_inline_body(
            f,
            "ru",
            ("examples/conduit/server/src/Conduit/Server/Publishing.fl", "RIGHT", 100, 102),
        )
        self.assertIn("**Условия срабатывания:**", body)
        self.assertIn("9223372036854775808", body)
        self.assertIn("`@maintainers`", body)
        self.assertNotIn("<b>", body)
        self.assertNotIn("9223372036854775808\"\n(", body)

        # Out-of-diff / summary-only rendering also preserves triggering_conditions and policy footer.
        policy = {
            "source": {"kind": "trusted_ref", "commit": "sha1:" + "9" * 40},
            "rules_hash": "sha256:" + "8" * 64,
        }
        report = _make_report(findings=[f], policy=policy)["review_result"]
        summary = pub.render_summary(
            report,
            "a" * 40,
            "main",
            {"1": "в сводке (вне diff PR)"},
            set(),
            policy=policy,
        )
        self.assertIn("**Условия срабатывания:**", summary)
        self.assertIn("9223372036854775808", summary)
        self.assertIn("`@maintainers`", summary)
        self.assertIn(f"policy: `{'9' * 10}`", summary)
        self.assertIn(f"rules: `{'8' * 12}`", summary)

        # Multi-condition list renders as bullet points; single string is also accepted defensively.
        multi = _make_finding("2", triggering_conditions=["Condition A\nline2", "Condition B @team"])
        multi_body = pub.format_inline_body(
            multi,
            "en",
            ("examples/conduit/server/src/Conduit/Server/Publishing.fl", "RIGHT", 100, 102),
        )
        self.assertIn("**Triggering conditions:**\n- Condition A line2\n- Condition B `@team`", multi_body)
        single_str = _make_finding("3")
        single_str["triggering_conditions"] = "Scalar condition <tag>"
        self.assertEqual(pub.extract_triggering_conditions(single_str), ["Scalar condition &lt;tag&gt;"])

        # Non-string policy hashes and footer usage values must not crash or break code spans.
        malformed_policy = {
            "source": {"kind": "trusted_ref", "commit": 12345},
            "rules_hash": {"unexpected": True},
        }
        malformed_res = _make_report(findings=[f], policy=malformed_policy)["review_result"]
        malformed_res["usage_summary"] = {
            "model_attempts": "3`bad\n",
            "input_tokens": 1000,
            "output_tokens": 500,
        }
        safe_summary = pub.render_summary(
            malformed_res,
            "a" * 40,
            "main",
            {"1": "в сводке (вне diff PR)"},
            set(),
            policy=malformed_policy,
        )
        self.assertNotIn("policy:", safe_summary)
        self.assertNotIn("rules:", safe_summary)
        self.assertIn("attempts: `3bad`", safe_summary)

    def test_safe_changed_line_anchors_single_multi_cross_hunk_and_out_of_diff(self):
        by_new, by_old = pub.build_diff_index(_sample_pr_files())
        # Same-hunk multi-line anchor
        f_same = _make_finding("1", start_line=100, end_line=102)
        self.assertEqual(
            pub.resolve_anchor(f_same, by_new, by_old),
            ("examples/conduit/server/src/Conduit/Server/Publishing.fl", "RIGHT", 100, 102),
        )
        # Cross-hunk anchor falls back to end_line only
        f_cross = _make_finding("2", start_line=100, end_line=144)
        self.assertEqual(
            pub.resolve_anchor(f_cross, by_new, by_old),
            ("examples/conduit/server/src/Conduit/Server/Publishing.fl", "RIGHT", 144, 144),
        )
        # Out-of-diff line returns None
        f_outside = _make_finding("3", start_line=5, end_line=6)
        self.assertIsNone(pub.resolve_anchor(f_outside, by_new, by_old))

    def test_prioritizes_concrete_defects_over_suggestions_and_lower_severity(self):
        findings = [
            _make_finding("nit-1", category="NIT", severity="LOW", start_line=100, end_line=100, title="Style nit"),
            _make_finding("imp-1", category="IMPROVEMENT", severity="MEDIUM", start_line=100, end_line=100, title="Refactor idea"),
            _make_finding("med-1", category="DEFECT", severity="MEDIUM", start_line=100, end_line=100, title="Medium defect"),
            *[
                _make_finding(
                    f"high-{i}",
                    category="RULE_VIOLATION",
                    severity="HIGH",
                    start_line=100,
                    end_line=100,
                    title=f"High violation {i}",
                )
                for i in range(1, 9)
            ],
        ]
        fake_gh = FakeGitHubClient(_sample_pr_files(), head_sha="d" * 40)
        with tempfile.TemporaryDirectory() as scratch:
            report_path = Path(scratch) / "prio.json"
            report_path.write_text(json.dumps(_make_report(findings=findings, head="d" * 40)), encoding="utf-8")
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
            ):
                rc = pub.main(["42", "--repo", "rogerok/flick-void", "--from-json", str(report_path)])
            self.assertEqual(rc, 0)
            # All 8 inline slots go to HIGH RULE_VIOLATION; MEDIUM defect is capped to summary;
            # NIT/IMPROVEMENT go to collapsed details and never take inline slots.
            self.assertEqual(len(fake_gh.inline_comments), 8)
            for c in fake_gh.inline_comments:
                self.assertIn("P1 · HIGH", c["body"])
                self.assertNotIn("Style nit", c["body"])
                self.assertNotIn("Refactor idea", c["body"])
                self.assertNotIn("Medium defect", c["body"])
            summary = fake_gh.issue_comments[0]["body"]
            self.assertIn("Medium defect", summary)
            self.assertIn("в сводке (лимит 8 inline)", summary)
            self.assertIn("Улучшения и мелкие замечания (2)", summary)
            self.assertIn("Style nit", summary)
            self.assertIn("Refactor idea", summary)

    def test_max_inline_cap_dedup_repeated_sych_and_head_change(self):
        findings = [
            _make_finding(
                str(i),
                start_line=100,
                end_line=100,
                triggering_conditions=[f"counterexample-{i}"],
            )
            for i in range(1, 10)
        ]
        # Add an out-of-diff 10th finding
        findings.append(
            _make_finding(
                "10",
                start_line=1,
                end_line=1,
                triggering_conditions=["out-of-diff-counterexample"],
            )
        )
        fake_gh = FakeGitHubClient(_sample_pr_files(), head_sha="a" * 40)

        with tempfile.TemporaryDirectory() as scratch:
            report_path = Path(scratch) / "review.json"
            report_path.write_text(
                json.dumps(_make_report(findings=findings, head="a" * 40)),
                encoding="utf-8",
            )
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
            ):
                rc1 = pub.main(
                    ["42", "--repo", "rogerok/flick-void", "--from-json", str(report_path)]
                )
            self.assertEqual(rc1, 0)
            # Exactly 8 inline comments posted (9th capped, 10th out-of-diff -> both in summary).
            self.assertEqual(len(fake_gh.inline_comments), 8)
            self.assertEqual(len(fake_gh.issue_comments), 1)
            body1 = fake_gh.issue_comments[0]["body"]
            self.assertIn("a" * 10, body1)
            self.assertIn("counterexample-9", body1)
            self.assertIn("out-of-diff-counterexample", body1)
            self.assertIn("в сводке (лимит 8 inline)", body1)
            self.assertIn("в сводке (вне diff PR)", body1)

            # Second run (/sych rerun on same head): 0 duplicate inline comments, summary PATCHed.
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
            ):
                rc2 = pub.main(
                    ["42", "--repo", "rogerok/flick-void", "--from-json", str(report_path)]
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(len(fake_gh.issue_comments), 1)
            self.assertIn("inline (уже опубликован)", fake_gh.issue_comments[0]["body"])
            # Only finding #9 (previously capped, not yet posted) becomes inline now; total = 9.
            self.assertEqual(len(fake_gh.inline_comments), 9)

            # Third run on same head: all 9 in-diff findings already exist -> 0 new review POSTs.
            review_posts_before = sum(
                1 for m, p, _ in fake_gh.requests if m == "POST" and p.endswith("/pulls/42/reviews")
            )
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
            ):
                rc2b = pub.main(
                    ["42", "--repo", "rogerok/flick-void", "--from-json", str(report_path)]
                )
            self.assertEqual(rc2b, 0)
            self.assertEqual(len(fake_gh.inline_comments), 9)
            review_posts_after = sum(
                1 for m, p, _ in fake_gh.requests if m == "POST" and p.endswith("/pulls/42/reviews")
            )
            self.assertEqual(review_posts_after, review_posts_before)

            # Head change with one new finding updates summary header and keeps 1 summary comment.
            fake_gh.head_sha = "b" * 40
            new_finding = _make_finding("11", start_line=101, end_line=101, triggering_conditions=["new-head-tc"])
            report_path.write_text(
                json.dumps(_make_report(findings=[new_finding], head="b" * 40)),
                encoding="utf-8",
            )
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
            ):
                rc3 = pub.main(
                    ["42", "--repo", "rogerok/flick-void", "--from-json", str(report_path)]
                )
            self.assertEqual(rc3, 0)
            self.assertEqual(len(fake_gh.issue_comments), 1)
            self.assertIn("b" * 10, fake_gh.issue_comments[0]["body"])
            self.assertEqual(len(fake_gh.inline_comments), 10)
            self.assertIn("new-head-tc", fake_gh.inline_comments[-1]["body"])

    def test_no_findings_and_partial_unknown_obligations_dry_run(self):
        fake_gh = FakeGitHubClient(_sample_pr_files(), head_sha="c" * 40)
        with tempfile.TemporaryDirectory() as scratch:
            # 1) Clean no-findings run
            clean_path = Path(scratch) / "clean.json"
            clean_path.write_text(json.dumps(_make_report(findings=[], head="c" * 40)), encoding="utf-8")
            out = io.StringIO()
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
                redirect_stdout(out),
            ):
                rc = pub.main(
                    ["42", "--repo", "rogerok/flick-void", "--from-json", str(clean_path), "--dry-run"]
                )
            self.assertEqual(rc, 0)
            self.assertIn("Блокирующих проблем в проверенной области не найдено", out.getvalue())
            self.assertIn("Открытых дефектов и нарушений правил не найдено.", out.getvalue())
            self.assertIn("COMPLETE_FOR_SCOPE", out.getvalue())
            self.assertEqual(fake_gh.requests, [])

            # 2) Partial review with UNKNOWN VOID-08 obligation explicitly surfaced
            partial_path = Path(scratch) / "partial.json"
            obs = [
                {
                    "rule_id": "VOID-08",
                    "required": True,
                    "status": "UNKNOWN",
                    "reason_code": "NOT_ASSESSED",
                    "question": "Check numeric boundaries.",
                }
            ]
            partial_path.write_text(
                json.dumps(
                    _make_report(
                        findings=[],
                        obligations=obs,
                        coverage="PARTIAL",
                        rec="NEEDS_EVIDENCE",
                        head="c" * 40,
                        unresolved=["Missing CI evidence for compile-fail check"],
                        excluded=[{"path": "examples/conduit/server/src/Gen.fl", "reason_code": "GENERATED"}],
                        policy={
                            "source": {"kind": "trusted_ref", "commit": "sha1:" + "7" * 40},
                            "rules_hash": "sha256:" + "6" * 64,
                        },
                    )
                ),
                encoding="utf-8",
            )
            out2 = io.StringIO()
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
                redirect_stdout(out2),
            ):
                rc2 = pub.main(
                    ["42", "--repo", "rogerok/flick-void", "--from-json", str(partial_path), "--dry-run"]
                )
            self.assertEqual(rc2, 0)
            rendered = out2.getvalue()
            self.assertIn("PARTIAL", rendered)
            self.assertIn("VOID-08", rendered)
            self.assertIn("UNKNOWN", rendered)
            self.assertIn("Missing CI evidence for compile-fail check", rendered)
            self.assertIn("examples/conduit/server/src/Gen.fl", rendered)
            self.assertIn(f"policy: `{'7' * 10}`", rendered)
            self.assertIn(f"rules: `{'6' * 12}`", rendered)
            self.assertEqual(fake_gh.requests, [])

    EXPECTED_RULE_IDS = [
        "VOID-01",
        "VOID-02",
        "VOID-03",
        "VOID-04",
        "VOID-05",
        "VOID-06",
        "VOID-07",
        "VOID-08",
        "VOID-10",
    ]

    @staticmethod
    def _parse_repo_rules_yaml(text: str) -> list[dict[str, object]]:
        rules: list[dict[str, object]] = []
        current: dict[str, object] | None = None
        in_contract_refs = False
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            m_id = re.match(r"^  - id:\s*(\S+)\s*$", raw_line)
            if m_id:
                current = {"id": m_id.group(1).strip("\"'"), "contract_refs": []}
                rules.append(current)
                in_contract_refs = False
                continue
            if current is None:
                continue
            if in_contract_refs:
                m_item = re.match(r"^\s+-\s+(.+?)\s*$", raw_line)
                if m_item and len(raw_line) - len(raw_line.lstrip(" ")) >= 6:
                    refs = current["contract_refs"]
                    assert isinstance(refs, list)
                    refs.append(m_item.group(1).strip("\"'"))
                    continue
                in_contract_refs = False
            m_field = re.match(r"^    ([a-z_]+):\s*(.*)$", raw_line)
            if not m_field:
                continue
            key, val = m_field.group(1), m_field.group(2).strip()
            if key == "contract_refs":
                if val.startswith("[") and val.endswith("]"):
                    items = [x.strip().strip("\"'") for x in val[1:-1].split(",") if x.strip()]
                    current["contract_refs"] = items
                else:
                    in_contract_refs = True
            elif key in ("version", "kind", "required", "severity_on_violation"):
                current[key] = val.strip("\"'")
        return rules

    def test_repo_sych_policy_files_promote_only_void_08_and_void_10_and_retire_duplicates(self):
        rules = self._parse_repo_rules_yaml(
            (ROOT / ".sych/rules.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual([r["id"] for r in rules], self.EXPECTED_RULE_IDS)
        by_id = {r["id"]: r for r in rules}
        for rid, contract in (
            ("VOID-08", ".sych/contracts/void-08.md"),
            ("VOID-10", ".sych/contracts/void-10.md"),
        ):
            rule = by_id[rid]
            self.assertEqual(rule.get("version"), "1")
            self.assertEqual(rule.get("kind"), "invariant")
            self.assertEqual(rule.get("required"), "true")
            self.assertEqual(rule.get("severity_on_violation"), "high")
            self.assertIn(contract, rule["contract_refs"])
            self.assertTrue((ROOT / contract).is_file())
        self.assertFalse((ROOT / "tests/sych-eval/candidates/q3/void-08.md").exists())
        self.assertFalse((ROOT / "tests/sych-eval/candidates/q3/void-10.md").exists())
        q3_rules = (ROOT / "tests/sych-eval/candidates/q3/rules.yaml").read_text(encoding="utf-8")
        self.assertIn("id: VOID-09", q3_rules)
        self.assertNotIn("id: VOID-08", q3_rules)
        self.assertNotIn("id: VOID-10", q3_rules)
        # Q7 no-go: expected_reports stays off in active YAML config.
        for cfg_rel in (".sych/config.yaml", "scripts/sych-ci.yaml"):
            active_lines = [
                line.split("#", 1)[0]
                for line in (ROOT / cfg_rel).read_text(encoding="utf-8").splitlines()
            ]
            self.assertFalse(
                any(re.search(r"\bexpected_reports\s*:", line) for line in active_lines),
                f"{cfg_rel} must not enable expected_reports",
            )

    @unittest.skipUnless(
        shutil.which("sych") is not None or os.environ.get("VOID_REQUIRE_SYCH_BIN") == "1",
        "requires sych binary on PATH",
    )
    def test_live_sych_policy_promotes_only_void_08_and_void_10_and_retires_duplicates(self):
        raw = subprocess.check_output(
            ["sych", "config", "validate", "--config", "scripts/sych-ci.yaml", "--repo", "."],
            cwd=ROOT,
        )
        repo_cfg = json.loads(raw)["repository"]
        rule_ids = [r["id"] for r in repo_cfg["rules"]]
        self.assertEqual(rule_ids, self.EXPECTED_RULE_IDS)
        by_id = {r["id"]: r for r in repo_cfg["rules"]}
        for rid in ("VOID-08", "VOID-10"):
            rule = by_id[rid]
            self.assertEqual(rule["version"], 1)
            self.assertEqual(rule["kind"], "invariant")
            self.assertTrue(rule["required"])
            self.assertEqual(rule["severity_on_violation"], "high")
        self.assertIn(".sych/contracts/void-08.md", repo_cfg["contracts"])
        self.assertIn(".sych/contracts/void-10.md", repo_cfg["contracts"])
        # Q7 no-go: expected_reports stays off.
        ci_cfg = (repo_cfg.get("config") or {}).get("ci") or {}
        self.assertFalse(ci_cfg.get("expected_reports"))
        # Narrowed rule paths prevent compile-fail fixtures and test trees from
        # blowing Sych obligation packet budgets (CONTEXT_LIMIT).
        for rule in repo_cfg["rules"]:
            paths = (rule.get("applies_to") or {}).get("paths") or []
            self.assertTrue(paths, f"{rule['id']} must declare non-empty applies_to.paths")
            for pattern in paths:
                self.assertNotIn(
                    pattern,
                    {"**/*.fl", "**/flick.toml", "packages/**/flick.toml"},
                    f"{rule['id']} must not use overly broad glob {pattern!r}",
                )
                if pattern.endswith(".fl"):
                    self.assertIn(
                        "/src/",
                        pattern,
                        f"{rule['id']} .fl glob {pattern!r} must be scoped to src/ trees",
                    )
        ctx_cfg = (repo_cfg.get("config") or {}).get("context") or {}
        self.assertGreaterEqual(ctx_cfg.get("max_tokens_per_request", 0), 72000)
        nit_cfg = (repo_cfg.get("config") or {}).get("nitpicks") or {}
        self.assertFalse(nit_cfg.get("enabled", True))


class Q10CanaryAndGuardrailTests(unittest.TestCase):
    """Covers every Q10 (#214) canary & failure-mode scenario without live network calls."""

    def _run_with_failure(self, exc: Exception, *, dry_run: bool = False):
        fake_gh = FakeGitHubClient(_sample_pr_files(), head_sha="e" * 40)
        buf = io.StringIO()
        argv = ["42", "--repo", "rogerok/flick-void", "--config", str(ROOT / "scripts/sych-ci.yaml")]
        if dry_run:
            argv.append("--dry-run")
        with (
            patch.object(pub, "resolve_token", return_value="tok"),
            patch.object(pub, "GitHubClient", return_value=fake_gh),
            patch.object(pub, "run_sych_review", side_effect=exc),
            redirect_stdout(buf),
        ):
            rc = pub.main(argv)
        return rc, fake_gh, buf.getvalue()

    def test_unsupported_max_effort_posts_clear_russian_status_and_fails_closed(self):
        stop, msg = pub.classify_sych_failure(
            2, "Error: unknown variant `max`, expected one of `low`, `medium`, `high`"
        )
        self.assertEqual(stop, "UNSUPPORTED_MAX_EFFORT")
        rc, gh, _ = self._run_with_failure(
            pub.ReviewFailure(stop, msg, detail="unknown variant `max`", exit_code=2)
        )
        self.assertEqual(rc, 2)
        self.assertEqual(len(gh.issue_comments), 1)
        body = gh.issue_comments[0]["body"]
        self.assertIn("UNSUPPORTED_MAX_EFFORT", body)
        self.assertIn("UNAVAILABLE", body)
        self.assertIn("Скрытое понижение effort запрещено", body)

    def test_provider_error_and_secret_redaction(self):
        secret_stderr = (
            "HTTP 503 Service Unavailable Authorization: Bearer secret-bearer-999999 "
            "api_key=sk_live_abcdef123456 region not permitted"
        )
        stop, msg = pub.classify_sych_failure(3, secret_stderr)
        self.assertEqual(stop, "PROVIDER_ERROR")
        with patch.dict(os.environ, {"SYCH_OPENCODE_GO_KEY": "my-real-opencode-key-xyz"}):
            rc, gh, _ = self._run_with_failure(
                pub.ReviewFailure(
                    stop,
                    msg,
                    detail=secret_stderr + " my-real-opencode-key-xyz",
                    exit_code=3,
                )
            )
        self.assertEqual(rc, 3)
        body = gh.issue_comments[0]["body"]
        self.assertIn("PROVIDER_ERROR", body)
        self.assertNotIn("secret-bearer-999999", body)
        self.assertNotIn("sk_live_abcdef123456", body)
        self.assertNotIn("my-real-opencode-key-xyz", body)
        self.assertIn("[REDACTED]", body)

    def test_429_quota_exhausted_bounded_and_russian_status_dry_run_and_live(self):
        stop, msg = pub.classify_sych_failure(3, "HTTP 429 Too Many Requests: quota_exhausted")
        self.assertEqual(stop, "QUOTA_OR_RATE_LIMITED")
        rc_dry, gh_dry, out_dry = self._run_with_failure(
            pub.ReviewFailure(stop, msg, detail="HTTP 429", exit_code=3), dry_run=True
        )
        self.assertEqual(rc_dry, 3)
        self.assertEqual(gh_dry.requests, [])
        self.assertIn("QUOTA_OR_RATE_LIMITED", out_dry)
        self.assertIn("без авто-фолбэка", out_dry)

        rc_live, gh_live, _ = self._run_with_failure(
            pub.ReviewFailure(stop, msg, detail="HTTP 429", exit_code=3), dry_run=False
        )
        self.assertEqual(rc_live, 3)
        self.assertEqual(len(gh_live.issue_comments), 1)
        self.assertIn("QUOTA_OR_RATE_LIMITED", gh_live.issue_comments[0]["body"])

    def test_timeout_stops_cleanly_with_124_and_russian_status(self):
        with tempfile.TemporaryDirectory() as scratch:
            with patch.object(
                pub.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["sych"], timeout=5, stderr=b"deadline"),
            ):
                with self.assertRaises(pub.ReviewFailure) as ctx:
                    pub.run_sych_review(
                        "sych",
                        "rogerok/flick-void",
                        42,
                        str(ROOT / "scripts/sych-ci.yaml"),
                        "cheap_go",
                        "off",
                        Path(scratch),
                        timeout=5,
                    )
        self.assertEqual(ctx.exception.stop_reason, "TIMEOUT")
        self.assertEqual(ctx.exception.exit_code, 124)
        rc, gh, _ = self._run_with_failure(ctx.exception)
        self.assertEqual(rc, 124)
        self.assertIn("TIMEOUT", gh.issue_comments[0]["body"])

    def test_malformed_response_json_and_missing_review_result(self):
        fake_gh = FakeGitHubClient(_sample_pr_files(), head_sha="f" * 40)
        with tempfile.TemporaryDirectory() as scratch:
            bad_json = Path(scratch) / "bad.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
            ):
                rc = pub.main(["42", "--repo", "rogerok/flick-void", "--from-json", str(bad_json)])
            self.assertEqual(rc, 1)
            self.assertEqual(len(fake_gh.issue_comments), 1)
            self.assertIn("MALFORMED_RESPONSE", fake_gh.issue_comments[0]["body"])

            bad_shape = Path(scratch) / "bad_shape.json"
            bad_shape.write_text(json.dumps({"review_result": "not-a-dict"}), encoding="utf-8")
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
            ):
                rc2 = pub.main(["42", "--repo", "rogerok/flick-void", "--from-json", str(bad_shape)])
            self.assertEqual(rc2, 1)
            # Existing failure summary updated in place (idempotent single comment)
            self.assertEqual(len(fake_gh.issue_comments), 1)
            self.assertIn("MALFORMED_RESPONSE", fake_gh.issue_comments[0]["body"])

    def test_stale_alias_fails_preflight_before_invoking_sych(self):
        import sych_q5_probe as q5

        drifted_catalog = [
            {
                "id": "deepseek-v4.1-flash",
                "canonical_id": "deepseek/deepseek-v4.1-flash-9999",
                "release_date": "2027-01-01",
            }
        ]
        fake_gh = FakeGitHubClient(_sample_pr_files(), head_sha="9" * 40)
        with (
            patch.object(pub, "resolve_token", return_value="tok"),
            patch.object(pub, "GitHubClient", return_value=fake_gh),
            patch.object(q5, "fetch_catalog", return_value=drifted_catalog),
            patch.object(pub, "run_sych_review") as mock_run,
        ):
            rc = pub.main(
                [
                    "42",
                    "--repo",
                    "rogerok/flick-void",
                    "--config",
                    str(ROOT / "scripts/sych-ci.yaml"),
                    "--check-catalog",
                ]
            )
        self.assertEqual(rc, 2)
        mock_run.assert_not_called()
        self.assertEqual(len(fake_gh.issue_comments), 1)
        self.assertIn("STALE_ALIAS", fake_gh.issue_comments[0]["body"])

    def test_config_guard_rejects_overage_and_fallback_and_reset_loop(self):
        base_yaml = (ROOT / "scripts/sych-ci.yaml").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as scratch:
            for label, old, new in (
                ("overage", "overage_disabled: true", "overage_disabled: false"),
                ("fallback", "profiles: {}", "profiles: { cheap_go: [other] }"),
                ("reset_loop", "wait_for_usage_reset: false", "wait_for_usage_reset: true"),
            ):
                bad = Path(scratch) / f"{label}.yaml"
                bad.write_text(base_yaml.replace(old, new, 1), encoding="utf-8")
                with self.assertRaises(pub.ReviewFailure, msg=label) as ctx:
                    pub.verify_preflight(str(bad), "cheap_go", check_catalog=False)
                self.assertEqual(ctx.exception.stop_reason, "CONFIG_GUARD_FAILED")

    def test_missing_usage_reasoning_tokens_ephemeral_note_and_fallback_warning(self):
        # 1) Missing usage_summary explicitly surfaced (never silently shown as zero)
        report = _make_report(findings=[], coverage="PARTIAL", rec="NEEDS_EVIDENCE")["review_result"]
        report.pop("usage_summary")
        report["execution_outcome"] = "LIMIT_REACHED"
        meta = pub.RuntimeMeta(
            requested_profile="cheap_go",
            requested_model="deepseek-v4.1-flash",
            requested_effort="max",
            catalog_canonical_id="deepseek/deepseek-v4.1-flash-1214",
            catalog_release_date="2026-12-14",
            catalog_checked=True,
            overage_disabled=True,
            ephemeral_state=True,
        )
        summary = pub.render_summary(report, "a" * 40, "main", {}, set(), runtime_meta=meta)
        self.assertIn("Учёт токенов отсутствует", summary)
        self.assertIn("usage: `unavailable`", summary)
        self.assertIn("Причина остановки: `LIMIT_REACHED`", summary)
        self.assertIn("ephemeral SQLite", summary)
        self.assertIn("effort: `max` (провайдер не возвращает эхо effort)", summary)
        self.assertIn("deepseek/deepseek-v4.1-flash-1214", summary)

        # 2) Unknown usage attempts + unexpected fallback adapter warning + reasoning tokens
        report2 = _make_report(findings=[])["review_result"]
        report2["usage_summary"] = {
            "model_attempts": 5,
            "input_tokens": 12000,
            "output_tokens": 4500,
            "reasoning_tokens": 3900,
            "unknown_usage_attempts": 1,
            "cost": {"unknown_cost_attempts": 1},
        }
        report2["provenance"]["model_adapters"] = ["other_profile:glm-5.3"]
        summary2 = pub.render_summary(report2, "a" * 40, "main", {}, set(), runtime_meta=meta)
        self.assertIn("Неполный учёт токенов/стоимости", summary2)
        self.assertIn("`3900` reas", summary2)
        self.assertIn("Предупреждение маршрутизации", summary2)

    def test_pr_cancellation_exits_130_without_modifying_pr_comments(self):
        existing = [{"id": 77, "user": {"login": "github-actions[bot]"}, "body": f"{pub.SUMMARY_MARKER}\nprev"}]
        fake_gh = FakeGitHubClient(_sample_pr_files(), head_sha="a" * 40, issue_comments=existing)
        with (
            patch.object(pub, "resolve_token", return_value="tok"),
            patch.object(pub, "GitHubClient", return_value=fake_gh),
            patch.object(pub, "run_sych_review", side_effect=KeyboardInterrupt("SIGTERM")),
        ):
            rc = pub.main(
                ["42", "--repo", "rogerok/flick-void", "--config", str(ROOT / "scripts/sych-ci.yaml")]
            )
        self.assertEqual(rc, 130)
        self.assertEqual(fake_gh.requests, [])
        self.assertEqual(fake_gh.issue_comments[0]["body"], f"{pub.SUMMARY_MARKER}\nprev")

    @unittest.skipUnless(
        shutil.which("sych") is not None,
        "requires sych binary on PATH",
    )
    def test_real_sych_030_rejects_max_config_and_classifier_reports_unsupported_max(self):
        ver = subprocess.check_output(["sych", "--version"], text=True).strip()
        if "0.3.0" not in ver:
            self.skipTest(f"installed sych is {ver}, not 0.3.0")
        proc = subprocess.run(
            ["sych", "config", "validate", "--config", "scripts/sych-q5-candidate.yaml", "--repo", "."],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        stop, msg = pub.classify_sych_failure(proc.returncode, proc.stderr + "\n" + proc.stdout)
        self.assertEqual(stop, "UNSUPPORTED_MAX_EFFORT")
        self.assertIn("Скрытое понижение effort запрещено", msg)

    def test_env_defaults_enable_catalog_check_and_timeout(self):
        with patch.dict(
            os.environ,
            {"SYCH_CHECK_CATALOG": "1", "SYCH_REVIEW_TIMEOUT": "900"},
            clear=False,
        ):
            parsed = pub.parse_args(["42"])
        self.assertTrue(parsed.check_catalog)
        self.assertEqual(parsed.timeout, 900)

        # Non-ASCII superscript digits (e.g. '²') must not crash parse_args or _safe_int.
        with patch.dict(os.environ, {"SYCH_REVIEW_TIMEOUT": "²"}, clear=False):
            parsed_bad = pub.parse_args(["42"])
        self.assertEqual(parsed_bad.timeout, pub.DEFAULT_REVIEW_TIMEOUT_SECONDS)
        self.assertIsNone(pub._safe_int("²"))

        # CLI --timeout must reject zero/negative values.
        with self.assertRaises(SystemExit):
            pub.parse_args(["42", "--timeout", "0"])
        with self.assertRaises(SystemExit):
            pub.parse_args(["42", "--timeout", "-5"])

    def test_from_json_preserves_inline_publication_even_with_missing_config(self):
        finding = _make_finding("1", start_line=100, end_line=101)
        fake_gh = FakeGitHubClient(_sample_pr_files(), head_sha="a" * 40)
        with tempfile.TemporaryDirectory() as scratch:
            report_path = Path(scratch) / "review.json"
            report_path.write_text(json.dumps(_make_report(findings=[finding], head="a" * 40)), encoding="utf-8")
            with (
                patch.object(pub, "resolve_token", return_value="tok"),
                patch.object(pub, "GitHubClient", return_value=fake_gh),
            ):
                rc = pub.main(
                    [
                        "42",
                        "--repo",
                        "rogerok/flick-void",
                        "--from-json",
                        str(report_path),
                        "--config",
                        str(Path(scratch) / "nonexistent.yaml"),
                    ]
                )
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake_gh.inline_comments), 1)
        self.assertEqual(len(fake_gh.issue_comments), 1)

    def test_redaction_covers_basic_auth_and_hyphenated_sk_keys_and_malformed_unknown_usage(self):
        raw = "Authorization: Basic dXNlcjpwYXNz secret sk-proj-1234567890"
        cleaned = pub.redact_sensitive(raw)
        self.assertNotIn("dXNlcjpwYXNz", cleaned)
        self.assertNotIn("sk-proj-1234567890", cleaned)
        self.assertIn("[REDACTED]", cleaned)

        report = _make_report(findings=[])["review_result"]
        report["usage_summary"]["unknown_usage_attempts"] = "²"
        summary = pub.render_summary(report, "a" * 40, "main", {}, set())
        self.assertIn("Некорректный формат счётчиков использования", summary)

        # Inline non-empty fallback.chains must also be rejected by config guard.
        base_yaml = (ROOT / "scripts/sych-ci.yaml").read_text(encoding="utf-8")
        inline_bad = re.sub(
            r"chains:\n(?:      [^\n]+\n)+",
            "chains: { profiles: { cheap_go: [backup] } }\n",
            base_yaml,
            count=1,
        )
        with tempfile.TemporaryDirectory() as scratch:
            p = Path(scratch) / "inline_fallback.yaml"
            p.write_text(inline_bad, encoding="utf-8")
            with self.assertRaises(pub.ReviewFailure) as ctx:
                pub.verify_preflight(str(p), "cheap_go", check_catalog=False)
            self.assertEqual(ctx.exception.stop_reason, "CONFIG_GUARD_FAILED")

        # Line number 429 in a JSON parse error must NOT be misclassified as HTTP 429 quota error.
        stop_json, _ = pub.classify_sych_failure(1, "JSONDecodeError at line 429 column 5")
        self.assertEqual(stop_json, "MALFORMED_RESPONSE")

        # English summary must not mix Russian 'Причина остановки' and ignores bool reasoning_tokens.
        en_res = _make_report(findings=[], coverage="PARTIAL", rec="NEEDS_EVIDENCE")["review_result"]
        en_res["language"] = "en"
        en_res["execution_outcome"] = "LIMIT_REACHED"
        en_res["usage_summary"]["reasoning_tokens"] = True
        en_meta = pub.RuntimeMeta(requested_profile="cheap_go", requested_model="deepseek-v4.1-flash", requested_effort="max")
        en_summary = pub.render_summary(en_res, "a" * 40, "main", {}, set(), runtime_meta=en_meta)
        self.assertIn("Stop reason: `LIMIT_REACHED`", en_summary)
        self.assertIn("provider does not echo effort", en_summary)
        self.assertNotIn("Причина остановки", en_summary)
        self.assertNotIn("`True` reas", en_summary)

    def test_config_guard_fails_closed_on_unrecognized_yaml_and_failed_run_skips_stale_dir(self):
        with tempfile.TemporaryDirectory() as scratch:
            weird = Path(scratch) / "weird.yaml"
            weird.write_text("schema_version: 1\nmodels: { providers: {} }\n", encoding="utf-8")
            with self.assertRaises(pub.ReviewFailure) as ctx:
                pub.verify_preflight(str(weird), "cheap_go", check_catalog=False)
            self.assertEqual(ctx.exception.stop_reason, "CONFIG_GUARD_FAILED")

            # Stale directory in out_dir must NOT be attached as ReviewFailure.run_dir on failure.
            out_dir = Path(scratch) / "out"
            stale = out_dir / "old-run-dir"
            stale.mkdir(parents=True)
            fake_proc = subprocess.CompletedProcess(args=["sych"], returncode=3, stdout=None, stderr=b"HTTP 429")
            with patch.object(pub.subprocess, "run", return_value=fake_proc):
                with self.assertRaises(pub.ReviewFailure) as fctx:
                    pub.run_sych_review(
                        "sych",
                        "rogerok/flick-void",
                        42,
                        str(ROOT / "scripts/sych-ci.yaml"),
                        "cheap_go",
                        "off",
                        out_dir,
                    )
            self.assertIsNone(fctx.exception.run_dir)


if __name__ == "__main__":
    unittest.main()
