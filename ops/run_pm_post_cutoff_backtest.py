"""Leakage-proof post-cutoff Polymarket backtest & paired evaluator (SPEC-W7-06k).

Evaluates ``deepseek/deepseek-v4.1-flash-1017`` vs. ``meta/muse-ember`` (plus
``naive_50pct`` and ``market_crowd`` baselines) on verified post-cutoff
resolved Polymarket binary markets in both ``blind_prior`` and ``pit_news``
information modes.

Safety & Epistemic Guarantees:
- Strictly read-only / paper-simulation only: zero signing libraries, zero
  private keys, zero order/write endpoints, zero mutation of live
  ``/opt/financebot/models/`` or repo ``models/``.
- Fail-closed anti-leakage gate: refuses to score or prompt any market where
  ``created_at < MODEL_HARD_CUTOFF_UTC[model_id]``,
  ``decision_time < MODEL_HARD_CUTOFF_UTC[model_id]``, or
  ``decision_time >= resolved_at``.
- Strict blind-before-odds prompt sanitization (``odds_seen=False``): strips
  ``outcome``, ``outcomePrices``, ``market_prob_at_decision``,
  ``price_history``, ``resolved_at``, and ``volume_usd`` before prompt creation.
- Isolated throwaway SQLite ``BacktestBudgetLedger`` using exact ``Decimal``
  cost math from ``src.llm.ledger`` (``compute_actual_cost_usd`` /
  ``estimate_max_cost_usd``) hard-capped at ``--max-spend-usd`` (default
  ``$1.00``) without modifying live ``BudgetLedger`` or its ``$0.50/day`` cap.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sqlite3
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from ops.fetch_polymarket_pit_history import (
    DATA_PROVENANCE_REAL,
    MODEL_HARD_CUTOFF_UTC,
    MODEL_RELEASE_METADATA,
    compute_dataset_sha256,
    parse_utc_timestamp,
)
from src.llm.client import OpenRouterClient
from src.llm.ledger import compute_actual_cost_usd, estimate_max_cost_usd
from src.llm.models import ChatRequest, ChatResponse, ModelSpec, Usage
from src.llm.router import BANNED_MODELS, _default_catalog, _is_banned_model_id
from src.venues.pm_velocity_engine import fractional_kelly
from src.venues.polymarket_paper import (
    POLYMARKET_DEFAULT_VENUE_PROFILE,
    compute_venue_taker_fee_usd,
)
from src.venues.scoring import (
    ContractScore,
    ScoreSummary,
    aggregate_scores,
    score_contract,
)

BACKTEST_VERSION = "1.0.0"
DEFAULT_MODELS: tuple[str, ...] = (
    "deepseek/deepseek-v4.1-flash-1017",
    "meta/muse-ember",
)
VALID_MODES: tuple[str, ...] = ("blind_prior", "pit_news")
DEFAULT_MAX_SPEND_USD = Decimal("1.00")
MAX_ALLOWED_BACKTEST_SPEND_USD = Decimal("5.00")
DEFAULT_SPREAD_HAIRCUT_BPS = 200.0
DEFAULT_KELLY_LAMBDA = 0.25
DEFAULT_BANKROLL_USD = 400.0
DEFAULT_MAX_NOTIONAL_USD = 20.0
DEFAULT_MAX_OUTPUT_TOKENS = 2048
DEFAULT_REASONING_EFFORT: str | None = "low"

FORBIDDEN_PROMPT_FIELDS: frozenset[str] = frozenset(
    {
        "outcome",
        "outcomePrices",
        "outcome_prices",
        "market_prob_at_decision",
        "price_history",
        "resolved_at",
        "closedTime",
        "volume_usd",
        "volumeNum",
    }
)

FORECAST_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["probability", "lower_bound", "rationale"],
    "properties": {
        "probability": {
            "type": "number",
            "minimum": 0.01,
            "maximum": 0.99,
            "description": "Calibrated YES probability in [0.01, 0.99].",
        },
        "lower_bound": {
            "type": "number",
            "minimum": 0.01,
            "maximum": 0.99,
            "description": "Conservative lower bound on YES probability (<= probability).",
        },
        "rationale": {
            "type": "string",
            "minLength": 1,
            "maxLength": 400,
            "description": "Concise 1-2 sentence reasoning based strictly on info at decision_time.",
        },
    },
}

FORECAST_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "polymarket_blind_forecast",
        "strict": True,
        "schema": FORECAST_JSON_SCHEMA,
    },
}

_UTC = timezone.utc


class LeakageViolationError(ValueError):
    """Raised when a market fails post-cutoff or anti-lookahead checks."""


class BudgetCapReachedError(RuntimeError):
    """Raised when the isolated backtest spend ceiling is reached."""


class BacktestBudgetLedger:
    """Isolated throwaway SQLite budget ledger for research backtests.

    Uses exact ``Decimal`` accounting and ``BEGIN IMMEDIATE`` serialization in a
    throwaway temp SQLite file. Never touches live ``models/llm_budget_ledger.db``.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        max_spend_usd: Decimal = DEFAULT_MAX_SPEND_USD,
    ) -> None:
        if isinstance(max_spend_usd, bool) or not isinstance(max_spend_usd, Decimal):
            raise ValueError("max_spend_usd must be a Decimal")
        if not max_spend_usd.is_finite() or max_spend_usd <= Decimal("0"):
            raise ValueError("max_spend_usd must be finite and > 0")
        if max_spend_usd > MAX_ALLOWED_BACKTEST_SPEND_USD:
            raise ValueError(
                f"max_spend_usd ({max_spend_usd}) exceeds safety cap "
                f"${MAX_ALLOWED_BACKTEST_SPEND_USD}"
            )
        resolved_path = Path(db_path).resolve()
        if (
            str(resolved_path).startswith("/opt/financebot")
            or resolved_path.name in {"llm_budget_ledger.db", "system1_budget_ledger.db", "llm_budget.db"}
        ):
            raise ValueError(
                f"BacktestBudgetLedger must use an isolated throwaway path, refusing {resolved_path}"
            )
        self._path = Path(db_path)
        self._max_spend_usd = max_spend_usd
        self._init_db()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def max_spend_usd(self) -> Decimal:
        return self._max_spend_usd

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._path), timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS backtest_calls (
                    call_id TEXT PRIMARY KEY,
                    model_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    reserved_usd TEXT NOT NULL,
                    actual_usd TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    reconciled_at TEXT
                )
                """
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def totals(self) -> tuple[Decimal, Decimal]:
        """Return ``(spent_usd, reserved_usd)`` as exact Decimals."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT status, reserved_usd, actual_usd FROM backtest_calls"
            ).fetchall()
        finally:
            conn.close()
        spent = Decimal("0")
        reserved = Decimal("0")
        for status, res_txt, act_txt in rows:
            if status == "reserved":
                reserved += Decimal(res_txt)
            elif status == "reconciled" and act_txt is not None:
                spent += Decimal(act_txt)
        return spent, reserved

    def reserve(
        self,
        *,
        call_id: str,
        model_id: str,
        mode: str,
        market_id: str,
        estimated_max_usd: Decimal,
    ) -> Decimal:
        if not estimated_max_usd.is_finite() or estimated_max_usd < Decimal("0"):
            raise ValueError("estimated_max_usd must be finite and >= 0")
        now_iso = datetime.now(_UTC).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT status, reserved_usd, actual_usd FROM backtest_calls"
            ).fetchall()
            spent = Decimal("0")
            reserved = Decimal("0")
            for status, res_txt, act_txt in rows:
                if status == "reserved":
                    reserved += Decimal(res_txt)
                elif status == "reconciled" and act_txt is not None:
                    spent += Decimal(act_txt)
            projected = spent + reserved + estimated_max_usd
            if projected > self._max_spend_usd:
                conn.execute("ROLLBACK")
                raise BudgetCapReachedError(
                    f"backtest spend cap reached: spent=${spent:.6f} "
                    f"reserved=${reserved:.6f} est_next=${estimated_max_usd:.6f} "
                    f"cap=${self._max_spend_usd:.6f}"
                )
            conn.execute(
                """
                INSERT INTO backtest_calls(
                    call_id, model_id, mode, market_id, reserved_usd,
                    actual_usd, status, created_at
                ) VALUES (?, ?, ?, ?, ?, NULL, 'reserved', ?)
                """,
                (call_id, model_id, mode, market_id, str(estimated_max_usd), now_iso),
            )
            conn.execute("COMMIT")
            return estimated_max_usd
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def reconcile(self, *, call_id: str, usage: Usage, model_spec: ModelSpec) -> Decimal:
        actual = compute_actual_cost_usd(usage, model_spec)
        now_iso = datetime.now(_UTC).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE backtest_calls
                SET actual_usd=?, status='reconciled', reconciled_at=?
                WHERE call_id=? AND status='reserved'
                """,
                (str(actual), now_iso, call_id),
            )
            if cur.rowcount != 1:
                raise ValueError(f"cannot reconcile unknown or non-reserved call_id={call_id!r}")
            conn.execute("COMMIT")
            return actual
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def release(self, *, call_id: str) -> None:
        now_iso = datetime.now(_UTC).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE backtest_calls
                SET status='released', reconciled_at=?
                WHERE call_id=? AND status='reserved'
                """,
                (now_iso, call_id),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def validate_model_id(model_id: str) -> ModelSpec:
    """Resolve model spec from the verified catalog and enforce cutoff + ban guard."""
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("model_id must be a non-empty string")
    if model_id in BANNED_MODELS or _is_banned_model_id(model_id):
        raise ValueError(f"model_id {model_id!r} is permanently banned")
    if model_id not in MODEL_HARD_CUTOFF_UTC:
        raise ValueError(
            f"model_id {model_id!r} has no verified hard release cutoff in MODEL_HARD_CUTOFF_UTC"
        )
    catalog = _default_catalog()
    if model_id not in catalog:
        raise ValueError(f"model_id {model_id!r} is missing from verified catalog")
    return catalog[model_id]


