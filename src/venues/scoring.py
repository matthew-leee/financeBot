"""Paper calibration scoring for Polymarket gym (SPEC-W6-01).

Scores every resolved binary position on Brier, log-loss, skill and
paper PnL.  Model and market probabilities are YES probabilities and
``outcome`` is the YES outcome; for a NO position the PnL uses the
effective NO outcome ``1 - outcome`` while Brier and log-loss compare
YES probabilities against the YES outcome.  The SQLite ledger is
append-only (WAL, immediate transactions, triggers that abort updates
and deletes) and idempotent by ``(market_id, score_version)``.
"""

from __future__ import annotations

import hashlib
import math
import numbers
import random
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

SCORE_VERSION = "1.0.0"
MIN_CONTRACTS_FOR_CLAIM = 30

_EPS = 1e-6
_GENESIS = "0" * 64


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, numbers.Real)
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _require_finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def _require_probability(value: Any, field: str) -> float:
    number = _require_finite_number(value, field)
    if not 0.0 <= number <= 1.0:
        raise ValueError(f"{field} must be between 0.0 and 1.0 inclusive")
    return number


def _require_nonneg(value: Any, field: str) -> float:
    number = _require_finite_number(value, field)
    if number < 0.0:
        raise ValueError(f"{field} must be non-negative")
    return number


