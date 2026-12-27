"""Check a trusted candidate in a disposable Q2 checkout, without calling a model."""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

import sych_eval as ev
from sych_eval import require


def check_paths(root, rules):
    # Positive selectors only. A matching companion is still not production code.
    package = {8, 9, 10, 12, 13, 14, 15}
    app = package - {14}
    probes = {
        "packages/void-auth/src/Void/Auth.fl": package,
        "examples/conduit/server/src/Server.fl": app,
        "packages/void-auth/test/Void/AuthTest.fl": {11},
        "examples/conduit/server/test/ServerTest.fl": {11},
        "examples/conduit/server/src/Server.test.fl": app | {11},
        "scripts/check-compile-fail.py": {11},
        "scripts/test_sych_eval.py": {11},
        "e2e/api/account_conflicts_test.py": {11},
        "e2e/submit/void-submit.spec.ts": {11},
        "tests/compile-fail/bad/src/Bad.fl": set(),
        "tests/sych-eval/pairs.toml": set(),
        "e2e/vendor/realworld/example.spec.ts": set(),
        "packages/void-auth/fixtures/Bad.fl": set(),
        "packages/void-auth/generated/Auth.fl": set(),
        "docs/example.fl": set(),
        "packages/void-auth/src/README.md": set(),
    }
    for path in probes:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).touch()
    for rule in rules:
        number = int(rule["id"].removeprefix("VOID-"))
        matches = {
            p.relative_to(root).as_posix()
            for pattern in rule["applies_to"]["paths"]
            for p in root.glob(pattern)
        }
        expected = {p for p, ids in probes.items() if number in ids}
        require(matches == expected, f"{rule['id']} paths differ: {matches ^ expected}")


def check(tmp, arm):
    env = ev.scratch_env(tmp)
    ev.snapshot(tmp, env)
    repo = tmp / "repo"
    ref, tree = ev.candidate_policy(repo, env, arm)
    (repo / "scripts").mkdir()
    config = "scripts/sych-ci.yaml"
    (repo / config).write_bytes((tmp / "config.yaml").read_bytes())

    def validate():
        raw = subprocess.check_output(
            ["sych", "config", "validate", "--config", config, "--repo", "."],
            cwd=repo,
            env=env,
        )
        return json.loads(raw)["repository"]

    base = validate()
    ev.git(repo, "restore", f"--source={ref}", "--worktree", ".sych", env=env)
    current = validate()
    require(current["config"] == base["config"], "fixture or review policy drift")
    base_count = len(base["rules"])
    require(current["rules"][:base_count] == base["rules"], "baseline rules changed")
    require(base["contracts"].items() <= current["contracts"].items(), "contract drift")
    added = current["rules"][base_count:]
    numbers = range(8, 11 if arm == "q3" else 16)
    require(
        len(added) == len(numbers),
        f"expected {len(numbers)} candidate rules, got {len(added)}",
    )
    for number, rule in zip(numbers, added, strict=True):
        name = f"VOID-{number:02}"
        required = number <= 10
        require(rule["id"] == name and rule["version"] == 1, f"unexpected {name}")
        require(rule["required"] is required, f"incorrect obligation: {name}")
        kind = "invariant" if required else "preference"
        require(rule["kind"] == kind, f"incorrect kind: {name}")
        contract = f".sych/contracts/void-{number:02}.md"
        require(rule["contract_refs"] == [contract], f"wrong contract: {name}")
        require(contract in current["contracts"], f"missing contract: {name}")
    check_paths(tmp / "paths", added)
    subprocess.run(
        ["sych", "doctor", "--config", config, "--repo", "."],
        cwd=repo,
        env=env,
        check=True,
    )
    print(f"{arm}: policy_ref={ref} policy_tree={tree}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=("q3", "q3-q4"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as scratch:
        check(Path(scratch), args.arm)
