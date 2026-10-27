"""SPEC-W2-09 / FBOT-07: deployment gate tests.

All reports here are synthetic JSON documents written to ``tmp_path``; no test
touches the real artifact or a broker. The gate is exercised as a pure function
and through its CLI, including the read-only and no-``--force`` contracts.
"""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from ops.deploy_gate import evaluate_deploy_gate, main as deploy_gate_main

COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40


def make_report(**overrides: object) -> dict:
    """A minimal-but-valid SPEC-W2-08 report that passes every gate check."""
    report: dict = {
        "schema_version": 1,
        "spec": "SPEC-W2-08",
        "git_commit": COMMIT,
        # SPEC-W2-09 I5: deployable evidence is generated from a CLEAN tree.
        "git_dirty": False,
        "evidence_valid": True,
        "window_consistent": True,
        "symbols_consistent": True,
        "cost_model_shared": True,
        "symbols": ["AAPL", "SPY", "BTC/USD"],
        "cost_inputs": {
            "spread_bps": 4.0,
            "commission_bps": 0.0,
            "slippage_bps": 2.0,
            "venue_fee_bps": 0.0,
            "ai_cost_per_decision_usd": 0.0,
            "is_zero_cost": False,
            "evidence_valid": True,
        },
        "variants": {
            "V0": {
                "status": "ok",
                "metrics": {
                    "trade_count": 150,
                    "sufficient_evidence": True,
                    "evidence_valid": True,
                },
            },
            "V1": {
                "status": "ok",
                "metrics": {
                    "trade_count": 150,
                    "sufficient_evidence": True,
                    "evidence_valid": True,
                },
            },
            "V2": {
                "status": "ok",
                "metrics": {
                    "trade_count": 150,
                    "sufficient_evidence": True,
                    "evidence_valid": True,
                },
            },
            "V3": {
                "status": "unavailable",
                "reason": "Wave 3-5 artifacts are missing",
                "metrics": None,
            },
        },
        "paired_comparisons": {
            "V1_vs_V0": {
                "available": True,
                "paired_delta_bps": 5.0,
                "ci_95_low": 1.0,
                "ci_95_high": 9.0,
                "p_value_or_prob_positive": 0.99,
                "significant": True,
            },
            "V2_vs_V1": {
                "available": True,
                "paired_delta_bps": 8.0,
                "ci_95_low": 2.0,
                "ci_95_high": 14.0,
                "p_value_or_prob_positive": 1.0,
                "significant": True,
            },
            "V3_vs_V2": {
                "available": False,
                "reason": "V3 unavailable",
                "paired_delta_bps": None,
                "ci_95_low": None,
                "ci_95_high": None,
                "significant": False,
            },
        },
        "sufficient_evidence": True,
    }
    report.update(copy.deepcopy(overrides))
    return report


