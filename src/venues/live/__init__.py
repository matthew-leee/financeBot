"""Wave 7B live-adapter interface contract and dual-latch schema.

This module is strictly AST-pure: it defines the abstract
``BaseLiveAdapter`` protocol and the ``verify_live_arm`` dual-latch
verifier.  It performs no network I/O, no order submission and no
cryptographic signing.  Concrete Wave 7B adapters (SPEC-W7-07+) must
live in separate modules and are reviewed per engine after graduation.

Dual latch (both required, fail closed):

1. Env var ``FINANCEBOT_LIVE_<VENUE_UPPER>_ARMED`` strictly ``"true"``.
2. Owner-written JSON file ``models/live_arm/<engine>.json`` carrying
   matching ``engine_id`` / ``venue``, ``verdict == "GRADUATE_LIVE"``,
   non-empty ``owner_approved_by`` / ``approved_at`` and a 64-hex
   ``graduation_receipt_sha256`` matching the canonical SHA-256 of a
   ``GRADUATE_LIVE`` receipt from ``ops/graduation_gate.py``. Receipt
   verification is mandatory: :func:`verify_live_arm` refuses
   (``armed=False``) unless a valid graduation receipt is actually
   supplied and its canonical hash matches the arm file; an arm file
   alone (or with a fabricated hash) never arms.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "BaseLiveAdapter",
    "LiveArmError",
    "LiveArmReceipt",
    "LiveArmVerification",
    "arm_env_name",
    "canonical_receipt_sha256",
    "load_live_arm_receipt",
    "require_live_arm",
    "verify_live_arm",
]

_GRADUATE_VERDICT = "GRADUATE_LIVE"
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VOLATILE_RECEIPT_FIELDS = frozenset({"generated_at", "receipt_sha256"})


class LiveArmError(RuntimeError):
    """Raised by :func:`require_live_arm` when either latch is missing."""


def arm_env_name(venue: str) -> str:
    """Return the arm env var name for ``venue`` (upper-cased)."""
    if not isinstance(venue, str) or not venue.strip():
        raise LiveArmError("venue must be a non-empty string")
    return f"FINANCEBOT_LIVE_{venue.strip().upper()}_ARMED"


def canonical_json(payload: Any) -> str:
    """Canonical JSON used for graduation-receipt hashing."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def canonical_receipt_sha256(payload: Mapping[str, Any]) -> str:
    """SHA-256 of the receipt payload excluding volatile fields."""
    body = {
        str(key): value
        for key, value in dict(payload).items()
        if str(key) not in _VOLATILE_RECEIPT_FIELDS
    }
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value.strip()))


@dataclass(frozen=True)
class LiveArmReceipt:
    """Frozen owner arm receipt; construction is fail-closed on shape."""

    engine_id: str
    venue: str
    verdict: str
    owner_approved_by: str
    approved_at: str
    graduation_receipt_sha256: str

    def __post_init__(self) -> None:
        for name in (
            "engine_id",
            "venue",
            "verdict",
            "owner_approved_by",
            "approved_at",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
            object.__setattr__(self, name, value.strip())
        digest = str(self.graduation_receipt_sha256).strip().lower()
        if not _is_sha256(digest):
            raise ValueError("graduation_receipt_sha256 must be 64-hex")
        object.__setattr__(self, "graduation_receipt_sha256", digest)

    def to_dict(self) -> dict[str, str]:
        return {
            "engine_id": self.engine_id,
            "venue": self.venue,
            "verdict": self.verdict,
            "owner_approved_by": self.owner_approved_by,
            "approved_at": self.approved_at,
            "graduation_receipt_sha256": self.graduation_receipt_sha256,
        }


@dataclass(frozen=True)
class LiveArmVerification:
    """Structured verification result; never raises."""

    armed: bool
    reasons: tuple[str, ...] = ()
    engine_id: str = ""
    venue: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "reasons", tuple(str(r) for r in self.reasons))


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _default_arm_path(engine_id: str) -> Path:
    return _repo_root() / "models" / "live_arm" / f"{engine_id}.json"