def validate_dataset_integrity(dataset: Mapping[str, Any]) -> None:
    """Fail closed if dataset provenance is non-real or SHA-256 digest mismatches."""
    if not isinstance(dataset, Mapping):
        raise ValueError("dataset must be a JSON object")
    if dataset.get("data_provenance") != DATA_PROVENANCE_REAL:
        raise ValueError(
            f"dataset data_provenance must be {DATA_PROVENANCE_REAL!r}, "
            f"got {dataset.get('data_provenance')!r}"
        )
    if dataset.get("real_market_verified") is not True:
        raise ValueError("dataset real_market_verified must be True")
    expected_sha = dataset.get("dataset_sha256")
    if not isinstance(expected_sha, str) or not expected_sha.strip():
        raise ValueError("dataset missing dataset_sha256")
    actual_sha = compute_dataset_sha256(dataset)
    if actual_sha != expected_sha:
        raise ValueError(
            f"dataset_sha256 mismatch: expected {expected_sha}, computed {actual_sha}"
        )
    markets = dataset.get("markets")
    if not isinstance(markets, list):
        raise ValueError("dataset 'markets' must be a list")


def check_market_anti_leakage(
    market: Mapping[str, Any],
    *,
    model_id: str,
) -> tuple[bool, str | None]:
    """Check all post-cutoff and anti-lookahead invariants for ``(model_id, market)``."""
    if model_id not in MODEL_HARD_CUTOFF_UTC:
        return False, "unknown_model_cutoff"
    cutoff = MODEL_HARD_CUTOFF_UTC[model_id]
    try:
        created_at = parse_utc_timestamp(market.get("created_at"), "created_at")
        decision_time = parse_utc_timestamp(market.get("decision_time"), "decision_time")
        resolved_at = parse_utc_timestamp(market.get("resolved_at"), "resolved_at")
    except ValueError as exc:
        return False, f"invalid_timestamp:{exc}"

    if created_at < cutoff:
        return False, "created_before_model_cutoff"
    if decision_time < cutoff:
        return False, "decision_before_model_cutoff"
    if decision_time < created_at:
        return False, "decision_before_created"
    if decision_time >= resolved_at:
        return False, "decision_at_or_after_resolution"
    return True, None


def assert_market_anti_leakage(market: Mapping[str, Any], *, model_id: str) -> None:
    """Raise :class:`LeakageViolationError` if any anti-leakage check fails."""
    ok, reason = check_market_anti_leakage(market, model_id=model_id)
    if not ok:
        raise LeakageViolationError(
            f"Anti-leakage violation for model={model_id!r} "
            f"market={market.get('market_id')!r}: {reason}"
        )


def _filter_prompt_headlines(
    raw_headlines: Any,
    *,
    decision_time: datetime,
    max_headlines: int = 5,
) -> list[dict[str, str]]:
    """Re-verify strict PIT ordering (published_at <= decision_time AND available_at <= decision_time)."""
    if not isinstance(raw_headlines, Sequence) or isinstance(raw_headlines, (str, bytes)):
        return []
    safe: list[dict[str, str]] = []
    for item in raw_headlines:
        if not isinstance(item, Mapping):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        try:
            pub_dt = parse_utc_timestamp(item.get("published_at"), "published_at")
            avail_raw = item.get("available_at")
            avail_dt = (
                parse_utc_timestamp(avail_raw, "available_at")
                if avail_raw is not None
                else pub_dt
            )
        except ValueError:
            continue
        if pub_dt > decision_time or avail_dt > decision_time:
            continue
        safe.append(
            {
                "published_at": pub_dt.isoformat(),
                "domain": str(item.get("domain") or "").strip(),
                "title": title[:220],
            }
        )
        if len(safe) >= max_headlines:
            break
    return safe


@dataclass(frozen=True)
class BlindPromptBundle:
    messages: tuple[dict[str, str], ...]
    response_format: dict[str, Any]
    json_schema: dict[str, Any]
    prompt_hash: str
    odds_seen: bool
    headlines_included: int