def write_report(path: Path, report: dict | None = None) -> Path:
    path.write_text(json.dumps(report or make_report(), indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Required tests (exact names from SPEC-W2-09)
# ---------------------------------------------------------------------------


def test_missing_report_blocks(tmp_path: Path) -> None:
    allowed, reasons = evaluate_deploy_gate(tmp_path / "does-not-exist.json")
    assert allowed is False
    assert reasons
    assert any("does not exist" in reason for reason in reasons)


def test_wrong_commit_blocks(tmp_path: Path) -> None:
    path = write_report(tmp_path / "report.json", make_report(git_commit=OTHER_COMMIT))
    allowed, reasons = evaluate_deploy_gate(
        path,
        expected_commit=COMMIT,
    )
    assert allowed is False
    assert any("does not match expected_commit" in reason for reason in reasons)


def test_below_min_trades_blocks(tmp_path: Path) -> None:
    report = make_report()
    report["variants"]["V2"]["metrics"]["trade_count"] = 99
    report["variants"]["V2"]["metrics"]["sufficient_evidence"] = False
    path = write_report(tmp_path / "report.json", report)
    allowed, reasons = evaluate_deploy_gate(path, expected_commit=COMMIT)
    assert allowed is False
    assert any("MIN_TRADES_FOR_CLAIM" in reason for reason in reasons)
    assert any("sufficient_evidence" in reason for reason in reasons)


def test_positive_paired_delta_allows(tmp_path: Path) -> None:
    path = write_report(tmp_path / "report.json", make_report())
    # ``allow_dirty=True``: this test isolates the economic checks from the
    # checkout the test suite itself runs in (which has uncommitted work).
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=COMMIT, allow_dirty=True
    )
    assert allowed is True
    assert reasons == ()


def test_negative_delta_blocks(tmp_path: Path) -> None:
    report = make_report()
    report["paired_comparisons"]["V2_vs_V1"]["paired_delta_bps"] = -5.0
    report["paired_comparisons"]["V2_vs_V1"]["ci_95_low"] = -10.0
    report["paired_comparisons"]["V2_vs_V1"]["significant"] = False
    path = write_report(tmp_path / "report.json", report)
    allowed, reasons = evaluate_deploy_gate(path, expected_commit=COMMIT)
    assert allowed is False
    assert any("negative" in reason for reason in reasons)
    assert any("below 0" in reason for reason in reasons)


def test_gate_is_read_only(tmp_path: Path) -> None:
    path = write_report(tmp_path / "report.json", make_report())
    before_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    before_mtime = path.stat().st_mtime_ns
    before_entries = {entry.name for entry in tmp_path.iterdir()}

    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=COMMIT, allow_dirty=True
    )

    assert allowed is True
    assert reasons == ()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before_hash
    assert path.stat().st_mtime_ns == before_mtime
    assert {entry.name for entry in tmp_path.iterdir()} == before_entries


# ---------------------------------------------------------------------------
# Adversarial / contract extras
# ---------------------------------------------------------------------------


def test_v3_target_blocks_while_unavailable(tmp_path: Path) -> None:
    path = write_report(tmp_path / "report.json", make_report())
    allowed, reasons = evaluate_deploy_gate(
        path,
        expected_commit=COMMIT,
        target_variant="V3",
        allow_dirty=True,
    )
    assert allowed is False
    assert any("V3 is unavailable" in reason for reason in reasons)
    assert any("V3_vs_V2" in reason for reason in reasons)


def test_v3_target_allows_when_evidence_exists(tmp_path: Path) -> None:
    report = make_report()
    report["variants"]["V3"] = {
        "status": "ok",
        "metrics": {
            "trade_count": 150,
            "sufficient_evidence": True,
            "evidence_valid": True,
        },
    }
    report["paired_comparisons"]["V3_vs_V2"] = {
        "available": True,
        "paired_delta_bps": 4.0,
        "ci_95_low": 1.0,
        "ci_95_high": 8.0,
        "p_value_or_prob_positive": 0.99,
        "significant": True,
    }
    path = write_report(tmp_path / "report.json", report)
    allowed, reasons = evaluate_deploy_gate(
        path,
        expected_commit=COMMIT,
        target_variant="V3",
        allow_dirty=True,
    )
    assert allowed is True, reasons


def test_zero_cost_or_invalid_evidence_blocks(tmp_path: Path) -> None:
    report = make_report()
    report["cost_inputs"]["is_zero_cost"] = True
    path = write_report(tmp_path / "zero.json", report)
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=COMMIT, allow_dirty=True
    )
    assert allowed is False
    assert any("zero-cost" in reason for reason in reasons)

    report = make_report(evidence_valid=False)
    path = write_report(tmp_path / "invalid.json", report)
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=COMMIT, allow_dirty=True
    )
    assert allowed is False
    assert any("evidence_valid is not True" in reason for reason in reasons)


def test_symbol_mismatch_blocks(tmp_path: Path) -> None:
    path = write_report(tmp_path / "report.json", make_report())
    allowed, reasons = evaluate_deploy_gate(
        path,
        expected_commit=COMMIT,
        expected_symbols=["AAPL", "SPY"],
        allow_dirty=True,
    )
    assert allowed is False
    assert any("symbol set mismatch" in reason for reason in reasons)


