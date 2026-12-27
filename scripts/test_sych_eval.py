"""Offline behavior checks for sych_eval. Run --verify separately for Sych."""

import copy
import io
import json
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import sych_eval as ev


def _format_toml_case(case):
    lines = ["[[pair]]"]
    for key, value in case.items():
        lines.append(f"{key} = {json.dumps(value)}")
    return "\n".join(lines) + "\n"


class CorpusTests(unittest.TestCase):
    def test_pairs_cover_every_rule_and_keep_holdout(self):
        cases = ev.load_cases()
        self.assertEqual(len(cases), 16)
        self.assertEqual(
            Counter(c["rule"] for c in cases), {f"VOID-{i:02}": 2 for i in range(8, 16)}
        )
        self.assertEqual(sum(c["split"] == "holdout" for c in cases), 4)

    def test_reject_ambiguous_or_identical_mutations(self):
        case = copy.deepcopy(ev.load_cases()[0])
        old = case["old"]
        with self.assertRaises(ValueError):
            ev.change(case, old + old, "fault")
        with self.assertRaises(ValueError):
            ev.change(case, "unrelated", "fault")
        case["control"] = case["fault"]
        with self.assertRaises(ValueError):
            ev.change(case, old, "fault")

    def test_load_cases_rejects_missing_required_keys(self):
        base_case = copy.deepcopy(ev.load_cases()[0])
        with tempfile.TemporaryDirectory() as scratch:
            pairs_file = Path(scratch) / "pairs.toml"
            with patch.object(ev, "PAIRS", pairs_file):
                pairs_file.write_text("", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "missing pair list"):
                    ev.load_cases()

                for key in ev.REQUIRED_CASE_KEYS:
                    broken = copy.deepcopy(base_case)
                    broken.pop(key)
                    pairs_file.write_text(_format_toml_case(broken), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, f"missing {key}"):
                        ev.load_cases()

                half_also = copy.deepcopy(base_case)
                half_also["also_old"] = "a"
                pairs_file.write_text(_format_toml_case(half_also), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "missing also_new"):
                    ev.load_cases()

                half_also = copy.deepcopy(base_case)
                half_also["also_new"] = ""
                pairs_file.write_text(_format_toml_case(half_also), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "missing also_old"):
                    ev.load_cases()

                delete_also = copy.deepcopy(base_case)
                delete_also["also_old"] = "a"
                delete_also["also_new"] = ""
                pairs_file.write_text(_format_toml_case(delete_also), encoding="utf-8")
                self.assertEqual(len(ev.load_cases()), 1)

    def test_change_rejects_missing_keys_and_unknown_variant(self):
        base_case = copy.deepcopy(ev.load_cases()[0])
        source = base_case["old"]
        for key in ("path", "old", "fault", "control"):
            broken = copy.deepcopy(base_case)
            broken.pop(key)
            with self.assertRaisesRegex(ValueError, f"missing {key}"):
                ev.change(broken, source, "fault")

        broken_also = copy.deepcopy(base_case)
        broken_also["also_old"] = "a"
        with self.assertRaisesRegex(ValueError, "missing also_new"):
            ev.change(broken_also, "a\n" + source, "fault")

        with self.assertRaisesRegex(ValueError, "unknown variant"):
            ev.change(base_case, source, "other")


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.target = {"path": "demo.fl", "start": 10, "end": 12}
        self.hit = {
            "path": "demo.fl",
            "line": 11,
            "mechanism": True,
            "consequence": True,
            "verdict": "claim",
        }
        self.clean = {"coverage": "FULL", "gaps": [], "findings": []}

    def test_hit_and_duplicate(self):
        report = dict(self.clean, findings=[self.hit, self.hit])
        result = ev.score(self.target, "fault", report)
        self.assertEqual(result["outcome"], "hit")
        self.assertEqual(result["duplicates"], 1)

    def test_wrong_reason_or_location_is_a_miss(self):
        for diff in (
            {"mechanism": False},
            {"consequence": False},
            {"line": 15},
            {"path": "other.fl"},
        ):
            report = dict(self.clean, findings=[dict(self.hit, **diff)])
            self.assertEqual(ev.score(self.target, "fault", report)["outcome"], "miss")

    def test_control_and_extras(self):
        for verdict, expected in (
            ("claim", "false_alarm"),
            ("valid_extra", "clean"),
            ("pending", "pending"),
        ):
            report = dict(self.clean, findings=[dict(self.hit, verdict=verdict)])
            self.assertEqual(
                ev.score(self.target, "control", report)["outcome"], expected
            )

    def test_incomplete_is_never_clean(self):
        self.assertEqual(ev.score(self.target, "control", None)["outcome"], "missing")
        for reason in ("unknown", "omitted", "failed", "timeout", "truncated"):
            result = ev.score(self.target, "control", dict(self.clean, gaps=[reason]))
            self.assertEqual(result["outcome"], "incomplete")
            self.assertIn(reason, result["gaps"])
        partial = dict(self.clean, coverage="PARTIAL", findings=[self.hit])
        result = ev.score(self.target, "fault", partial)
        self.assertEqual(result["outcome"], "incomplete")
        self.assertIn("partial", result["gaps"])
        self.assertEqual(result["matches"], 1)

    def test_control_claim_is_never_a_match(self):
        report = dict(self.clean, findings=[self.hit, self.hit])
        self.assertEqual(ev.score(self.target, "control", report)["matches"], 0)

    def test_reject_malformed_report(self):
        for report in (
            dict(self.clean, gaps=""),
            dict(self.clean, findings={}),
            dict(self.clean, coverage="bad"),
        ):
            with self.assertRaises(ValueError):
                ev.score(self.target, "control", report)

    def test_blind_labels_rejoin_heads_repeatably(self):
        case = ev.load_cases()[0]

        def run(labels):
            output = io.StringIO()
            with (
                patch.object(ev, "load_cases", return_value=[case]),
                redirect_stdout(output),
            ):
                status = ev.run("development", labels)
            return status, [json.loads(row) for row in output.getvalue().splitlines()]

        status, (_, fault, control, summary) = run({})
        self.assertEqual(status, 1)
        self.assertEqual(summary["counts"], {"missing": 2})
        finding = dict(self.hit, line=fault["target"]["start"], path=case["path"])
        labels = {
            control["head"]: self.clean,
            fault["head"]: dict(self.clean, findings=[finding]),
        }
        first = run(labels.copy())
        self.assertEqual(first[0], 0)
        self.assertEqual(first[1][-1]["counts"], {"hit": 1, "clean": 1})
        self.assertEqual(first, run(labels.copy()))

    def test_candidate_changes_policy_not_reviewed_history(self):
        def arm(policy):
            output = io.StringIO()
            with (
                patch.object(ev, "load_cases", return_value=[ev.load_cases()[0]]),
                redirect_stdout(output),
            ):
                ev.run("development", {}, policy)
            header, fault, control, _ = map(json.loads, output.getvalue().splitlines())
            return header, (fault["head"], control["head"])

        baseline, heads = arm("baseline")
        candidate, other_heads = arm("q3")
        self.assertEqual(heads, other_heads)
        self.assertEqual(baseline["base"], candidate["base"])
        self.assertEqual(baseline["policy_ref"], baseline["base"])
        self.assertNotEqual(candidate["policy_ref"], baseline["base"])
        self.assertNotEqual(candidate["policy_tree"], baseline["policy_tree"])
        self.assertEqual((candidate, other_heads), arm("q3"))

        wrong = {
            "review_result": {},
            "policy": {
                "source": {"kind": "trusted_ref", "commit": "sha1:" + ev.SOURCE_REF}
            },
        }
        with self.assertRaisesRegex(ValueError, "wrong policy ref"):
            ev.checked_review(
                wrong, ev.SOURCE_REF, heads[0], {}, ev.CONFIG, candidate["policy_ref"]
            )

    def test_candidate_policy_restores_worktree_and_verify_uses_policy_ref(self):
        with tempfile.TemporaryDirectory() as scratch:
            tmp = Path(scratch)
            env = ev.scratch_env(tmp)
            ev.snapshot(tmp, env)
            repo = tmp / "repo"
            policy_ref, _ = ev.candidate_policy(repo, env, "q3")
            status = ev.git(repo, "status", "--porcelain", "-uall", env=env).decode()
            self.assertEqual(status, "")
            contracts = sorted(p.name for p in (repo / ".sych/contracts").iterdir())
            self.assertEqual(contracts, ["void-invariants.md"])

        verify_calls = []

        def fake_verify(sych, work, env, base, head, target, config, ref):
            verify_calls.append((base, head, ref))
            return {"coverage": "PARTIAL", "gaps": ["unknown"], "findings": []}

        output = io.StringIO()
        with (
            patch.object(ev, "load_cases", return_value=[ev.load_cases()[0]]),
            patch.object(ev.shutil, "which", return_value=str(Path(__file__))),
            patch.object(ev, "verify", side_effect=fake_verify),
            redirect_stdout(output),
        ):
            ev.run("development", None, "q3")
        header = json.loads(output.getvalue().splitlines()[0])
        self.assertEqual(len(verify_calls), 2)
        for base, _, ref in verify_calls:
            self.assertEqual(base, header["base"])
            self.assertEqual(ref, header["policy_ref"])
            self.assertNotEqual(ref, base)

        stub = {"coverage": "PARTIAL", "gaps": ["unknown"], "findings": []}
        with (
            patch.object(ev.subprocess, "check_output", return_value=b"{}") as run_cmd,
            patch.object(ev, "checked_review", return_value=stub) as checked,
        ):
            ev.verify(
                "sych",
                Path("work"),
                {},
                ev.SOURCE_REF,
                "b" * 40,
                {},
                ev.CONFIG,
                policy_ref,
            )
        argv = run_cmd.call_args.args[0]
        self.assertEqual(argv[argv.index("--policy-ref") + 1], policy_ref)
        self.assertEqual(checked.call_args.args[5], policy_ref)

    def test_reject_incomplete_manual_label(self):
        with self.assertRaises(ValueError):
            ev.score(
                self.target,
                "fault",
                dict(self.clean, findings=[dict(self.hit, mechanism="yes")]),
            )


if __name__ == "__main__":
    unittest.main()