def load_live_arm_receipt(path: Any) -> LiveArmReceipt:
    """Load and shape-validate an owner arm file; raises ``LiveArmError``."""
    location = Path(path)
    try:
        text = location.read_text(encoding="utf-8")
    except OSError as exc:
        raise LiveArmError(f"arm file is not readable: {location}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise LiveArmError(f"arm file is not valid UTF-8: {location}: {exc}") from exc
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LiveArmError(f"arm file is not valid JSON: {location}: {exc}") from exc
    if not isinstance(document, dict):
        raise LiveArmError(f"arm file root must be a JSON object: {location}")
    required = (
        "engine_id",
        "venue",
        "verdict",
        "owner_approved_by",
        "approved_at",
        "graduation_receipt_sha256",
    )
    for key in required:
        if key not in document:
            raise LiveArmError(f"arm file is missing required key: {key}")
    try:
        return LiveArmReceipt(
            engine_id=str(document["engine_id"]),
            venue=str(document["venue"]),
            verdict=str(document["verdict"]),
            owner_approved_by=str(document["owner_approved_by"]),
            approved_at=str(document["approved_at"]),
            graduation_receipt_sha256=str(document["graduation_receipt_sha256"]),
        )
    except ValueError as exc:
        raise LiveArmError(f"arm file is invalid: {location}: {exc}") from exc


def _receipt_engine_verdict(
    receipt: Mapping[str, Any], engine_id: str
) -> str | None:
    """Extract the verdict for ``engine_id`` from a graduation receipt."""
    if not isinstance(receipt, Mapping):
        return None
    # Direct engine entry: {"engines": {...}} or {"verdicts": {...}}.
    for container_key in ("engines", "verdicts", "results", "engine_verdicts"):
        container = receipt.get(container_key)
        if isinstance(container, Mapping) and engine_id in container:
            entry = container[engine_id]
            if isinstance(entry, Mapping):
                verdict = entry.get("verdict")
                return str(verdict) if isinstance(verdict, str) else None
            if isinstance(entry, str):
                return entry
    # Top-level single-engine receipt.
    if receipt.get("engine_id") == engine_id and isinstance(
        receipt.get("verdict"), str
    ):
        return str(receipt["verdict"])
    return None


def _load_graduation_receipt(
    graduation_receipt: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(document, error)`` for a receipt object or path."""
    if graduation_receipt is None:
        return None, None
    # Object with to_dict() (e.g. GraduationGateReport).
    if hasattr(graduation_receipt, "to_dict"):
        try:
            document = graduation_receipt.to_dict()  # type: ignore[operator]
        except Exception as exc:  # noqa: BLE001
            return None, f"graduation receipt to_dict failed: {type(exc).__name__}"
        if not isinstance(document, dict):
            return None, "graduation receipt to_dict must return an object"
        return document, None
    # Path to a JSON receipt file.
    if isinstance(graduation_receipt, (str, Path)):
        location = Path(graduation_receipt)
        try:
            document = json.loads(location.read_text(encoding="utf-8"))
        except OSError as exc:
            return None, f"graduation receipt is not readable: {location}: {exc}"
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, f"graduation receipt is not valid JSON: {location}: {exc}"
        if not isinstance(document, dict):
            return None, "graduation receipt root must be a JSON object"
        return document, None
    if isinstance(graduation_receipt, Mapping):
        return dict(graduation_receipt), None
    return None, "graduation receipt must be a mapping, a path, or None"


def verify_live_arm(
    engine_id: Any,
    venue: Any,
    *,
    arm_file_path: Any = None,
    graduation_receipt: Any = None,
    env: Any = None,
) -> LiveArmVerification:
    """Verify both latches for ``engine_id`` on ``venue``; never raises.

    ``graduation_receipt`` is mandatory: without a supplied receipt
    whose canonical hash matches the arm file's
    ``graduation_receipt_sha256`` and whose verdict for the engine is
    ``GRADUATE_LIVE``, this refuses (``armed=False``).
    """
    reasons: list[str] = []
    if not isinstance(engine_id, str) or not engine_id.strip():
        return LiveArmVerification(
            armed=False,
            reasons=("engine_id must be a non-empty string",),
            venue=str(venue) if isinstance(venue, str) else "",
        )
    engine = engine_id.strip()
    if "/" in engine or "\\" in engine or engine in (".", ".."):
        return LiveArmVerification(
            armed=False,
            reasons=(f"engine_id {engine!r} is not a valid engine identifier",),
            venue=str(venue) if isinstance(venue, str) else "",
        )
    if not isinstance(venue, str) or not venue.strip():
        return LiveArmVerification(
            armed=False,
            reasons=("venue must be a non-empty string",),
            engine_id=engine,
        )
    venue_value = venue.strip()
    try:
        env_name = arm_env_name(venue_value)
    except LiveArmError as exc:
        return LiveArmVerification(
            armed=False,
            reasons=(str(exc),),
            engine_id=engine,
        )

    # Latch 1: env var strictly "true".
    environ: Mapping[str, Any] = os.environ if env is None else env  # type: ignore[assignment]
    if not isinstance(environ, Mapping):
        return LiveArmVerification(
            armed=False,
            reasons=("env must be a mapping",),
            engine_id=engine,
            venue=venue_value,
        )
    env_value = environ.get(env_name)
    if env_value != "true":
        reasons.append(f"missing_or_invalid_env:{env_name} must be exactly 'true'")

    # Latch 2: owner arm file.
    location = (
        Path(arm_file_path) if arm_file_path is not None else _default_arm_path(engine)
    )
    receipt: LiveArmReceipt | None = None
    try:
        receipt = load_live_arm_receipt(location)
    except LiveArmError as exc:
        reasons.append(str(exc))
    if receipt is not None:
        if receipt.engine_id != engine:
            reasons.append(
                f"engine_mismatch: expected {engine!r} got {receipt.engine_id!r}"
            )
        if receipt.venue.lower() != venue_value.lower():
            reasons.append(
                f"venue_mismatch: expected {venue_value!r} got {receipt.venue!r}"
            )
        if receipt.verdict != _GRADUATE_VERDICT:
            reasons.append(
                f"verdict_not_graduate_live: {receipt.verdict!r} != '{_GRADUATE_VERDICT}'"
            )
        if not receipt.owner_approved_by.strip():
            reasons.append("owner_approved_by is empty")
        if not receipt.approved_at.strip():
            reasons.append("approved_at is empty")
        if not _is_sha256(receipt.graduation_receipt_sha256):
            reasons.append("graduation_receipt_sha256 is not 64-hex")

        # Mandatory receipt hash + verdict verification: an arm file
        # alone never arms. Without a supplied GRADUATE_LIVE receipt
        # from ops/graduation_gate.py we must refuse (fail closed).
        document, error = _load_graduation_receipt(graduation_receipt)
        if graduation_receipt is None:
            reasons.append(
                "graduation receipt required: refusing to arm without a "
                "verified GRADUATE_LIVE receipt from ops/graduation_gate.py"
            )
        elif error is not None:
            reasons.append(error)
        elif document is None:
            reasons.append(
                "graduation receipt required: refusing to arm without a "
                "verified GRADUATE_LIVE receipt from ops/graduation_gate.py"
            )
        else:
            computed = canonical_receipt_sha256(document)
            reported = str(document.get("receipt_sha256", "")).strip().lower()
            if not _is_sha256(reported):
                reasons.append("graduation receipt receipt_sha256 is not 64-hex")
            elif reported != computed:
                reasons.append("graduation receipt hash mismatch")
            elif reported != receipt.graduation_receipt_sha256.strip().lower():
                reasons.append("arm receipt hash does not match graduation receipt")
            engine_verdict = _receipt_engine_verdict(document, engine)
            if engine_verdict != _GRADUATE_VERDICT:
                reasons.append(
                    f"graduation verdict for {engine!r} is {engine_verdict!r}, "
                    f"expected '{_GRADUATE_VERDICT}'"
                )

    return LiveArmVerification(
        armed=len(reasons) == 0,
        reasons=tuple(reasons),
        engine_id=engine,
        venue=venue_value,
    )


def require_live_arm(
    engine_id: Any,
    venue: Any,
    *,
    arm_file_path: Any = None,
    graduation_receipt: Any = None,
    env: Any = None,
) -> LiveArmVerification:
    """Performing the live-arm gate; raises ``LiveArmError`` if not armed."""
    verification = verify_live_arm(
        engine_id,
        venue,
        arm_file_path=arm_file_path,
        graduation_receipt=graduation_receipt,
        env=env,
    )
    if not verification.armed:
        raise LiveArmError(
            f"live arm refused for engine={verification.engine_id!r} "
            f"venue={verification.venue!r}: {'; '.join(verification.reasons)}"
        )
    return verification


class BaseLiveAdapter(ABC):
    """Abstract Wave 7B live-adapter contract (no execution code here).

    Concrete per-engine adapters (SPEC-W7-07+) subclass this contract;
    this file must remain free of network and signing code.
    """

    @property
    @abstractmethod
    def venue_name(self) -> str:
        """Venue identifier this adapter serves (e.g. ``"polymarket"``)."""
        raise NotImplementedError

    @abstractmethod
    def is_armed(self) -> bool:
        """Return True only when both latches verify for this adapter."""
        raise NotImplementedError

    @abstractmethod
    def fetch_balances(self) -> Mapping[str, Any]:
        """Return venue balances as a mapping; never fabricated."""
        raise NotImplementedError

    @abstractmethod
    def fetch_positions(self) -> tuple[Mapping[str, Any], ...]:
        """Return open positions; never fabricated."""
        raise NotImplementedError

    @abstractmethod
    def submit_order(self, order: Mapping[str, Any]) -> Mapping[str, Any]:
        """Submit one order; Wave 7 ships no implementation of this."""
        raise NotImplementedError

    @abstractmethod
    def cancel_order(self, order_id: str) -> Mapping[str, Any]:
        """Cancel one order by id; Wave 7 ships no implementation."""
        raise NotImplementedError

    @abstractmethod
    def reconcile(self) -> Mapping[str, Any]:
        """Reconcile local state against the venue; no-op in Wave 7."""
        raise NotImplementedError