def build_blind_forecast_prompt(
    market: Mapping[str, Any],
    *,
    mode: Literal["blind_prior", "pit_news"],
) -> BlindPromptBundle:
    """Build a strictly sanitized blind-before-odds prompt (``odds_seen=False``).

    Explicitly allowlists only question, resolution rules, topic, decision_time,
    and (in ``pit_news`` mode) strictly PIT-verified headlines. Never reads
    ``outcome``, ``outcomePrices``, ``market_prob_at_decision``,
    ``price_history``, ``resolved_at``, or ``volume_usd``.
    """
    if mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {VALID_MODES}, got {mode!r}")

    question = str(market.get("question") or "").strip()
    if not question:
        raise ValueError("market missing question")
    rules_raw = str(market.get("resolution_rules") or question).strip()
    rules = rules_raw[:2000]
    topic = str(market.get("topic") or "other").strip()
    decision_dt = parse_utc_timestamp(market.get("decision_time"), "decision_time")
    decision_iso = decision_dt.isoformat()

    system_content = (
        "You are an independent, calibrated probabilistic forecaster evaluating a "
        "binary YES/NO event strictly as of the stated decision timestamp.\n"
        "Rules:\n"
        "1. Do NOT guess or assume any betting market odds — you are forecasting blind.\n"
        "2. Reason strictly as of decision_time using base rates, domain mechanics, "
        "and any supplied pre-decision headlines.\n"
        "3. Return ONLY a JSON object with keys: "
        "`probability` (calibrated YES probability in [0.01, 0.99]), "
        "`lower_bound` (conservative lower bound on that YES probability in [0.01, probability]), "
        "and `rationale` (1-2 concise sentences <= 240 chars)."
    )

    user_lines = [
        f"Decision timestamp (UTC): {decision_iso}",
        f"Topic bucket: {topic}",
        f"Question: {question}",
        f"Resolution rules: {rules}",
    ]
    headlines_included = 0
    if mode == "pit_news":
        safe_headlines = _filter_prompt_headlines(
            market.get("pit_headlines"),
            decision_time=decision_dt,
        )
        headlines_included = len(safe_headlines)
        if safe_headlines:
            user_lines.append("Point-in-time headlines published on or before decision_time:")
            for idx, hl in enumerate(safe_headlines, start=1):
                dom = f" ({hl['domain']})" if hl["domain"] else ""
                user_lines.append(f"  {idx}. [{hl['published_at']}]{dom} {hl['title']}")
        else:
            user_lines.append(
                "Point-in-time headlines published on or before decision_time: none found."
            )

    user_content = "\n".join(user_lines)
    messages = (
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    )
    prompt_hash = hashlib.sha256(
        json.dumps(messages, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()

    return BlindPromptBundle(
        messages=messages,
        response_format=FORECAST_RESPONSE_FORMAT,
        json_schema=FORECAST_JSON_SCHEMA,
        prompt_hash=prompt_hash,
        odds_seen=False,
        headlines_included=headlines_included,
    )


def parse_forecast_json(content: str) -> tuple[float, float, str, bool]:
    """Fail-closed parser for model forecast JSON.

    Returns ``(probability, lower_bound, rationale, lower_bound_clamped)``.
    """
    if not isinstance(content, str) or not content.strip():
        raise ValueError("empty forecast response content")
    text = content.strip()
    fence_match = re.match(r"^```(?:json)?\s*(\{.*\})\s*```$", text, re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()
    elif not text.startswith("{"):
        brace_start = text.find("{")
        brace_end = text.rfind("}")
        if brace_start != -1 and brace_end > brace_start:
            text = text[brace_start : brace_end + 1]

    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("forecast response must be a JSON object")

    raw_prob = data.get("probability")
    raw_lower = data.get("lower_bound")
    rationale = str(data.get("rationale") or "").strip()
    if isinstance(raw_prob, bool) or not isinstance(raw_prob, (int, float)):
        raise ValueError(f"probability must be numeric, got {raw_prob!r}")
    prob = float(raw_prob)
    if not math.isfinite(prob) or not (0.0 <= prob <= 1.0):
        raise ValueError(f"probability out of [0, 1]: {prob!r}")
    prob = min(0.99, max(0.01, prob))

    if raw_lower is None:
        lower = prob
        clamped = True
    else:
        if isinstance(raw_lower, bool) or not isinstance(raw_lower, (int, float)):
            raise ValueError(f"lower_bound must be numeric, got {raw_lower!r}")
        lower = float(raw_lower)
        if not math.isfinite(lower) or not (0.0 <= lower <= 1.0):
            raise ValueError(f"lower_bound out of [0, 1]: {lower!r}")
        lower = min(0.99, max(0.01, lower))
        clamped = lower > prob
        if clamped:
            lower = prob

    if not rationale:
        rationale = "(no rationale provided)"
    return prob, lower, rationale[:400], clamped


def simulate_market_trade_and_score(
    *,
    market_id: str,
    model_prob: float,
    market_prob_at_decision: float,
    outcome: int,
    resolved_at: datetime,
    fee_category: str,
    intel_cost_usd: float,
    spread_haircut_bps: float = DEFAULT_SPREAD_HAIRCUT_BPS,
    kelly_lambda: float = DEFAULT_KELLY_LAMBDA,
    bankroll_usd: float = DEFAULT_BANKROLL_USD,
    max_notional_usd: float = DEFAULT_MAX_NOTIONAL_USD,
    venue_profile: str = POLYMARKET_DEFAULT_VENUE_PROFILE,
    allow_bet: bool = True,
) -> tuple[ContractScore, dict[str, Any]]:
    """Price conservative taker fill (+spread haircut + quadratic fee) and score via ``score_contract``."""
    haircut = spread_haircut_bps / 10_000.0
    if model_prob >= market_prob_at_decision:
        side: Literal["YES", "NO"] = "YES"
        p_side = model_prob
        m_side = market_prob_at_decision
    else:
        side = "NO"
        p_side = 1.0 - model_prob
        m_side = 1.0 - market_prob_at_decision

    entry_vwap = min(0.99, max(0.01, m_side + haircut))
    contracts = 0.0
    fees = 0.0
    notional_usd = 0.0
    kelly_full = 0.0
    kelly_frac = 0.0
    bet_placed = False
    skip_reason: str | None = None

    if not allow_bet:
        skip_reason = "baseline_no_bet"
    elif p_side <= entry_vwap:
        skip_reason = "no_edge_after_spread_haircut"
    else:
        kelly_full, kelly_frac = fractional_kelly(p_side, entry_vwap, kelly_lambda)
        raw_notional = max(0.0, kelly_frac * bankroll_usd)
        notional_usd = min(max_notional_usd, raw_notional)
        if notional_usd <= 0.0:
            skip_reason = "zero_kelly_size"
        else:
            cand_contracts = notional_usd / entry_vwap
            cand_fees = compute_venue_taker_fee_usd(
                contracts=cand_contracts,
                price=entry_vwap,
                category=fee_category,
                profile=venue_profile,
            )
            expected_net = cand_contracts * (p_side - entry_vwap) - cand_fees
            if expected_net <= 0.0:
                skip_reason = "negative_ev_after_taker_fee"
                notional_usd = 0.0
            else:
                contracts = cand_contracts
                fees = cand_fees
                bet_placed = True

    cs = score_contract(
        market_id=market_id,
        model_prob=model_prob,
        market_prob_at_entry=market_prob_at_decision,
        outcome=outcome,
        contracts=contracts,
        entry_vwap=entry_vwap,
        fees=fees,
        intel_cost=intel_cost_usd,
        resolved_at=resolved_at,
        side=side,
    )
    meta = {
        "side": side,
        "entry_vwap": round(entry_vwap, 6),
        "bet_placed": bet_placed,
        "skip_reason": skip_reason,
        "contracts": round(contracts, 6),
        "notional_usd": round(notional_usd, 6),
        "kelly_full": round(kelly_full, 6),
        "kelly_fractional": round(kelly_frac, 6),
        "fees_usd": round(fees, 6),
        "intel_cost_usd": round(intel_cost_usd, 8),
        "paper_pnl_usd": round(cs.paper_pnl, 6),
        "brier_model": round(cs.brier_model, 6),
        "brier_market": round(cs.brier_market, 6),
        "log_loss_model": round(cs.log_loss_model, 6),
        "log_loss_market": round(cs.log_loss_market, 6),
    }
    return cs, meta


def compute_calibration_ece(
    scores: Sequence[ContractScore],
    *,
    num_bins: int = 10,
) -> dict[str, Any]:
    """Compute 10-bin Expected Calibration Error (ECE) over YES probabilities."""
    if not scores:
        return {"ece": 0.0, "n": 0, "bins": []}
    bins_data: list[list[tuple[float, int]]] = [[] for _ in range(num_bins)]
    for s in scores:
        idx = min(num_bins - 1, int(s.model_prob * num_bins))
        bins_data[idx].append((s.model_prob, s.outcome))
    n_total = len(scores)
    ece = 0.0
    bin_rows: list[dict[str, Any]] = []
    for i, bucket in enumerate(bins_data):
        lo = i / num_bins
        hi = (i + 1) / num_bins
        count = len(bucket)
        if count == 0:
            bin_rows.append(
                {
                    "bin": f"[{lo:.1f}, {hi:.1f}{']' if i == num_bins - 1 else ')'}",
                    "count": 0,
                    "mean_pred": None,
                    "empirical_rate": None,
                    "abs_gap": None,
                }
            )
            continue
        mean_pred = math.fsum(p for p, _ in bucket) / count
        emp_rate = math.fsum(y for _, y in bucket) / count
        gap = abs(mean_pred - emp_rate)
        ece += (count / n_total) * gap
        bin_rows.append(
            {
                "bin": f"[{lo:.1f}, {hi:.1f}{']' if i == num_bins - 1 else ')'}",
                "count": count,
                "mean_pred": round(mean_pred, 6),
                "empirical_rate": round(emp_rate, 6),
                "abs_gap": round(gap, 6),
            }
        )
    return {"ece": round(ece, 6), "n": n_total, "bins": bin_rows}


def paired_day_blocked_bootstrap(
    pairs: Sequence[tuple[str, ContractScore, ContractScore]],
    *,
    bootstrap: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    """Paired day-blocked bootstrap comparing model A minus model B on identical markets.

    Each entry in ``pairs`` is ``(decision_day_iso, score_a, score_b)``.
    """
    n = len(pairs)
    if n == 0:
        return {
            "n_paired_markets": 0,
            "n_decision_days": 0,
            "brier_diff_a_minus_b": 0.0,
            "brier_diff_ci_low": 0.0,
            "brier_diff_ci_high": 0.0,
            "bss_diff_a_minus_b": 0.0,
            "bss_diff_ci_low": 0.0,
            "bss_diff_ci_high": 0.0,
            "net_pnl_diff_a_minus_b": 0.0,
            "net_pnl_diff_ci_low": 0.0,
            "net_pnl_diff_ci_high": 0.0,
            "p_a_better_brier": 0.0,
            "p_a_better_pnl": 0.0,
        }

    by_day: dict[str, list[tuple[ContractScore, ContractScore]]] = {}
    for day, sa, sb in pairs:
        by_day.setdefault(day, []).append((sa, sb))
    day_keys = sorted(by_day)
    blocks = [by_day[d] for d in day_keys]
    n_days = len(blocks)

    mean_ba = math.fsum(sa.brier_model for _, sa, _ in pairs) / n
    mean_bb = math.fsum(sb.brier_model for _, _, sb in pairs) / n
    mean_bm = math.fsum(sa.brier_market for _, sa, _ in pairs) / n
    bss_a = 0.0 if mean_bm == 0.0 else 1.0 - mean_ba / mean_bm
    bss_b = 0.0 if mean_bm == 0.0 else 1.0 - mean_bb / mean_bm
    obs_brier_diff = mean_ba - mean_bb
    obs_bss_diff = bss_a - bss_b
    obs_pnl_diff = math.fsum(sa.paper_pnl - sb.paper_pnl for _, sa, sb in pairs)

    if n_days == 1:
        # Fall back to paired item bootstrap if all markets share a single day
        units = [[(sa, sb)] for _, sa, sb in pairs]
    else:
        units = blocks
    n_units = len(units)

    rng = random.Random(seed)
    brier_diffs: list[float] = []
    bss_diffs: list[float] = []
    pnl_diffs: list[float] = []
    a_better_brier = 0
    a_better_pnl = 0

    for _ in range(bootstrap):
        sum_ba = 0.0
        sum_bb = 0.0
        sum_bm = 0.0
        sum_pnl_diff = 0.0
        count = 0
        for _ in range(n_units):
            picked_block = units[rng.randrange(n_units)]
            for sa, sb in picked_block:
                sum_ba += sa.brier_model
                sum_bb += sb.brier_model
                sum_bm += sa.brier_market
                sum_pnl_diff += sa.paper_pnl - sb.paper_pnl
                count += 1
        ba = sum_ba / count
        bb = sum_bb / count
        bm = sum_bm / count
        bd = ba - bb
        bsd = 0.0 if bm == 0.0 else (1.0 - ba / bm) - (1.0 - bb / bm)
        brier_diffs.append(bd)
        bss_diffs.append(bsd)
        pnl_diffs.append(sum_pnl_diff)
        if bd < 0.0:
            a_better_brier += 1
        if sum_pnl_diff > 0.0:
            a_better_pnl += 1

    brier_diffs.sort()
    bss_diffs.sort()
    pnl_diffs.sort()
    lo_idx = min(max(int(0.025 * bootstrap), 0), bootstrap - 1)
    hi_idx = min(max(int(0.975 * bootstrap), 0), bootstrap - 1)

    return {
        "n_paired_markets": n,
        "n_decision_days": n_days,
        "brier_diff_a_minus_b": round(obs_brier_diff, 6),
        "brier_diff_ci_low": round(brier_diffs[lo_idx], 6),
        "brier_diff_ci_high": round(brier_diffs[hi_idx], 6),
        "bss_diff_a_minus_b": round(obs_bss_diff, 6),
        "bss_diff_ci_low": round(bss_diffs[lo_idx], 6),
        "bss_diff_ci_high": round(bss_diffs[hi_idx], 6),
        "net_pnl_diff_a_minus_b": round(obs_pnl_diff, 6),
        "net_pnl_diff_ci_low": round(pnl_diffs[lo_idx], 6),
        "net_pnl_diff_ci_high": round(pnl_diffs[hi_idx], 6),
        "p_a_better_brier": round(a_better_brier / bootstrap, 4),
        "p_a_better_pnl": round(a_better_pnl / bootstrap, 4),
    }


def _summary_to_dict(summary: ScoreSummary, *, bets_placed: int, calibration: dict[str, Any]) -> dict[str, Any]:
    return {
        "n": summary.n,
        "bets_placed": bets_placed,
        "mean_brier_model": round(summary.mean_brier_model, 6),
        "mean_brier_market": round(summary.mean_brier_market, 6),
        "mean_log_loss_model": round(summary.mean_log_loss_model, 6),
        "mean_log_loss_market": round(summary.mean_log_loss_market, 6),
        "brier_skill": round(summary.brier_skill, 6),
        "bss_ci_low": round(summary.ci_low, 6),
        "bss_ci_high": round(summary.ci_high, 6),
        "total_paper_pnl_usd": round(summary.total_paper_pnl, 6),
        "total_fees_usd": round(summary.total_fees, 6),
        "total_intel_cost_usd": round(summary.total_intel_cost, 8),
        "sufficient_sample": summary.sufficient_sample,
        "verdict": summary.verdict,
        "calibration_ece": calibration["ece"],
        "calibration_bins": calibration["bins"],
    }


def run_post_cutoff_backtest(
    dataset: Mapping[str, Any],
    *,
    models: Sequence[str] = DEFAULT_MODELS,
    modes: Sequence[str] = VALID_MODES,
    max_spend_usd: Decimal = DEFAULT_MAX_SPEND_USD,
    spread_haircut_bps: float = DEFAULT_SPREAD_HAIRCUT_BPS,
    kelly_lambda: float = DEFAULT_KELLY_LAMBDA,
    bankroll_usd: float = DEFAULT_BANKROLL_USD,
    max_notional_usd: float = DEFAULT_MAX_NOTIONAL_USD,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
    reasoning_effort: str | None = DEFAULT_REASONING_EFFORT,
    venue_profile: str = POLYMARKET_DEFAULT_VENUE_PROFILE,
    bootstrap: int = 2000,
    seed: int = 42,
    call_delay_seconds: float = 0.0,
    openrouter_client: Any | None = None,
    sleeper: Callable[[float], None] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Execute the full leakage-proof post-cutoff backtest and return canonical JSON report."""
    validate_dataset_integrity(dataset)

    if not models:
        raise ValueError("models must be non-empty")
    model_specs: dict[str, ModelSpec] = {}
    for mid in models:
        model_specs[mid] = validate_model_id(mid)

    if not modes:
        raise ValueError("modes must be non-empty")
    for m in modes:
        if m not in VALID_MODES:
            raise ValueError(f"unsupported mode {m!r}; must be in {VALID_MODES}")

    if spread_haircut_bps < 0 or not math.isfinite(spread_haircut_bps):
        raise ValueError("spread_haircut_bps must be finite and >= 0")

    now = parse_utc_timestamp(now_utc, "now_utc") if now_utc is not None else datetime.now(_UTC)
    client = openrouter_client if openrouter_client is not None else OpenRouterClient()
    sleep_fn = sleeper or time.sleep

    markets: list[dict[str, Any]] = list(dataset["markets"])
    leakage_rejected: list[dict[str, str]] = []
    call_errors: list[dict[str, str]] = []
    halted_on_budget_cap = False
    budget_halt_reason: str | None = None

    # Storage: results[mode][model_id] -> list of (market_dict, ContractScore, trade_meta)
    eval_records: dict[str, dict[str, list[tuple[dict[str, Any], ContractScore, dict[str, Any]]]]] = {
        mode: {mid: [] for mid in models} for mode in modes
    }
    per_market_records: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="pm_post_cutoff_budget_") as tmp_dir:
        ledger_path = Path(tmp_dir) / "backtest_budget.db"
        ledger = BacktestBudgetLedger(ledger_path, max_spend_usd=max_spend_usd)

        # Interleave market-by-market across models/modes so if a budget cap is
        # hit partway through, BOTH models have matched paired markets!
        for mkt_idx, market in enumerate(markets, start=1):
            if halted_on_budget_cap:
                break
            market_id = str(market["market_id"])
            resolved_dt = parse_utc_timestamp(market["resolved_at"], "resolved_at")
            market_prob = float(market["market_prob_at_decision"])
            outcome = int(market["outcome"])
            fee_category = str(market.get("fee_category") or "politics")
            topic = str(market.get("topic") or "other")

            # Verify anti-leakage for each model BEFORE any prompt or API call
            eligible_models: list[str] = []
            for mid in models:
                ok, reason = check_market_anti_leakage(market, model_id=mid)
                if not ok:
                    leakage_rejected.append(
                        {
                            "market_id": market_id,
                            "model_id": mid,
                            "reason": str(reason),
                        }
                    )
                else:
                    eligible_models.append(mid)

            if not eligible_models:
                continue

            for mode in modes:
                if halted_on_budget_cap:
                    break
                bundle = build_blind_forecast_prompt(market, mode=mode)  # type: ignore[arg-type]
                if bundle.odds_seen is not False:
                    raise LeakageViolationError("prompt bundle must enforce odds_seen=False")

                for mid in eligible_models:
                    if halted_on_budget_cap:
                        break
                    spec = model_specs[mid]
                    call_id = f"{mode}:{mid}:{market_id}"
                    est_max_usd = estimate_max_cost_usd(bundle.messages, max_output_tokens, spec)
                    try:
                        ledger.reserve(
                            call_id=call_id,
                            model_id=mid,
                            mode=mode,
                            market_id=market_id,
                            estimated_max_usd=est_max_usd,
                        )
                    except BudgetCapReachedError as exc:
                        halted_on_budget_cap = True
                        budget_halt_reason = str(exc)
                        break

                    req = ChatRequest(
                        model_id=mid,
                        messages=bundle.messages,
                        max_tokens=max_output_tokens,
                        temperature=0.0,
                        response_format=bundle.response_format,
                        json_schema=bundle.json_schema,
                        logprobs=False,
                        cache_control=(0,),
                        idempotency_key=f"pm-backtest-{bundle.prompt_hash[:16]}-{mid}-{mode}",
                        reasoning_effort=reasoning_effort,
                        timeout_seconds=90.0,
                    )

                    if call_delay_seconds > 0:
                        sleep_fn(call_delay_seconds)

                    try:
                        resp: ChatResponse = client.chat(
                            req,
                            allowed_model_aliases=spec.canonical_aliases,
                        )
                    except Exception as exc:  # noqa: BLE001
                        ledger.release(call_id=call_id)
                        call_errors.append(
                            {
                                "market_id": market_id,
                                "model_id": mid,
                                "mode": mode,
                                "error": f"api_error: {exc}",
                            }
                        )
                        continue

                    actual_cost = ledger.reconcile(
                        call_id=call_id,
                        usage=resp.usage,
                        model_spec=spec,
                    )

                    try:
                        prob, lower_bound, rationale, lb_clamped = parse_forecast_json(resp.content)
                    except Exception as exc:  # noqa: BLE001
                        call_errors.append(
                            {
                                "market_id": market_id,
                                "model_id": mid,
                                "mode": mode,
                                "error": f"parse_error: {exc}",
                            }
                        )
                        continue

                    cs, trade_meta = simulate_market_trade_and_score(
                        market_id=market_id,
                        model_prob=prob,
                        market_prob_at_decision=market_prob,
                        outcome=outcome,
                        resolved_at=resolved_dt,
                        fee_category=fee_category,
                        intel_cost_usd=float(actual_cost),
                        spread_haircut_bps=spread_haircut_bps,
                        kelly_lambda=kelly_lambda,
                        bankroll_usd=bankroll_usd,
                        max_notional_usd=max_notional_usd,
                        venue_profile=venue_profile,
                        allow_bet=True,
                    )
                    eval_records[mode][mid].append((market, cs, trade_meta))
                    per_market_records.append(
                        {
                            "market_id": market_id,
                            "question": market["question"],
                            "topic": topic,
                            "fee_category": fee_category,
                            "created_at": market["created_at"],
                            "decision_time": market["decision_time"],
                            "resolved_at": market["resolved_at"],
                            "mode": mode,
                            "model_id": mid,
                            "echoed_model_id": resp.model_id,
                            "odds_seen": False,
                            "prompt_hash": bundle.prompt_hash,
                            "headlines_included": bundle.headlines_included,
                            "model_prob": round(prob, 6),
                            "lower_bound": round(lower_bound, 6),
                            "lower_bound_clamped": lb_clamped,
                            "market_prob_at_decision": round(market_prob, 6),
                            "outcome": outcome,
                            "rationale": rationale,
                            "usage": {
                                "prompt_tokens": resp.usage.prompt_tokens,
                                "completion_tokens": resp.usage.completion_tokens,
                                "cached_tokens": resp.usage.cached_tokens,
                                "reasoning_tokens": resp.usage.reasoning_tokens,
                            },
                            "trade": trade_meta,
                        }
                    )

            if mkt_idx % 10 == 0 or mkt_idx == len(markets):
                cur_spent, _ = ledger.totals()
                print(
                    f"[pm_backtest_progress] {mkt_idx}/{len(markets)} markets "
                    f"records={len(per_market_records)} errors={len(call_errors)} "
                    f"spent=${cur_spent:.5f}/${max_spend_usd}",
                    flush=True,
                )

        total_spent_usd, total_reserved_usd = ledger.totals()

    # Build summaries per mode (models + zero-cost baselines on the evaluated market set)
    mode_results: dict[str, Any] = {}
    for mode in modes:
        model_summaries: dict[str, Any] = {}
        topic_breakdowns: dict[str, dict[str, Any]] = {}
        evaluated_markets_by_id: dict[str, dict[str, Any]] = {}

        for mid in models:
            recs = eval_records[mode][mid]
            for mkt, _, _ in recs:
                evaluated_markets_by_id[str(mkt["market_id"])] = mkt
            scores = [cs for _, cs, _ in recs]
            bets_placed = sum(1 for _, _, meta in recs if meta["bet_placed"])
            agg = aggregate_scores(scores, bootstrap=bootstrap, seed=seed)
            cal = compute_calibration_ece(scores)
            model_summaries[mid] = _summary_to_dict(agg, bets_placed=bets_placed, calibration=cal)

            # Per-topic breakdown for this model
            by_topic: dict[str, list[tuple[ContractScore, dict[str, Any]]]] = {}
            for mkt, cs, meta in recs:
                by_topic.setdefault(str(mkt.get("topic") or "other"), []).append((cs, meta))
            for topic_name, items in sorted(by_topic.items()):
                t_scores = [cs for cs, _ in items]
                t_bets = sum(1 for _, meta in items if meta["bet_placed"])
                t_agg = aggregate_scores(t_scores, bootstrap=bootstrap, seed=seed)
                t_cal = compute_calibration_ece(t_scores)
                topic_breakdowns.setdefault(topic_name, {})[mid] = _summary_to_dict(
                    t_agg, bets_placed=t_bets, calibration=t_cal
                )

        # Baselines evaluated on the union of markets evaluated in this mode (sorted deterministically)
        baseline_markets = [
            evaluated_markets_by_id[k] for k in sorted(evaluated_markets_by_id)
        ]
        for baseline_name, prob_fn in (
            ("naive_50pct", lambda _m: 0.50),
            ("market_crowd", lambda m: float(m["market_prob_at_decision"])),
        ):
            b_scores: list[ContractScore] = []
            for mkt in baseline_markets:
                cs, _ = simulate_market_trade_and_score(
                    market_id=str(mkt["market_id"]),
                    model_prob=prob_fn(mkt),
                    market_prob_at_decision=float(mkt["market_prob_at_decision"]),
                    outcome=int(mkt["outcome"]),
                    resolved_at=parse_utc_timestamp(mkt["resolved_at"], "resolved_at"),
                    fee_category=str(mkt.get("fee_category") or "politics"),
                    intel_cost_usd=0.0,
                    spread_haircut_bps=spread_haircut_bps,
                    allow_bet=False,
                )
                b_scores.append(cs)
            b_agg = aggregate_scores(b_scores, bootstrap=bootstrap, seed=seed)
            b_cal = compute_calibration_ece(b_scores)
            model_summaries[baseline_name] = _summary_to_dict(
                b_agg, bets_placed=0, calibration=b_cal
            )

        # Paired comparison (first two models, e.g., DeepSeek vs Muse)
        paired_comparison: dict[str, Any] | None = None
        if len(models) >= 2:
            m_a, m_b = models[0], models[1]
            map_a = {str(mkt["market_id"]): (mkt, cs) for mkt, cs, _ in eval_records[mode][m_a]}
            map_b = {str(mkt["market_id"]): (mkt, cs) for mkt, cs, _ in eval_records[mode][m_b]}
            common_ids = sorted(set(map_a) & set(map_b))
            pairs = [
                (str(map_a[mid_key][0]["decision_time"])[:10], map_a[mid_key][1], map_b[mid_key][1])
                for mid_key in common_ids
            ]
            paired_comparison = {
                "model_a": m_a,
                "model_b": m_b,
                "overall": paired_day_blocked_bootstrap(pairs, bootstrap=bootstrap, seed=seed),
                "by_topic": {},
            }
            pairs_by_topic: dict[str, list[tuple[str, ContractScore, ContractScore]]] = {}
            for mid_key in common_ids:
                mkt = map_a[mid_key][0]
                t_name = str(mkt.get("topic") or "other")
                pairs_by_topic.setdefault(t_name, []).append(
                    (str(mkt["decision_time"])[:10], map_a[mid_key][1], map_b[mid_key][1])
                )
            for t_name, t_pairs in sorted(pairs_by_topic.items()):
                paired_comparison["by_topic"][t_name] = paired_day_blocked_bootstrap(
                    t_pairs, bootstrap=bootstrap, seed=seed
                )

        mode_results[mode] = {
            "models": model_summaries,
            "by_topic": topic_breakdowns,
            "paired_comparison": paired_comparison,
        }

    # Mode comparison (pit_news vs blind_prior per model) when both modes ran
    mode_delta: dict[str, Any] = {}
    if "blind_prior" in eval_records and "pit_news" in eval_records:
        for mid in models:
            map_prior = {
                str(mkt["market_id"]): (mkt, cs) for mkt, cs, _ in eval_records["blind_prior"][mid]
            }
            map_news = {
                str(mkt["market_id"]): (mkt, cs) for mkt, cs, _ in eval_records["pit_news"][mid]
            }
            common = sorted(set(map_prior) & set(map_news))
            # A = pit_news, B = blind_prior -> negative brier_diff means pit_news improved Brier!
            pairs_mode = [
                (str(map_news[k][0]["decision_time"])[:10], map_news[k][1], map_prior[k][1])
                for k in common
            ]
            # Also subset strictly to markets where >=1 PIT headline was actually found
            common_with_news = [
                k for k in common if len(map_news[k][0].get("pit_headlines") or []) > 0
            ]
            pairs_with_news = [
                (str(map_news[k][0]["decision_time"])[:10], map_news[k][1], map_prior[k][1])
                for k in common_with_news
            ]
            mode_delta[mid] = {
                "all_matched_markets_pit_news_minus_blind_prior": paired_day_blocked_bootstrap(
                    pairs_mode, bootstrap=bootstrap, seed=seed
                ),
                "markets_with_gdelt_news_pit_news_minus_blind_prior": paired_day_blocked_bootstrap(
                    pairs_with_news, bootstrap=bootstrap, seed=seed
                ),
            }

    report: dict[str, Any] = {
        "backtest_version": BACKTEST_VERSION,
        "generated_at_utc": now.isoformat(),
        "data_provenance": DATA_PROVENANCE_REAL,
        "real_market_verified": True,
        "dataset_sha256": dataset["dataset_sha256"],
        "dataset_cutoff_floor_utc": dataset.get("cutoff_floor_utc"),
        "dataset_markets_total": len(markets),
        "models_evaluated": list(models),
        "modes_evaluated": list(modes),
        "model_cutoffs": {m: MODEL_RELEASE_METADATA[m] for m in models},
        "config": {
            "max_spend_usd": str(max_spend_usd),
            "spread_haircut_bps": spread_haircut_bps,
            "kelly_lambda": kelly_lambda,
            "bankroll_usd": bankroll_usd,
            "max_notional_usd": max_notional_usd,
            "max_output_tokens": max_output_tokens,
            "reasoning_effort": reasoning_effort,
            "venue_profile": venue_profile,
            "bootstrap": bootstrap,
            "seed": seed,
        },
        "spend": {
            "total_spent_usd": f"{total_spent_usd:.8f}",
            "total_reserved_usd": f"{total_reserved_usd:.8f}",
            "max_spend_usd": str(max_spend_usd),
            "halted_on_budget_cap": halted_on_budget_cap,
            "budget_halt_reason": budget_halt_reason,
            "live_ledger_touched": False,
        },
        "leakage_audit": {
            "odds_seen_always_false": True,
            "forbidden_fields_stripped": sorted(FORBIDDEN_PROMPT_FIELDS),
            "leakage_rejected_count": len(leakage_rejected),
            "leakage_rejected": leakage_rejected,
        },
        "call_errors_count": len(call_errors),
        "call_errors": call_errors,
        "results_by_mode": mode_results,
        "mode_delta_pit_news_vs_blind_prior": mode_delta,
        "what_remains_unproven": {
            "book_depth_reconstructed": False,
            "book_depth_note": (
                "CLOB prices-history provides hourly historical prices, not full L2 "
                "orderbook depth; conservative adverse spread haircut "
                f"(+{spread_haircut_bps:.0f} bps) + quadratic taker fees are used as a proxy."
            ),
            "graduation_gate_bypassed": False,
            "graduation_gate_note": (
                "Offline historical backtest is research evidence only and cannot bypass "
                "live forward paper scoring or src/venues/graduation_gate.py."
            ),
            "regime_generalization": (
                "Post-Nov-10 window reflects recent resolved markets only; edge can decay "
                "or flip across market regimes."
            ),
        },
        "per_market_records": per_market_records,
    }
    digest_payload = {k: v for k, v in report.items() if k != "generated_at_utc"}
    report["reproducibility_sha256"] = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    return report


def render_markdown_report(report: Mapping[str, Any]) -> str:
    """Render a plain-English + quantitative Markdown report from a backtest JSON dict."""
    lines: list[str] = []
    lines.append("# Post-Cutoff Polymarket Backtest Report (SPEC-W7-06k)")
    lines.append("")
    lines.append(
        f"- **Generated (UTC):** `{report['generated_at_utc']}`\n"
        f"- **Data provenance:** `{report['data_provenance']}` "
        f"(dataset SHA-256: `{str(report['dataset_sha256'])[:16]}`)\n"
        f"- **Reproducibility SHA-256:** `{str(report['reproducibility_sha256'])[:16]}`\n"
        f"- **Models tested:** {', '.join(f'`{m}`' for m in report['models_evaluated'])}\n"
        f"- **Modes tested:** {', '.join(f'`{m}`' for m in report['modes_evaluated'])}\n"
        f"- **Total OpenRouter spend:** `${report['spend']['total_spent_usd']}` "
        f"/ `${report['spend']['max_spend_usd']}` cap "
        f"(halted on cap: `{report['spend']['halted_on_budget_cap']}`, live ledger untouched: `True`)\n"
        f"- **Anti-leakage audit:** `odds_seen=False` on every call; "
        f"`{report['leakage_audit']['leakage_rejected_count']}` pre-cutoff/invalid markets blocked; "
        f"`{report['call_errors_count']}` call/parse errors."
    )
    lines.append("")
    lines.append("## Hard Release-Date Floors (Leakage Prevention)")
    lines.append("")
    lines.append("| Model | OpenRouter Release (UTC) | Hard Cutoff Floor (UTC) |")
    lines.append("|---|---|---|")
    for mid, meta in report["model_cutoffs"].items():
        lines.append(
            f"| `{mid}` | `{meta['openrouter_created_utc']}` | `{meta['hard_cutoff_utc']}` |"
        )
    lines.append("")

    for mode, mdata in report["results_by_mode"].items():
        lines.append(f"## Mode: `{mode}`")
        lines.append("")
        lines.append(
            "| Forecaster | N | Bets | Mean Brier (↓) | Market Brier | BSS (↑) | BSS 95% CI | "
            "Net Paper PnL ($) | Fees ($) | AI Cost ($) | ECE (↓) |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|")
        for name, stats in mdata["models"].items():
            ci_str = f"[{stats['bss_ci_low']:+.4f}, {stats['bss_ci_high']:+.4f}]"
            lines.append(
                f"| `{name}` | {stats['n']} | {stats['bets_placed']} | "
                f"{stats['mean_brier_model']:.4f} | {stats['mean_brier_market']:.4f} | "
                f"{stats['brier_skill']:+.4f} | {ci_str} | "
                f"{stats['total_paper_pnl_usd']:+.2f} | {stats['total_fees_usd']:.2f} | "
                f"{stats['total_intel_cost_usd']:.5f} | {stats['calibration_ece']:.4f} |"
            )
        lines.append("")

        paired = mdata.get("paired_comparison")
        if paired:
            ov = paired["overall"]
            lines.append(
                f"### Paired Day-Blocked Bootstrap: `{paired['model_a']}` minus `{paired['model_b']}`"
            )
            lines.append("")
            lines.append(
                f"- **Matched markets:** `{ov['n_paired_markets']}` across `{ov['n_decision_days']}` decision day(s)\n"
                f"- **Brier diff (A − B, negative favors A):** `{ov['brier_diff_a_minus_b']:+.4f}` "
                f"(95% CI `[{ov['brier_diff_ci_low']:+.4f}, {ov['brier_diff_ci_high']:+.4f}]`, "
                f"P(A better Brier) = `{ov['p_a_better_brier']:.1%}`)\n"
                f"- **BSS diff (A − B, positive favors A):** `{ov['bss_diff_a_minus_b']:+.4f}` "
                f"(95% CI `[{ov['bss_diff_ci_low']:+.4f}, {ov['bss_diff_ci_high']:+.4f}]`)\n"
                f"- **Net Paper PnL diff (A − B):** `${ov['net_pnl_diff_a_minus_b']:+.2f}` "
                f"(95% CI `[${ov['net_pnl_diff_ci_low']:+.2f}, ${ov['net_pnl_diff_ci_high']:+.2f}]`, "
                f"P(A better PnL) = `{ov['p_a_better_pnl']:.1%}`)"
            )
            lines.append("")

        by_topic = mdata.get("by_topic") or {}
        if by_topic:
            lines.append("### Topic Breakdown")
            lines.append("")
            lines.append("| Topic | Model | N | Bets | Mean Brier | Market Brier | BSS | Net PnL ($) |")
            lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
            for topic_name, t_models in sorted(by_topic.items()):
                for mid, stats in t_models.items():
                    lines.append(
                        f"| `{topic_name}` | `{mid}` | {stats['n']} | {stats['bets_placed']} | "
                        f"{stats['mean_brier_model']:.4f} | {stats['mean_brier_market']:.4f} | "
                        f"{stats['brier_skill']:+.4f} | {stats['total_paper_pnl_usd']:+.2f} |"
                    )
            lines.append("")

    if report.get("mode_delta_pit_news_vs_blind_prior"):
        lines.append("## Information Ablation: `pit_news` minus `blind_prior`")
        lines.append("")
        for mid, delta_info in report["mode_delta_pit_news_vs_blind_prior"].items():
            ov = delta_info["all_matched_markets_pit_news_minus_blind_prior"]
            wn = delta_info["markets_with_gdelt_news_pit_news_minus_blind_prior"]
            lines.append(
                f"- **`{mid}` (all {ov['n_paired_markets']} matched):** "
                f"Brier diff `{ov['brier_diff_a_minus_b']:+.4f}` "
                f"(95% CI `[{ov['brier_diff_ci_low']:+.4f}, {ov['brier_diff_ci_high']:+.4f}]`), "
                f"PnL diff `${ov['net_pnl_diff_a_minus_b']:+.2f}`"
            )
            if wn["n_paired_markets"] > 0:
                lines.append(
                    f"  - *Subset with >=1 PIT GDELT headline ({wn['n_paired_markets']} markets):* "
                    f"Brier diff `{wn['brier_diff_a_minus_b']:+.4f}` "
                    f"(95% CI `[{wn['brier_diff_ci_low']:+.4f}, {wn['brier_diff_ci_high']:+.4f}]`), "
                    f"PnL diff `${wn['net_pnl_diff_a_minus_b']:+.2f}`"
                )
        lines.append("")

    lines.append("## What Remains Unproven (Honesty Disclosures)")
    lines.append("")
    unp = report["what_remains_unproven"]
    lines.append(f"- **L2 Orderbook Depth (`book_depth_reconstructed={unp['book_depth_reconstructed']}`):** {unp['book_depth_note']}")
    lines.append(f"- **Live Graduation Gate (`graduation_gate_bypassed={unp['graduation_gate_bypassed']}`):** {unp['graduation_gate_note']}")
    lines.append(f"- **Regime Generalization:** {unp['regime_generalization']}")
    lines.append("")
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run leakage-proof post-cutoff Polymarket backtest (SPEC-W7-06k)."
    )
    parser.add_argument("--dataset", required=True, help="Path to PIT dataset JSON from fetch_polymarket_pit_history.py")
    parser.add_argument(
        "--models",
        default=",".join(DEFAULT_MODELS),
        help="Comma-separated OpenRouter model IDs (must exist in MODEL_HARD_CUTOFF_UTC).",
    )
    parser.add_argument(
        "--modes",
        default=",".join(VALID_MODES),
        help="Comma-separated info modes: blind_prior,pit_news",
    )
    parser.add_argument(
        "--max-spend-usd",
        default=str(DEFAULT_MAX_SPEND_USD),
        help="Hard isolated backtest OpenRouter spend ceiling in USD (default: 1.00).",
    )
    parser.add_argument(
        "--spread-haircut-bps",
        type=float,
        default=DEFAULT_SPREAD_HAIRCUT_BPS,
        help="Conservative adverse spread/slippage haircut in bps (default: 200 = +2 cents).",
    )
    parser.add_argument("--kelly-lambda", type=float, default=DEFAULT_KELLY_LAMBDA)
    parser.add_argument("--bankroll-usd", type=float, default=DEFAULT_BANKROLL_USD)
    parser.add_argument("--max-notional-usd", type=float, default=DEFAULT_MAX_NOTIONAL_USD)
    parser.add_argument("--max-output-tokens", type=int, default=DEFAULT_MAX_OUTPUT_TOKENS)
    parser.add_argument(
        "--reasoning-effort",
        default=DEFAULT_REASONING_EFFORT,
        help="OpenRouter reasoning effort (e.g. 'low', 'minimal', 'medium', or 'none' to omit).",
    )
    parser.add_argument("--bootstrap", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--call-delay-seconds", type=float, default=0.05)
    parser.add_argument("--out-json", required=True, help="Output path for canonical JSON report.")
    parser.add_argument("--out-md", required=True, help="Output path for Markdown summary report.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    dataset_path = Path(args.dataset)
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    models = tuple(m.strip() for m in str(args.models).split(",") if m.strip())
    modes = tuple(m.strip() for m in str(args.modes).split(",") if m.strip())
    try:
        max_spend = Decimal(str(args.max_spend_usd).strip())
    except InvalidOperation as exc:
        raise SystemExit(f"invalid --max-spend-usd: {exc}") from exc

    raw_effort = str(args.reasoning_effort).strip().lower() if args.reasoning_effort is not None else "none"
    reasoning_effort = None if raw_effort in {"", "none", "null"} else raw_effort

    report = run_post_cutoff_backtest(
        dataset,
        models=models,
        modes=modes,
        max_spend_usd=max_spend,
        spread_haircut_bps=args.spread_haircut_bps,
        kelly_lambda=args.kelly_lambda,
        bankroll_usd=args.bankroll_usd,
        max_notional_usd=args.max_notional_usd,
        max_output_tokens=args.max_output_tokens,
        reasoning_effort=reasoning_effort,
        bootstrap=args.bootstrap,
        seed=args.seed,
        call_delay_seconds=args.call_delay_seconds,
    )

    out_json = Path(args.out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(
        json.dumps(report, indent=2, sort_keys=False, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    out_md = Path(args.out_md)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(render_markdown_report(report), encoding="utf-8")

    print(
        f"[pm_post_cutoff_backtest] models={models} modes={modes} "
        f"spent=${report['spend']['total_spent_usd']} "
        f"halted={report['spend']['halted_on_budget_cap']} "
        f"errors={report['call_errors_count']} "
        f"sha256={report['reproducibility_sha256'][:16]}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