def _normalize_utc(value: Any, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class ContractScore:
    market_id: str
    model_prob: float
    market_prob_at_entry: float
    outcome: int
    brier_model: float
    brier_market: float
    log_loss_model: float
    log_loss_market: float
    brier_skill: float
    paper_pnl: float
    fees: float
    intel_cost: float
    resolved_at: datetime
    score_version: str = SCORE_VERSION
    side: Literal["YES", "NO"] = "YES"

    def __post_init__(self) -> None:
        if not isinstance(self.market_id, str) or not self.market_id.strip():
            raise ValueError("market_id must be a non-empty string")
        for name in ("model_prob", "market_prob_at_entry"):
            object.__setattr__(self, name, _require_probability(getattr(self, name), name))
        if isinstance(self.outcome, bool) or self.outcome not in (0, 1):
            raise ValueError("outcome must be 0 or 1")
        object.__setattr__(self, "outcome", int(self.outcome))
        for name in (
            "brier_model",
            "brier_market",
            "log_loss_model",
            "log_loss_market",
            "brier_skill",
            "paper_pnl",
            "fees",
            "intel_cost",
        ):
            value = _require_finite_number(getattr(self, name), name)
            object.__setattr__(self, name, value)
        if self.fees < 0.0 or self.intel_cost < 0.0:
            raise ValueError("fees and intel_cost must be non-negative")
        object.__setattr__(self, "resolved_at", _normalize_utc(self.resolved_at, "resolved_at"))
        if not isinstance(self.score_version, str) or not self.score_version.strip():
            raise ValueError("score_version must be a non-empty string")
        if self.side not in ("YES", "NO"):
            raise ValueError("side must be 'YES' or 'NO'")


@dataclass(frozen=True)
class ScoreSummary:
    n: int
    mean_brier_model: float
    mean_brier_market: float
    mean_log_loss_model: float
    mean_log_loss_market: float
    brier_skill: float
    total_paper_pnl: float
    total_fees: float
    total_intel_cost: float
    ci_low: float
    ci_high: float
    sufficient_sample: bool
    verdict: str

    def __post_init__(self) -> None:
        if isinstance(self.n, bool) or not isinstance(self.n, int) or self.n < 0:
            raise ValueError("n must be a non-negative integer")
        for name in (
            "mean_brier_model",
            "mean_brier_market",
            "mean_log_loss_model",
            "mean_log_loss_market",
            "brier_skill",
            "total_paper_pnl",
            "total_fees",
            "total_intel_cost",
            "ci_low",
            "ci_high",
        ):
            object.__setattr__(self, name, _require_finite_number(getattr(self, name), name))
        if not isinstance(self.sufficient_sample, bool):
            raise ValueError("sufficient_sample must be a bool")
        if not isinstance(self.verdict, str) or not self.verdict.strip():
            raise ValueError("verdict must be a non-empty string")


def score_contract(
    *,
    market_id: str,
    model_prob: float,
    market_prob_at_entry: float,
    outcome: int,
    contracts: float,
    entry_vwap: float,
    fees: float,
    intel_cost: float,
    resolved_at: datetime,
    side: Literal["YES", "NO"] = "YES",
    score_version: str = SCORE_VERSION,
) -> ContractScore:
    if not isinstance(market_id, str) or not market_id.strip():
        raise ValueError("market_id must be a non-empty string")
    p = _require_probability(model_prob, "model_prob")
    m = _require_probability(market_prob_at_entry, "market_prob_at_entry")
    if isinstance(outcome, bool) or outcome not in (0, 1):
        raise ValueError("outcome must be 0 or 1")
    y = int(outcome)
    n_contracts = _require_finite_number(contracts, "contracts")
    if n_contracts < 0.0:
        raise ValueError("contracts must be non-negative")
    vwap = _require_finite_number(entry_vwap, "entry_vwap")
    if not 0.0 <= vwap <= 1.0:
        raise ValueError("entry_vwap must be between 0.0 and 1.0 inclusive")
    fee_value = _require_nonneg(fees, "fees")
    intel_value = _require_nonneg(intel_cost, "intel_cost")
    resolved = _normalize_utc(resolved_at, "resolved_at")
    if side not in ("YES", "NO"):
        raise ValueError("side must be 'YES' or 'NO'")
    if not isinstance(score_version, str) or not score_version.strip():
        raise ValueError("score_version must be a non-empty string")

    brier_model = (p - y) ** 2
    brier_market = (m - y) ** 2
    p_clip = min(1.0 - _EPS, max(_EPS, p))
    m_clip = min(1.0 - _EPS, max(_EPS, m))
    log_loss_model = -(y * math.log(p_clip) + (1 - y) * math.log(1.0 - p_clip))
    log_loss_market = -(y * math.log(m_clip) + (1 - y) * math.log(1.0 - m_clip))
    skill = 0.0 if brier_market == 0.0 else 1.0 - brier_model / brier_market
    eff_outcome = y if side == "YES" else (1 - y)
    pnl = n_contracts * (eff_outcome - vwap) - fee_value - intel_value
    return ContractScore(
        market_id=market_id,
        model_prob=p,
        market_prob_at_entry=m,
        outcome=y,
        brier_model=brier_model,
        brier_market=brier_market,
        log_loss_model=log_loss_model,
        log_loss_market=log_loss_market,
        brier_skill=skill,
        paper_pnl=pnl,
        fees=fee_value,
        intel_cost=intel_value,
        resolved_at=resolved,
        score_version=score_version,
        side=side,
    )


def aggregate_scores(
    scores: Sequence[ContractScore],
    *,
    bootstrap: int = 2000,
    seed: int = 42,
) -> ScoreSummary:
    if isinstance(scores, (str, bytes)):
        raise ValueError("scores must be a sequence of ContractScore")
    try:
        items = tuple(scores)
    except TypeError as exc:
        raise ValueError("scores must be a sequence of ContractScore") from exc
    for item in items:
        if not isinstance(item, ContractScore):
            raise ValueError("scores must contain only ContractScore")
    if isinstance(bootstrap, bool) or not isinstance(bootstrap, int) or bootstrap < 1:
        raise ValueError("bootstrap must be a positive integer")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")

    n = len(items)
    if n == 0:
        return ScoreSummary(
            n=0,
            mean_brier_model=0.0,
            mean_brier_market=0.0,
            mean_log_loss_model=0.0,
            mean_log_loss_market=0.0,
            brier_skill=0.0,
            total_paper_pnl=0.0,
            total_fees=0.0,
            total_intel_cost=0.0,
            ci_low=0.0,
            ci_high=0.0,
            sufficient_sample=False,
            verdict="insufficient_evidence",
        )

    mean_brier_model = math.fsum(s.brier_model for s in items) / n
    mean_brier_market = math.fsum(s.brier_market for s in items) / n
    mean_log_loss_model = math.fsum(s.log_loss_model for s in items) / n
    mean_log_loss_market = math.fsum(s.log_loss_market for s in items) / n
    total_pnl = math.fsum(s.paper_pnl for s in items)
    total_fees = math.fsum(s.fees for s in items)
    total_intel = math.fsum(s.intel_cost for s in items)
    skill = 0.0 if mean_brier_market == 0.0 else 1.0 - mean_brier_model / mean_brier_market

    if n == 1:
        ci_low = skill
        ci_high = skill
    else:
        rng = random.Random(seed)
        samples: list[float] = []
        for _ in range(bootstrap):
            bm = 0.0
            bk = 0.0
            for _ in range(n):
                picked = items[rng.randrange(n)]
                bm += picked.brier_model
                bk += picked.brier_market
            bm /= n
            bk /= n
            samples.append(0.0 if bk == 0.0 else 1.0 - bm / bk)
        samples.sort()
        lo_idx = int(0.025 * bootstrap)
        hi_idx = int(0.975 * bootstrap)
        lo_idx = min(max(lo_idx, 0), bootstrap - 1)
        hi_idx = min(max(hi_idx, 0), bootstrap - 1)
        ci_low = samples[lo_idx]
        ci_high = samples[hi_idx]

    sufficient = n >= MIN_CONTRACTS_FOR_CLAIM
    verdict = "sufficient_evidence" if sufficient else "insufficient_evidence"
    return ScoreSummary(
        n=n,
        mean_brier_model=mean_brier_model,
        mean_brier_market=mean_brier_market,
        mean_log_loss_model=mean_log_loss_model,
        mean_log_loss_market=mean_log_loss_market,
        brier_skill=skill,
        total_paper_pnl=total_pnl,
        total_fees=total_fees,
        total_intel_cost=total_intel,
        ci_low=ci_low,
        ci_high=ci_high,
        sufficient_sample=sufficient,
        verdict=verdict,
    )


class PolymarketScoringLedger:
    def __init__(self, db_path: str | Path) -> None:
        if isinstance(db_path, (str, bytes)):
            if not str(db_path).strip():
                raise ValueError("db_path must be a non-empty path")
            location = Path(db_path)
        else:
            try:
                location = Path(db_path)
            except TypeError as exc:
                raise TypeError("db_path must be a path") from exc
        if not location.name:
            raise ValueError("db_path must name a file")
        if location.exists() and not location.is_file():
            raise ValueError("db_path is not a file")
        location.parent.mkdir(parents=True, exist_ok=True)
        self._path = location
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(str(location), isolation_level=None, check_same_thread=False)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS scores ("
                "market_id TEXT NOT NULL, "
                "model_prob REAL NOT NULL, "
                "market_prob_at_entry REAL NOT NULL, "
                "outcome INTEGER NOT NULL, "
                "brier_model REAL NOT NULL, "
                "brier_market REAL NOT NULL, "
                "log_loss_model REAL NOT NULL, "
                "log_loss_market REAL NOT NULL, "
                "brier_skill REAL NOT NULL, "
                "paper_pnl REAL NOT NULL, "
                "fees REAL NOT NULL, "
                "intel_cost REAL NOT NULL, "
                "resolved_at TEXT NOT NULL, "
                "score_version TEXT NOT NULL, "
                "side TEXT NOT NULL, "
                "PRIMARY KEY (market_id, score_version)"
                ")"
            )
            self._conn.execute(
                "CREATE TRIGGER IF NOT EXISTS scores_no_update "
                "BEFORE UPDATE ON scores BEGIN "
                "SELECT RAISE(ABORT, 'scores are append-only: updates rejected'); "
                "END"
            )
            self._conn.execute(
                "CREATE TRIGGER IF NOT EXISTS scores_no_delete "
                "BEFORE DELETE ON scores BEGIN "
                "SELECT RAISE(ABORT, 'scores are append-only: deletes rejected'); "
                "END"
            )
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass
            raise

    @property
    def db_path(self) -> Path:
        return self._path

    def _row_to_score(self, row: sqlite3.Row) -> ContractScore:
        resolved_raw = row["resolved_at"]
        try:
            resolved = datetime.fromisoformat(resolved_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("stored resolved_at is corrupt") from exc
        if resolved.tzinfo is None or resolved.utcoffset() is None:
            raise ValueError("stored resolved_at is naive")
        return ContractScore(
            market_id=row["market_id"],
            model_prob=float(row["model_prob"]),
            market_prob_at_entry=float(row["market_prob_at_entry"]),
            outcome=int(row["outcome"]),
            brier_model=float(row["brier_model"]),
            brier_market=float(row["brier_market"]),
            log_loss_model=float(row["log_loss_model"]),
            log_loss_market=float(row["log_loss_market"]),
            brier_skill=float(row["brier_skill"]),
            paper_pnl=float(row["paper_pnl"]),
            fees=float(row["fees"]),
            intel_cost=float(row["intel_cost"]),
            resolved_at=resolved,
            score_version=row["score_version"],
            side=row["side"],
        )

    @staticmethod
    def _scores_equal(a: ContractScore, b: ContractScore) -> bool:
        if a.market_id != b.market_id:
            return False
        if a.outcome != b.outcome or a.side != b.side or a.score_version != b.score_version:
            return False
        for name in (
            "model_prob",
            "market_prob_at_entry",
            "brier_model",
            "brier_market",
            "log_loss_model",
            "log_loss_market",
            "brier_skill",
            "paper_pnl",
            "fees",
            "intel_cost",
        ):
            av = getattr(a, name)
            bv = getattr(b, name)
            if not math.isclose(av, bv, rel_tol=0.0, abs_tol=1e-12):
                return False
        if a.resolved_at.astimezone(timezone.utc) != b.resolved_at.astimezone(timezone.utc):
            return False
        return True

    def insert(self, score: ContractScore) -> bool:
        if not isinstance(score, ContractScore):
            raise ValueError("score must be a ContractScore")
        with self._lock:
            if self._closed:
                raise ValueError("ledger is closed")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "SELECT market_id, model_prob, market_prob_at_entry, outcome, "
                    "brier_model, brier_market, log_loss_model, log_loss_market, "
                    "brier_skill, paper_pnl, fees, intel_cost, resolved_at, "
                    "score_version, side FROM scores WHERE market_id = ? AND score_version = ?",
                    (score.market_id, score.score_version),
                )
                row = cur.fetchone()
                if row is not None:
                    # Build ContractScore from row without Row overhead.
                    try:
                        resolved = datetime.fromisoformat(row[12])
                    except (TypeError, ValueError) as exc:
                        self._conn.execute("ROLLBACK")
                        raise ValueError("stored resolved_at is corrupt") from exc
                    existing = ContractScore(
                        market_id=row[0],
                        model_prob=float(row[1]),
                        market_prob_at_entry=float(row[2]),
                        outcome=int(row[3]),
                        brier_model=float(row[4]),
                        brier_market=float(row[5]),
                        log_loss_model=float(row[6]),
                        log_loss_market=float(row[7]),
                        brier_skill=float(row[8]),
                        paper_pnl=float(row[9]),
                        fees=float(row[10]),
                        intel_cost=float(row[11]),
                        resolved_at=resolved,
                        score_version=row[13],
                        side=row[14],
                    )
                    if self._scores_equal(existing, score):
                        self._conn.execute("COMMIT")
                        return False
                    self._conn.execute("ROLLBACK")
                    raise ValueError(
                        f"conflicting payload for (market_id, score_version)=({score.market_id!r}, {score.score_version!r})"
                    )
                self._conn.execute(
                    "INSERT INTO scores (market_id, model_prob, market_prob_at_entry, outcome, "
                    "brier_model, brier_market, log_loss_model, log_loss_market, brier_skill, "
                    "paper_pnl, fees, intel_cost, resolved_at, score_version, side) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        score.market_id,
                        float(score.model_prob),
                        float(score.market_prob_at_entry),
                        int(score.outcome),
                        float(score.brier_model),
                        float(score.brier_market),
                        float(score.log_loss_model),
                        float(score.log_loss_market),
                        float(score.brier_skill),
                        float(score.paper_pnl),
                        float(score.fees),
                        float(score.intel_cost),
                        score.resolved_at.astimezone(timezone.utc).isoformat(),
                        score.score_version,
                        score.side,
                    ),
                )
                self._conn.execute("COMMIT")
                return True
            except ValueError:
                raise
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    def add(self, score: ContractScore) -> bool:
        return self.insert(score)

    def record(self, score: ContractScore) -> bool:
        return self.insert(score)

    def all_scores(self) -> tuple[ContractScore, ...]:
        with self._lock:
            self._conn.row_factory = sqlite3.Row
            cur = self._conn.execute(
                "SELECT market_id, model_prob, market_prob_at_entry, outcome, "
                "brier_model, brier_market, log_loss_model, log_loss_market, "
                "brier_skill, paper_pnl, fees, intel_cost, resolved_at, "
                "score_version, side FROM scores ORDER BY market_id, score_version"
            )
            return tuple(self._row_to_score(r) for r in cur.fetchall())

    def count(self) -> int:
        with self._lock:
            cur = self._conn.execute("SELECT COUNT(*) FROM scores")
            return int(cur.fetchone()[0])

    def summary(self, *, bootstrap: int = 2000, seed: int = 42) -> ScoreSummary:
        return aggregate_scores(self.all_scores(), bootstrap=bootstrap, seed=seed)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._conn.close()
            except Exception:
                pass
            self._closed = True

    def __enter__(self) -> "PolymarketScoringLedger":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


__all__ = [
    "MIN_CONTRACTS_FOR_CLAIM",
    "SCORE_VERSION",
    "ContractScore",
    "PolymarketScoringLedger",
    "ScoreSummary",
    "aggregate_scores",
    "score_contract",
]