def test_malformed_json_blocks(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not: valid json", encoding="utf-8")
    allowed, reasons = evaluate_deploy_gate(path, expected_commit=COMMIT)
    assert allowed is False
    assert any("valid JSON" in reason for reason in reasons)


def test_force_flag_is_rejected(tmp_path: Path) -> None:
    path = write_report(tmp_path / "report.json", make_report())
    exit_code = deploy_gate_main(
        ["--report", str(path), "--expected-commit", COMMIT, "--force"]
    )
    assert exit_code == 2


# ---------------------------------------------------------------------------
# SPEC-W2-09 I5: dirty / unprovenanced reports and missing consistency fields
# ---------------------------------------------------------------------------


def _clean_git_repo(path: Path) -> Path:
    """Create a throwaway git checkout with one commit and a clean tree."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "gate@example.invalid")
    _git(path, "config", "user.name", "Deploy Gate")
    (path / "README.md").write_text("clean\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    return path


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        pytest.skip(f"git unavailable: {exc}")
    if result.returncode != 0 and args[0] != "init":
        pytest.skip(f"git {args} failed: {result.stderr.strip()}")
    return result


def _head(path: Path) -> str:
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def test_dirty_report_blocks(tmp_path: Path) -> None:
    """A report generated from a dirty tree is not deployable evidence."""
    repo = _clean_git_repo(tmp_path / "repo")
    commit = _head(repo)

    dirty = write_report(
        tmp_path / "dirty.json", make_report(git_commit=commit, git_dirty=True)
    )
    allowed, reasons = evaluate_deploy_gate(
        dirty, expected_commit=commit, repo_root=repo
    )
    assert allowed is False
    assert any(reason.startswith("git_dirty_report") for reason in reasons)

    # A report that OMITS git_dirty cannot prove provenance either: fail closed.
    missing = make_report(git_commit=commit)
    missing.pop("git_dirty")
    missing_path = write_report(tmp_path / "missing.json", missing)
    allowed, reasons = evaluate_deploy_gate(
        missing_path, expected_commit=commit, repo_root=repo
    )
    assert allowed is False
    assert any(reason.startswith("git_dirty_report") for reason in reasons)

    # A string "false" is not the boolean False (no accidental truthiness).
    for bad in ("False", 0, None):
        report = make_report(git_commit=commit, git_dirty=bad)
        path = write_report(tmp_path / f"bad-{bad!r}.json", report)
        allowed, reasons = evaluate_deploy_gate(
            path, expected_commit=commit, repo_root=repo
        )
        assert allowed is False, bad
        assert any(reason.startswith("git_dirty_report") for reason in reasons)


def test_missing_consistency_fields_block(tmp_path: Path) -> None:
    """A malformed report must fail CLOSED, not open (the original defect)."""
    repo = _clean_git_repo(tmp_path / "repo")
    commit = _head(repo)

    cases = (
        ("window_consistent", "missing_or_false_window_consistency"),
        ("symbols_consistent", "missing_or_false_symbol_consistency"),
        ("cost_model_shared", "missing_or_false_cost_model_sharing"),
    )
    for field, reason_token in cases:
        # Missing entirely.
        missing = make_report(git_commit=commit)
        missing.pop(field)
        missing_path = write_report(tmp_path / f"missing-{field}.json", missing)
        allowed, reasons = evaluate_deploy_gate(
            missing_path, expected_commit=commit, repo_root=repo
        )
        assert allowed is False, field
        assert any(reason.startswith(reason_token) for reason in reasons), reasons

        # Present but not literally True (False/None/"true" are all rejected).
        for bad in (False, None, "true", 1):
            report = make_report(git_commit=commit)
            report[field] = bad
            path = write_report(tmp_path / f"bad-{field}-{bad!r}.json", report)
            allowed, reasons = evaluate_deploy_gate(
                path, expected_commit=commit, repo_root=repo
            )
            assert allowed is False, (field, bad)
            assert any(reason.startswith(reason_token) for reason in reasons), reasons


def test_cost_model_shared_instance_false_blocks_even_when_alias_true(
    tmp_path: Path,
) -> None:
    """A contradictory sharing marker must fail closed, not pass on an alias.

    Reviewer probe for SPEC-W2-09: ``cost_model_shared=True`` plus
    ``cost_model_shared_instance=False`` returned ``allowed=True`` because the
    gate checked only the first two alias names. Every present marker -- at the
    top level or nested under ``consistency`` -- must be literally True.
    """
    repo = _clean_git_repo(tmp_path / "repo")
    commit = _head(repo)

    top_level = make_report(
        git_commit=commit,
        cost_model_shared=True,
        cost_model_shared_across_variants=True,
        cost_model_shared_instance=False,
    )
    path = write_report(tmp_path / "contradictory-top-level.json", top_level)
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=commit, repo_root=repo
    )
    assert allowed is False
    assert any(
        reason.startswith("missing_or_false_cost_model_sharing")
        for reason in reasons
    ), reasons

    # A false marker nested under consistency must be rejected too.
    nested = make_report(
        git_commit=commit,
        cost_model_shared=True,
        consistency={"cost_model_shared_instance": False},
    )
    path = write_report(tmp_path / "contradictory-nested.json", nested)
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=commit, repo_root=repo
    )
    assert allowed is False
    assert any(
        reason.startswith("missing_or_false_cost_model_sharing")
        for reason in reasons
    ), reasons


def test_cost_model_shared_instance_only_true_is_accepted(tmp_path: Path) -> None:
    """An instance-only True is the same claim and must satisfy the check.

    Reviewer probe for SPEC-W2-09: a report carrying only
    ``cost_model_shared_instance=True`` was rejected as missing consistency
    evidence. It is accepted now, while an instance-only False is still blocked.
    """
    repo = _clean_git_repo(tmp_path / "repo")
    commit = _head(repo)

    instance_only = make_report(git_commit=commit)
    instance_only.pop("cost_model_shared")
    instance_only["cost_model_shared_instance"] = True
    path = write_report(tmp_path / "instance-only.json", instance_only)
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=commit, repo_root=repo
    )
    assert allowed is True, reasons
    assert reasons == ()

    # The same marker nested under consistency is also accepted.
    nested_only = make_report(git_commit=commit)
    nested_only.pop("cost_model_shared")
    nested_only["consistency"] = {"cost_model_shared_instance": True}
    path = write_report(tmp_path / "instance-only-nested.json", nested_only)
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=commit, repo_root=repo
    )
    assert allowed is True, reasons
    assert reasons == ()

    # An instance-only False is not evidence and must block.
    instance_false = make_report(git_commit=commit)
    instance_false.pop("cost_model_shared")
    instance_false["cost_model_shared_instance"] = False
    path = write_report(tmp_path / "instance-only-false.json", instance_false)
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=commit, repo_root=repo
    )
    assert allowed is False
    assert any(
        reason.startswith("missing_or_false_cost_model_sharing")
        for reason in reasons
    ), reasons


def test_clean_repo_and_clean_report_allows(tmp_path: Path) -> None:
    repo = _clean_git_repo(tmp_path / "repo")
    commit = _head(repo)
    path = write_report(
        tmp_path / "report.json", make_report(git_commit=commit, git_dirty=False)
    )
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=commit, repo_root=repo
    )
    assert allowed is True, reasons
    assert reasons == ()


def test_working_tree_dirty_blocks(tmp_path: Path) -> None:
    """A clean report cannot be deployed from a checkout with uncommitted work."""
    repo = _clean_git_repo(tmp_path / "repo")
    commit = _head(repo)
    path = write_report(
        tmp_path / "report.json", make_report(git_commit=commit, git_dirty=False)
    )
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=commit, repo_root=repo
    )
    assert allowed is True, reasons

    # An untracked file makes the tree dirty even though nothing is staged.
    (repo / "extra_source.py").write_text("# uncommitted\n", encoding="utf-8")
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=commit, repo_root=repo
    )
    assert allowed is False
    assert any(reason.startswith("working_tree_dirty") for reason in reasons)

    # A modified tracked file is equally unattributable.
    (repo / "extra_source.py").unlink()
    (repo / "README.md").write_text("edited\n", encoding="utf-8")
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=commit, repo_root=repo
    )
    assert allowed is False
    assert any(reason.startswith("working_tree_dirty") for reason in reasons)


def test_allow_dirty_is_not_wired_to_the_cli() -> None:
    """I4: the CLI has no dirty/force bypass flag."""
    from ops.deploy_gate import build_parser

    parser = build_parser()
    # `--force` exists ONLY so the CLI can refuse it with exit code 2; it is
    # hidden from help and is never a bypass. No dirty-report flag exists at all.
    assert "--allow-dirty" not in parser._option_string_actions
    help_text = parser.format_help()
    assert "--allow-dirty" not in help_text
    assert "--force" not in help_text.split("options:", 1)[-1]
    with pytest.raises(SystemExit):
        parser.parse_args(["--report", "x.json", "--allow-dirty"])


def test_working_tree_check_fails_closed_outside_git(tmp_path: Path) -> None:
    from ops.deploy_gate import check_working_tree_clean

    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()
    clean, detail = check_working_tree_clean(not_a_repo)
    assert clean is False
    assert "git status" in detail

    clean, detail = check_working_tree_clean(tmp_path / "does-not-exist")
    assert clean is False
    assert "git status" in detail


def test_cli_exit_codes(tmp_path: Path) -> None:
    # The CLI always evaluates the clean-tree rule, so point it at a clean
    # throwaway checkout instead of the (possibly dirty) suite checkout.
    repo = _clean_git_repo(tmp_path / "cli-repo")
    commit = _head(repo)
    good = write_report(
        tmp_path / "good.json", make_report(git_commit=commit)
    )
    args = ["--report", str(good), "--repo-root", str(repo)]
    assert deploy_gate_main(args) == 0

    bad_report = make_report(git_commit=commit)
    bad_report["paired_comparisons"]["V1_vs_V0"]["paired_delta_bps"] = -1.0
    bad_report["paired_comparisons"]["V1_vs_V0"]["ci_95_low"] = -2.0
    bad = write_report(tmp_path / "bad.json", bad_report)
    assert deploy_gate_main(["--report", str(bad), "--repo-root", str(repo)]) == 1

    dirty_report = make_report(git_commit=commit, git_dirty=True)
    dirty = write_report(tmp_path / "dirty.json", dirty_report)
    assert deploy_gate_main(["--report", str(dirty), "--repo-root", str(repo)]) == 1


def test_current_head_allows_without_expected_commit(tmp_path: Path) -> None:
    from src.ablation import git_commit_info

    info = git_commit_info()
    if not info.get("git_available"):
        pytest.skip("not running inside a git checkout")
    path = write_report(
        tmp_path / "report.json", make_report(git_commit=info["git_commit"])
    )
    allowed, reasons = evaluate_deploy_gate(path, allow_dirty=True)
    assert allowed is True, reasons


def test_ancestor_report_commit_allows_for_expected_deployed_commit(
    tmp_path: Path,
) -> None:
    from src.ablation import PROJECT_ROOT

    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD~1"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git unavailable")
    ancestor = result.stdout.strip()
    deployed = head.stdout.strip()
    if result.returncode != 0 or head.returncode != 0 or len(ancestor) < 7:
        pytest.skip("no ancestor commit available")
    path = write_report(
        tmp_path / "report.json", make_report(git_commit=ancestor)
    )
    allowed, reasons = evaluate_deploy_gate(
        path, expected_commit=deployed, allow_dirty=True
    )
    assert allowed is True, reasons


def test_ancestor_commit_allows_without_expected_commit(tmp_path: Path) -> None:
    from src.ablation import PROJECT_ROOT

    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD~1"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git unavailable")
    ancestor = result.stdout.strip()
    if result.returncode != 0 or len(ancestor) < 7:
        pytest.skip("no ancestor commit available")
    path = write_report(
        tmp_path / "report.json", make_report(git_commit=ancestor)
    )
    allowed, reasons = evaluate_deploy_gate(path, allow_dirty=True)
    assert allowed is True, reasons
