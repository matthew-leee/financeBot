"""Deployment gate: no ablation artifact, no deploy (SPEC-W2-09).

This module is intentionally boring and read-only. It never rewrites the report,
never creates a "passed" marker, and has no bypass flag: SPEC-W2-09 I4 says a
break-glass decision belongs in the operator runbook, not in CI.

Checks (all must pass):

1. The report exists, is readable, and is valid JSON.
2. ``evidence_valid is True`` and the recorded cost inputs are not an all-zero
   model (a zero-cost run cannot support a profitability claim).
3. The paired-ablation consistency fields are EXPLICITLY true. A malformed
   report that simply omits them fails closed:

   * ``window_consistent`` (or ``identical_windows``) ->
     ``missing_or_false_window_consistency``;
   * ``symbols_consistent`` -> ``missing_or_false_symbol_consistency``;
   * at least one of ``cost_model_shared``,
     ``cost_model_shared_across_variants`` or ``cost_model_shared_instance``
     (top-level or inside ``consistency``) present and True, AND every present
     alias true -> ``missing_or_false_cost_model_sharing``. A contradictory
     pair (``cost_model_shared=True`` + ``cost_model_shared_instance=False``)
     is rejected; an instance-only True satisfies the check.

4. Provenance is CLEAN (SPEC-W2-09 I5). The report must record
   ``git_dirty is False`` (``git_dirty_report``) AND the checkout the gate runs
   in must have a clean working tree (``working_tree_dirty``). A dirty tree
   cannot be attributed to the commit the report names, so its evidence is not
   deployable. There is no CLI bypass (see I4): ``evaluate_deploy_gate`` exposes
   ``allow_dirty`` for archived-artifact evaluation in tests/CI only.
5. The report's ``git_commit`` is a real commit and is either the explicitly
   expected commit or the current HEAD / an ancestor of HEAD.
6. The symbol set is non-empty and matches ``expected_symbols`` when supplied.
7. V0, V1 and V2 each have ``trade_count >= min_trades``
   (``config.MIN_TRADES_FOR_CLAIM`` by default).
8. ``V1_vs_V0`` and ``V2_vs_V1`` are available, non-negative, and their paired
   bootstrap CI lower bound is >= 0. If ``target_variant == "V3"``, V3 must be
   available and ``V3_vs_V2`` must satisfy the same test.
9. OPTIONAL (SPEC-W6-04): when ``--decision-record`` is supplied, the Wave 6
   decision record must parse, carry ``PROMOTE`` or ``STAY_SOAK``, and match the
   candidate's commit and ablation hash.  The check is read-only and is absent
   from the legacy path when the flag is omitted.

CLI::

    .venv/bin/python ops/deploy_gate.py --report artifacts/ablation/latest/report.json
    .venv/bin/python ops/deploy_gate.py --report report.json \
        --decision-record artifacts/research/W6-decision.md

Exit codes: ``0`` allowed, ``1`` blocked, ``2`` invalid invocation or ``--force``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

# Running ``python ops/deploy_gate.py`` puts ``ops/`` on sys.path, not the repo
# root. Add the root once so ``import config`` works in the documented CLI form
# as well as when imported as ``ops.deploy_gate`` from tests.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config

__all__ = [
    "evaluate_deploy_gate",
    "check_working_tree_clean",
    "main",
    "build_parser",
]

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REQUIRED_VARIANTS: tuple[str, ...] = ("V0", "V1", "V2")
_UNAVAILABLE_STATUSES = frozenset({"unavailable", "not_run", "missing", "error", "failed"})


class _GateInputError(ValueError):
    """Malformed report/invocation; converted to a readable block reason."""


def _canonical_symbols(value: Iterable[str] | str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raw = value.split(",")
    else:
        raw = list(value)
    result: list[str] = []
    for item in raw:
        text = str(item).strip().upper()
        if text and text not in result:
            result.append(text)
    return tuple(result)


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA_RE.fullmatch(value.strip()))


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value.strip()))


def _commits_match(left: Any, right: Any) -> bool:
    """Compare full or abbreviated SHAs (at least 7 hex chars)."""
    if not (_is_sha(left) and _is_sha(right)):
        return False
    a = str(left).strip().lower()
    b = str(right).strip().lower()
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 7 and longer.startswith(shorter)


def _run_git(args: list[str], repo_root: Path) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _head_sha(repo_root: Path) -> str | None:
    result = _run_git(["rev-parse", "HEAD"], repo_root)
    if result is None or result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha if _is_sha(sha) else None


def _is_ancestor(commit: str, head: str, repo_root: Path) -> bool:
    if not (_is_sha(commit) and _is_sha(head)):
        return False
    result = _run_git(["merge-base", "--is-ancestor", commit, head], repo_root)
    return result is not None and result.returncode == 0


def check_working_tree_clean(
    repo_root: str | Path | None = None,
) -> tuple[bool, str]:
    """Read-only check that a checkout has NO staged/unstaged/untracked changes.

    Returns ``(clean, detail)``. An unavailable or failing git query returns
    ``(False, reason)``: unverifiable provenance fails CLOSED (SPEC-W2-09 I5).
    ``--untracked-files=normal`` is explicit so a new, unstaged source file
    counts as dirt -- otherwise an uncommitted ablation/report script could
    change the numbers while the tree still looked clean.
    """
    root = Path(repo_root).resolve() if repo_root is not None else PROJECT_ROOT
    result = _run_git(["status", "--porcelain", "--untracked-files=normal"], root)
    if result is None:
        return False, "git status could not be executed (git unavailable?)"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:200]
        return False, f"git status failed (rc={result.returncode}): {detail}"
    changes = [line for line in result.stdout.splitlines() if line.strip()]
    if changes:
        preview = "; ".join(changes[:5])
        return (
            False,
            f"{len(changes)} uncommitted path(s) in {root}: {preview}",
        )
    return True, f"clean working tree at {root}"


def _explicit_true(
    document: dict[str, Any], keys: tuple[str, ...]
) -> tuple[bool, str]:
    """True only when at least one alias is present AND every present alias is True."""
    present = [key for key in keys if key in document]
    if not present:
        return False, f"none of {list(keys)} present"
    for key in present:
        if document.get(key) is not True:
            return False, f"{key}={document.get(key)!r}"
    return True, ",".join(present)


_COST_MODEL_SHARING_KEYS: tuple[str, ...] = (
    "cost_model_shared",
    "cost_model_shared_across_variants",
    "cost_model_shared_instance",
)


def _explicit_true_cost_model_sharing(document: dict[str, Any]) -> tuple[bool, str]:
    """Every present shared-cost-model marker (top-level OR nested) must be True.

    SPEC-W2-09 requires ONE CostModel instance across every arm. Reports have
    used three alias names over time and may also nest the markers under
    ``consistency``. The gate therefore requires:

    * at least one alias present in either scope, AND
    * every present alias in either scope literally ``True``.

    A contradictory report (``cost_model_shared=True`` but
    ``cost_model_shared_instance=False``) must fail closed instead of passing on
    whichever alias happens to be checked first. An instance-only True is
    accepted because it is the strongest form of the same claim.
    """
    occurrences: list[tuple[str, Any]] = []
    for key in _COST_MODEL_SHARING_KEYS:
        if key in document:
            occurrences.append((key, document.get(key)))
    nested = document.get("consistency")
    if isinstance(nested, dict):
        for key in _COST_MODEL_SHARING_KEYS:
            if key in nested:
                occurrences.append((f"consistency.{key}", nested.get(key)))
    if not occurrences:
        return (
            False,
            f"none of {list(_COST_MODEL_SHARING_KEYS)} present at top level "
            "or inside consistency",
        )
    for name, value in occurrences:
        if value is not True:
            return False, f"{name}={value!r}"
    return True, ",".join(name for name, _value in occurrences)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _load_report(report_path: Path) -> dict[str, Any]:
    if not report_path.exists():
        raise _GateInputError(f"report does not exist: {report_path}")
    if not report_path.is_file():
        raise _GateInputError(f"report path is not a regular file: {report_path}")
    try:
        text = report_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _GateInputError(f"report is not readable: {report_path}: {exc}") from exc
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _GateInputError(f"report is not valid JSON: {report_path}: {exc}") from exc
    if not isinstance(document, dict):
        raise _GateInputError("report root must be a JSON object")
    return document


def _variant_metrics(document: dict[str, Any], variant: str) -> tuple[dict[str, Any] | None, str | None]:
    variants = document.get("variants")
    if not isinstance(variants, dict):
        return None, "report is missing the 'variants' object"
    entry = variants.get(variant)
    if not isinstance(entry, dict):
        return None, f"report is missing variant {variant}"
    status = str(entry.get("status", "ok")).strip().lower()
    if status in _UNAVAILABLE_STATUSES:
        return None, f"{variant} is {status}: {entry.get('reason', 'no reason recorded')}"
    metrics = entry.get("metrics")
    if not isinstance(metrics, dict):
        # A few synthetic reports store metrics directly on the variant entry.
        metrics = entry if "trade_count" in entry or "total_trades" in entry else None
    if not isinstance(metrics, dict):
        return None, f"{variant} has no metrics object"
    return metrics, None


def _trade_count(metrics: dict[str, Any]) -> int | None:
    for key in ("trade_count", "total_trades"):
        value = metrics.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            return int(value)
    return None


def _paired_check(
    document: dict[str, Any],
    label: str,
    reasons: list[str],
) -> None:
    paired = document.get("paired_comparisons")
    if not isinstance(paired, dict):
        reasons.append(f"{label}: report is missing 'paired_comparisons'")
        return
    entry = paired.get(label)
    if not isinstance(entry, dict):
        reasons.append(f"{label}: comparison is missing")
        return
    if entry.get("available") is False:
        reasons.append(f"{label}: unavailable ({entry.get('reason', 'no reason recorded')})")
        return
    delta = _number(entry.get("paired_delta_bps"))
    ci_low = _number(entry.get("ci_95_low"))
    if delta is None:
        reasons.append(f"{label}: paired_delta_bps is missing or non-numeric")
    elif delta < 0.0:
        reasons.append(f"{label}: paired_delta_bps={delta:.6f} is negative")
    if ci_low is None:
        reasons.append(f"{label}: ci_95_low is missing or non-numeric")
    elif ci_low < 0.0:
        reasons.append(f"{label}: ci_95_low={ci_low:.6f} is below 0")


def evaluate_deploy_gate(
    report_path: str | Path,
    *,
    expected_commit: str | None = None,
    expected_symbols: Iterable[str] | None = None,
    min_trades: int = config.MIN_TRADES_FOR_CLAIM,
    target_variant: str = "V2",
    allow_dirty: bool = False,
    repo_root: str | Path | None = None,
    decision_record_path: str | Path | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Return ``(allowed, reasons)`` for deploying against ``report_path``.

    The function is READ-ONLY (SPEC-W2-09 I3): it opens the report for reading and
    runs only read-only git queries. It never rewrites, touches, or re-signs the
    artifact. ``reasons`` is empty when ``allowed`` is True.

    ``allow_dirty`` exists ONLY so a test (or a CI job evaluating an archived
    artifact against a checkout it does not own) can skip the two worktree
    checks. It is deliberately NOT wired to the CLI: SPEC-W2-09 I4 says a
    break-glass deploy is an operator decision in OPERATIONS.md section 7, never
    a flag. The default -- what the CLI always uses -- is ``False``.

    ``decision_record_path`` is the additive SPEC-W6-04 check. When it is
    ``None`` (the default) every existing behavior is unchanged.
    """
    reasons: list[str] = []
    path = Path(report_path)
    root = Path(repo_root).resolve() if repo_root is not None else PROJECT_ROOT

    if isinstance(min_trades, bool) or not isinstance(min_trades, int) or min_trades < 1:
        return False, (f"min_trades must be a positive integer, got {min_trades!r}",)

    target = str(target_variant).strip().upper()
    if target not in {"V0", "V1", "V2", "V3"}:
        return False, (f"target_variant must be V0..V3, got {target_variant!r}",)

    try:
        document = _load_report(path)
    except _GateInputError as exc:
        return False, (str(exc),)

    # 1b. Optional Wave 6 decision record (SPEC-W6-04). This is additive: when
    #     no path is supplied the gate behaves exactly as it did in Wave 2.
    if decision_record_path is not None:
        from ops.final_decision import load_decision_record

        try:
            decision = load_decision_record(decision_record_path)
        except (TypeError, ValueError) as exc:
            reasons.append(f"decision_record_unreadable: {exc}")
        else:
            verdict = decision.get("verdict")
            if verdict not in {"PROMOTE", "STAY_SOAK"}:
                reasons.append(
                    "decision_record_verdict: Wave 6 verdict must be PROMOTE or "
                    f"STAY_SOAK to deploy, got {verdict!r}"
                )
            if not _commits_match(decision.get("git_commit"), document.get("git_commit")):
                reasons.append(
                    "decision_record_commit_mismatch: decision record git_commit "
                    f"{decision.get('git_commit')!r} does not match ablation report "
                    f"{document.get('git_commit')!r}"
                )
            record_hash = decision.get("ablation_report_sha256")
            if not _is_sha256(record_hash):
                reasons.append(
                    "decision_record_ablation_sha256: missing or not a 64-hex SHA-256"
                )
            else:
                try:
                    file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError as exc:
                    reasons.append(
                        f"decision_record_ablation_sha256: cannot hash candidate: {exc}"
                    )
                else:
                    candidates = {file_hash}
                    reported = document.get("reproducibility_sha256")
                    if _is_sha256(reported):
                        candidates.add(str(reported).strip().lower())
                    if str(record_hash).strip().lower() not in candidates:
                        reasons.append(
                            "decision_record_ablation_sha256_mismatch: decision "
                            "record hash does not match the candidate ablation report"
                        )

    # 2. Evidence validity / zero-cost veto.
    if document.get("evidence_valid") is not True:
        reasons.append("evidence_valid is not True (zero-cost or invalid report)")
    cost_inputs = document.get("cost_inputs")
    if not isinstance(cost_inputs, dict):
        reasons.append("report is missing cost_inputs")
    else:
        if cost_inputs.get("is_zero_cost") is True:
            reasons.append("cost_inputs.is_zero_cost is True (zero-cost evidence)")
        if cost_inputs.get("evidence_valid") is False:
            reasons.append("cost_inputs.evidence_valid is False")
    # 3. Paired-ablation consistency fields must be EXPLICITLY true. Checking
    #    only "if the key happens to exist" lets a malformed report fail OPEN.
    window_ok, window_detail = _explicit_true(
        document, ("window_consistent", "identical_windows")
    )
    if not window_ok:
        reasons.append(
            "missing_or_false_window_consistency: every arm must be replayed on "
            f"the identical data window ({window_detail})"
        )
    symbols_ok, symbols_detail = _explicit_true(document, ("symbols_consistent",))
    if not symbols_ok:
        reasons.append(
            "missing_or_false_symbol_consistency: every arm must be replayed on "
            f"the identical symbol set ({symbols_detail})"
        )
    cost_ok, cost_detail = _explicit_true_cost_model_sharing(document)
    if not cost_ok:
        reasons.append(
            "missing_or_false_cost_model_sharing: every arm must use ONE "
            f"CostModel instance ({cost_detail})"
        )

    # 4. Provenance (SPEC-W2-09 I5): a dirty report or a dirty checkout is not
    #    attributable to the recorded commit, so its evidence is not deployable.
    if not allow_dirty:
        if document.get("git_dirty") is not False:
            reasons.append(
                "git_dirty_report: report was not generated from a clean committed "
                f"tree (git_dirty={document.get('git_dirty')!r}); regenerate the "
                "evidence from the clean committed candidate"
            )
        tree_clean, tree_detail = check_working_tree_clean(root)
        if not tree_clean:
            reasons.append(f"working_tree_dirty: {tree_detail}")

    # 5. Commit identity: explicit expected commit, else HEAD/ancestor.
    report_commit = document.get("git_commit")
    if not _is_sha(report_commit):
        reasons.append(
            f"git_commit is missing or not a valid commit SHA: {report_commit!r}"
        )
    else:
        report_commit = str(report_commit).strip()
        if expected_commit is not None:
            expected_text = str(expected_commit).strip()
            if expected_text.upper() == "HEAD":
                expected_text = _head_sha(root) or expected_text
            if not _is_sha(expected_text):
                reasons.append(
                    f"expected_commit is not a valid commit SHA: {expected_commit!r}"
                )
            elif not _commits_match(
                report_commit, expected_text
            ) and not _is_ancestor(report_commit, expected_text, root):
                # The deployed commit may be newer than the evidence commit;
                # the spec accepts the report commit only when it is equal to
                # or an ancestor of the deployed commit.
                reasons.append(
                    "report git_commit does not match expected_commit and is not "
                    f"its ancestor ({report_commit} vs {expected_text})"
                )
        else:
            head = _head_sha(root)
            if head is None:
                reasons.append(
                    "cannot determine current HEAD; pass --expected-commit explicitly"
                )
            elif not _commits_match(report_commit, head) and not _is_ancestor(
                report_commit, head, root
            ):
                reasons.append(
                    "report git_commit is not HEAD or an ancestor of HEAD "
                    f"({report_commit} vs HEAD {head}); the evidence is stale or "
                    "belongs to another checkout"
                )

    # 6. Symbol set consistency (I2).
    raw_symbols = document.get("symbols")
    report_symbols: tuple[str, ...] = ()
    if not isinstance(raw_symbols, (list, tuple)) or not raw_symbols:
        reasons.append("report symbols must be a non-empty list")
    else:
        report_symbols = _canonical_symbols(raw_symbols)
        if len(report_symbols) != len(raw_symbols):
            reasons.append("report symbols contain blank/duplicate entries")
    expected = _canonical_symbols(expected_symbols)
    if expected_symbols is not None:
        if not expected:
            reasons.append("expected_symbols is empty")
        elif set(expected) != set(report_symbols):
            missing = sorted(set(expected) - set(report_symbols))
            extra = sorted(set(report_symbols) - set(expected))
            reasons.append(
                "symbol set mismatch (I2): "
                f"missing_from_report={missing} extra_in_report={extra}"
            )

    # 7. Trade counts for every compared arm.
    compared = list(_REQUIRED_VARIANTS)
    if target == "V3":
        compared.append("V3")
    for variant in compared:
        metrics, error = _variant_metrics(document, variant)
        if error is not None:
            reasons.append(error)
            continue
        assert metrics is not None
        if metrics.get("sufficient_evidence") is False:
            reasons.append(
                f"{variant}: sufficient_evidence is False "
                f"(reason={metrics.get('evidence_status', 'insufficient_evidence')})"
            )
        if metrics.get("evidence_valid") is False:
            reasons.append(f"{variant}: metrics evidence_valid is False")
        count = _trade_count(metrics)
        if count is None:
            reasons.append(f"{variant}: trade_count is missing or non-integer")
        elif count < min_trades:
            reasons.append(
                f"{variant}: trade_count={count} < MIN_TRADES_FOR_CLAIM={min_trades}"
            )

    # 8. Paired comparisons on the change being deployed.
    _paired_check(document, "V1_vs_V0", reasons)
    _paired_check(document, "V2_vs_V1", reasons)
    if target == "V3":
        _paired_check(document, "V3_vs_V2", reasons)

    # Guard against a non-empty success path with an explicit failure flag.
    if document.get("sufficient_evidence") is False and not reasons:
        reasons.append("report sufficient_evidence is False")

    return (not reasons, tuple(reasons))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read the latest SPEC-W2-08 ablation report and decide whether a "
            "deploy may proceed. Read-only; no --force."
        )
    )
    parser.add_argument("--report", required=True, help="Path to report.json")
    parser.add_argument("--expected-commit", default=None)
    parser.add_argument(
        "--expected-symbols",
        default=None,
        help="Comma-separated symbol set that must match the report exactly.",
    )
    parser.add_argument(
        "--min-trades",
        type=int,
        default=config.MIN_TRADES_FOR_CLAIM,
    )
    parser.add_argument(
        "--target-variant",
        default="V2",
        choices=("V0", "V1", "V2", "V3"),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--decision-record",
        default=None,
        help=(
            "Optional Wave 6 decision record (.json or .md); when supplied its "
            "verdict, commit, and ablation hash must match this candidate."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # SPEC-W2-09 I4: a break-glass decision is an explicit operator action in
    # OPERATIONS.md section 7, never a CI flag. Refuse before reading anything.
    if args.force:
        print(
            "[deploy-gate] BLOCKED: --force is forbidden (SPEC-W2-09 I4). "
            "A break-glass deploy is an explicit operator decision recorded in "
            "OPERATIONS.md section 7, not a CLI flag.",
            file=sys.stderr,
        )
        return 2

    # Never mutate the module-level PROJECT_ROOT: a caller that passes
    # ``--repo-root`` (or a test invoking main() in-process) must not change
    # which checkout every later gate evaluation inspects.
    repo_root = Path(args.repo_root).resolve() if args.repo_root else PROJECT_ROOT

    allowed, reasons = evaluate_deploy_gate(
        args.report,
        expected_commit=args.expected_commit,
        expected_symbols=args.expected_symbols,
        min_trades=args.min_trades,
        target_variant=args.target_variant,
        # No CLI bypass exists (I4): the command line always evaluates the
        # clean-tree requirement and the report's own git_dirty flag.
        allow_dirty=False,
        repo_root=repo_root,
        decision_record_path=args.decision_record,
    )
    if allowed:
        print(f"[deploy-gate] ALLOWED: {args.report} (target={args.target_variant})")
        return 0
    print(f"[deploy-gate] BLOCKED: {args.report} (target={args.target_variant})")
    for reason in reasons:
        print(f"  - {reason}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
