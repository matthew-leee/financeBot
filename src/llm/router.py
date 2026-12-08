"""Hybrid 2-tier router (``SPEC-W4-01`` / ``D-031``, ``SPEC-W7-05``).

The default catalog is embedded verbatim from the live-verified snapshot
``tests/llm/fixtures/openrouter_catalog_verified.json`` (2026-12-06) so
``src/`` never reads from ``tests/`` at runtime.  The unit test
``test_catalog_matches_verified_fixture_verbatim`` proves exact parity.

Default routes (``D-031`` + ``SPEC-W7-05``):

* Tier-A ``digestor`` / ``sentiment``:
  ``deepseek/deepseek-v4.1-flash-1017`` -> ``meta/muse-ember``
  (banned models never appear).
* Tier-B ``curator`` (cap 2/day) / ``strategist`` (cap 10/day):
  ``agy/gemini-4-carbon-high`` ->
  ``google/gemini-4-carbon`` -> ``meta/muse-ember`` ->
  ``deepseek/deepseek-v4.1-flash-1017``.
* Tier-B ``pm_forecaster`` / ``pm_rule_auditor`` (``$0`` AGY Carbon,
  cap 30/day each): same AGY Carbon chain as above.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from src.llm.models import ModelSpec, Role, RoleRoute, RouteConfigError

logger = logging.getLogger(__name__)

ROUTER_VERSION = "2.0.0"
MODEL_VERIFICATION_MAX_AGE_DAYS = 30
CATALOG_EXPIRY_WARNING_DAYS = 7
BANNED_MODELS = frozenset({"z-ai/glm-5.3-flash", "z-ai/glm-5.3-flash-20260826", "openai/gpt-6.1-terra"})

_BANNED_SUBSTRINGS = ("glm-5.3-flash", "gpt-6.1-terra")


def _is_banned_model_id(model_id: str) -> bool:
    lowered = str(model_id).lower()
    return model_id in BANNED_MODELS or any(s in lowered for s in _BANNED_SUBSTRINGS)

_VERIFIED_AT = datetime(2026, 12, 6, 0, 0, 0, tzinfo=timezone.utc)


def check_catalog_expiry_warning(
    now: datetime | None = None,
    *,
    verified_at: datetime | None = None,
    max_age_days: int = MODEL_VERIFICATION_MAX_AGE_DAYS,
    warn_days: int = CATALOG_EXPIRY_WARNING_DAYS,
) -> dict[str, Any]:
    """Structured 7-day expiry warning for the verified model catalog.

    Returns a dict describing freshness and emits a ``logger.warning``
    (and only then) when the catalog enters its final ``warn_days`` window
    before ``verified_at + max_age_days`` expiry — or is already expired.
    Never raises on stale data: an already-expired catalog reports
    ``expired=True`` with a warning, so the refresh can never die silently.
    """
    current = now if now is not None else datetime.now(timezone.utc)
    if not isinstance(current, datetime):
        raise ValueError("now must be a datetime")
    if current.tzinfo is None or current.utcoffset() is None:
        current = current.replace(tzinfo=timezone.utc)
    verified = verified_at if verified_at is not None else _VERIFIED_AT
    if not isinstance(verified, datetime):
        raise ValueError("verified_at must be a datetime")
    if verified.tzinfo is None or verified.utcoffset() is None:
        verified = verified.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    verified = verified.astimezone(timezone.utc)
    expires_at = verified + timedelta(days=int(max_age_days))
    days_until_expiry = (expires_at - current).total_seconds() / 86400.0
    warn_from = expires_at - timedelta(days=int(warn_days))
    expired = current >= expires_at
    is_expiring_soon = (not expired) and current >= warn_from
    if expired:
        level = "expired"
        warning: str | None = (
            f"[router] CATALOG EXPIRED: verified_at={verified.isoformat()} "
            f"expired at {expires_at.isoformat()} ({days_until_expiry:.2f} days "
            "remaining); re-verify model prices immediately"
        )
    elif is_expiring_soon:
        level = "warning"
        warning = (
            f"[router] CATALOG EXPIRY WARNING: verified_at={verified.isoformat()} "
            f"expires at {expires_at.isoformat()} in {days_until_expiry:.2f} "
            f"days (<= {int(warn_days)}-day window); re-verify before trusting prices"
        )
    else:
        level = "info"
        warning = None
    if warning is not None:
        logger.warning(warning)
    return {
        "verified_at": verified.isoformat(),
        "expires_at": expires_at.isoformat(),
        "now": current.isoformat(),
        "max_age_days": int(max_age_days),
        "warn_days": int(warn_days),
        "days_until_expiry": days_until_expiry,
        "is_expiring_soon": is_expiring_soon,
        "is_expired": expired,
        "level": level,
        "warning": warning,
    }


def _default_catalog() -> dict[str, ModelSpec]:
    """The live-verified catalog, embedded verbatim (prices as Decimal)."""
    deepseek = ModelSpec(
        model_id="deepseek/deepseek-v4.1-flash-1017",
        provider="openrouter",
        tier="A",
        price_in_per_m=Decimal("0.045"),
        price_out_per_m=Decimal("0.25"),
        price_cache_read_per_m=Decimal("0.0025"),
        price_cache_write_per_m=Decimal("0"),
        context_window=1048576,
        supports_structured_outputs=True,
        supports_logprobs=True,
        supports_reasoning_effort=True,
        verified_at=_VERIFIED_AT,
        source=(
            "https://openrouter.ai/api/v1/models/"
            "deepseek/deepseek-v4.1-flash-1017/endpoints"
            "#sha256=0ec8c938c71170f4"
        ),
        canonical_aliases=("deepseek/deepseek-v4.1-flash-20261017",),
        cli_model_arg=None,
    )
    ember = ModelSpec(
        model_id="meta/muse-ember",
        provider="openrouter",
        tier="A",
        price_in_per_m=Decimal("0.1"),
        price_out_per_m=Decimal("0.5"),
        price_cache_read_per_m=Decimal("0.004"),
        price_cache_write_per_m=Decimal("0.125"),
        context_window=1048576,
        supports_structured_outputs=True,
        supports_logprobs=False,
        supports_reasoning_effort=True,
        verified_at=_VERIFIED_AT,
        source=(
            "https://openrouter.ai/api/v1/models/meta/muse-ember/endpoints"
            "#sha256=edb7b17fc46b9f1c"
        ),
        canonical_aliases=("meta/muse-ember-20261109",),
        cli_model_arg=None,
    )
    carbon_or = ModelSpec(
        model_id="google/gemini-4-carbon",
        provider="openrouter",
        tier="B",
        price_in_per_m=Decimal("2"),
        price_out_per_m=Decimal("10"),
        price_cache_read_per_m=Decimal("0.1"),
        price_cache_write_per_m=Decimal("0.1875"),
        context_window=1048576,
        supports_structured_outputs=True,
        supports_logprobs=False,
        supports_reasoning_effort=True,
        verified_at=_VERIFIED_AT,
        source=(
            "https://openrouter.ai/api/v1/models/google/gemini-4-carbon/endpoints"
            "#sha256=3a3e2a62f9eb8990"
        ),
        canonical_aliases=("google/gemini-4-carbon-20261110",),
        cli_model_arg=None,
    )
    carbon_agy = ModelSpec(
        model_id="agy/gemini-4-carbon-high",
        provider="antigravity",
        tier="B",
        price_in_per_m=Decimal("0"),
        price_out_per_m=Decimal("0"),
        price_cache_read_per_m=Decimal("0"),
        price_cache_write_per_m=Decimal("0"),
        context_window=1048576,
        supports_structured_outputs=True,
        supports_logprobs=False,
        supports_reasoning_effort=False,
        verified_at=_VERIFIED_AT,
        source="local://agy-cli/1.5.25/models#sha256=3ba463adb97d67c2",
        canonical_aliases=("gemini-4-carbon-high",),
        cli_model_arg="gemini-4-carbon-high",
    )
    return {
        deepseek.model_id: deepseek,
        ember.model_id: ember,
        carbon_or.model_id: carbon_or,
        carbon_agy.model_id: carbon_agy,
    }


def _default_routes(catalog: Mapping[str, ModelSpec]) -> dict[Role, RoleRoute]:
    deepseek = catalog["deepseek/deepseek-v4.1-flash-1017"]
    ember = catalog["meta/muse-ember"]
    carbon_or = catalog["google/gemini-4-carbon"]
    carbon_agy = catalog["agy/gemini-4-carbon-high"]
    tier_b_fallbacks = (carbon_or, ember, deepseek)
    return {
        "digestor": RoleRoute(
            role="digestor",
            tier="A",
            primary=deepseek,
            fallbacks=(ember,),
            max_output_tokens=4096,
            temperature=0.0,
            require_structured=True,
            require_logprobs=False,
            reasoning_effort=None,
            daily_call_cap=None,
        ),
        "sentiment": RoleRoute(
            role="sentiment",
            tier="A",
            primary=deepseek,
            fallbacks=(ember,),
            max_output_tokens=12288,
            temperature=0.0,
            require_structured=True,
            require_logprobs=False,
            reasoning_effort=None,
            daily_call_cap=None,
        ),
        "curator": RoleRoute(
            role="curator",
            tier="B",
            primary=carbon_agy,
            fallbacks=tier_b_fallbacks,
            max_output_tokens=24576,
            temperature=0.0,
            require_structured=True,
            require_logprobs=False,
            reasoning_effort="high",
            daily_call_cap=2,
        ),
        "strategist": RoleRoute(
            role="strategist",
            tier="B",
            primary=carbon_agy,
            fallbacks=tier_b_fallbacks,
            max_output_tokens=8192,
            temperature=0.0,
            require_structured=True,
            require_logprobs=False,
            reasoning_effort="high",
            daily_call_cap=10,
        ),
        "pm_forecaster": RoleRoute(
            role="pm_forecaster",
            tier="B",
            primary=carbon_agy,
            fallbacks=tier_b_fallbacks,
            max_output_tokens=8192,
            temperature=0.0,
            require_structured=True,
            require_logprobs=False,
            reasoning_effort="high",
            daily_call_cap=30,
        ),
        "pm_rule_auditor": RoleRoute(
            role="pm_rule_auditor",
            tier="B",
            primary=carbon_agy,
            fallbacks=tier_b_fallbacks,
            max_output_tokens=8192,
            temperature=0.0,
            require_structured=True,
            require_logprobs=False,
            reasoning_effort="high",
            daily_call_cap=30,
        ),
    }


# Module-level defaults (real specs, built eagerly for importers/tests).
DEFAULT_CATALOG: dict[str, ModelSpec] = _default_catalog()
DEFAULT_ROUTES: dict[Role, RoleRoute] = _default_routes(DEFAULT_CATALOG)


def default_catalog() -> dict[str, ModelSpec]:
    """Return a fresh copy of the embedded verified catalog mapping."""
    return dict(DEFAULT_CATALOG)


def default_routes(
    catalog: Mapping[str, ModelSpec] | None = None,
) -> dict[Role, RoleRoute]:
    """Return a fresh copy of the D-031 default routes."""
    return dict(_default_routes(dict(DEFAULT_CATALOG) if catalog is None else catalog))


@dataclass(frozen=True)
class ResolvedRoute:
    """Result of ``Router.resolve_route``.

    Carries the resolved ``RoleRoute`` plus why it was chosen and whether
    the catalog is still fresh.  Convenience properties delegate to the
    wrapped route so callers that only need the route can read
    ``.role`` / ``.primary`` / ``.tier`` directly.
    """

    route: RoleRoute
    reason: str | None = None
    is_fresh: bool = True
    freshness_warnings: tuple[str, ...] | list[str] = field(default_factory=list)

    @property
    def role(self) -> Role:  # type: ignore[override]
        return self.route.role

    @property
    def tier(self):  # type: ignore[override]
        return self.route.tier

    @property
    def primary(self) -> ModelSpec:
        return self.route.primary

    @property
    def fallbacks(self) -> tuple[ModelSpec, ...]:
        return self.route.fallbacks


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Router:
    """Role-separated hybrid router with fail-closed catalog validation."""

    def __init__(
        self,
        catalog: Mapping[str, ModelSpec] | None = None,
        routes: Mapping[Role, RoleRoute] | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        max_verification_age_days: int = MODEL_VERIFICATION_MAX_AGE_DAYS,
    ) -> None:
        if isinstance(max_verification_age_days, bool) or not isinstance(
            max_verification_age_days, int
        ):
            raise RouteConfigError("max_verification_age_days must be an int")
        if max_verification_age_days <= 0:
            raise RouteConfigError("max_verification_age_days must be > 0")
        self.max_verification_age_days = max_verification_age_days
        self._clock: Callable[[], datetime] = clock or _utc_now

        resolved_catalog = (
            dict(DEFAULT_CATALOG) if catalog is None else dict(catalog)
        )
        # Validate every catalog spec (I1 + I3) even if not routed: an
        # unverified / float-priced spec must never sit in the catalog.
        for key, spec in resolved_catalog.items():
            if not isinstance(spec, ModelSpec):
                raise RouteConfigError(f"catalog[{key!r}] must be a ModelSpec")
            self._validate_spec(spec, context=f"catalog[{key!r}]")

        resolved_routes = (
            dict(DEFAULT_ROUTES)
            if routes is None
            else dict(routes)  # type: ignore[arg-type]
        )
        for role_key, route in resolved_routes.items():
            if role_key not in (
                "digestor", "sentiment", "curator", "strategist",
                "pm_forecaster", "pm_rule_auditor",
            ):
                raise RouteConfigError(f"unknown role in routes: {role_key!r}")
            if not isinstance(route, RoleRoute):
                raise RouteConfigError(f"routes[{role_key!r}] must be a RoleRoute")
            if route.role != role_key:
                raise RouteConfigError(
                    f"routes key {role_key!r} does not match route.role "
                    f"{route.role!r}"
                )
            # Runnable specs (primary + fallbacks) must all be verified.
            self._validate_spec(route.primary, context=f"route {role_key!r} primary")
            for i, spec in enumerate(route.fallbacks):
                self._validate_spec(
                    spec, context=f"route {role_key!r} fallback[{i}]"
                )
            # Catalog binding: every runnable spec must be listed and match.
            for spec in (route.primary, *route.fallbacks):
                bound = resolved_catalog.get(spec.model_id)
                if bound != spec:
                    raise RouteConfigError(
                        f"route {role_key!r} model {spec.model_id!r} not in catalog "
                        "or does not match catalog entry"
                    )
                # Banned models are never runnable (D-033).
                if _is_banned_model_id(spec.model_id) or any(
                    _is_banned_model_id(a) for a in getattr(spec, "canonical_aliases", ())
                ):
                    raise RouteConfigError(
                        f"route {role_key!r} must not use banned model "
                        f"{spec.model_id!r}"
                    )
            # I2: capability requirements.
            for spec in (route.primary, *route.fallbacks):
                if route.require_structured and not spec.supports_structured_outputs:
                    raise RouteConfigError(
                        f"model {spec.model_id!r} does not support structured "
                        f"outputs required by role {role_key!r}"
                    )
                if route.require_logprobs and not spec.supports_logprobs:
                    raise RouteConfigError(
                        f"model {spec.model_id!r} does not support logprobs "
                        f"required by role {role_key!r}"
                    )

        self.catalog: dict[str, ModelSpec] = resolved_catalog
        self.routes: dict[Role, RoleRoute] = resolved_routes  # type: ignore[assignment]

    @staticmethod
    def _validate_spec(spec: ModelSpec, *, context: str) -> None:
        # D-033: banned models are rejected in catalog and routes alike.
        _aliases = getattr(spec, "canonical_aliases", ()) or ()
        for candidate in (getattr(spec, "model_id", None), *_aliases):
            if isinstance(candidate, str) and _is_banned_model_id(candidate):
                raise RouteConfigError(f"{context}: model {candidate!r} is permanently banned (D-033)")
        # I1: timezone-aware verified_at + non-empty source.
        verified_at = getattr(spec, "verified_at", None)
        if not isinstance(verified_at, datetime):
            raise RouteConfigError(f"{context}: verified_at must be a datetime")
        if verified_at.tzinfo is None or verified_at.utcoffset() is None:
            raise RouteConfigError(f"{context}: verified_at must be tz-aware UTC")
        if verified_at.utcoffset() != timedelta(0):
            raise RouteConfigError(f"{context}: verified_at must be UTC")
        source = getattr(spec, "source", None)
        if not isinstance(source, str) or not source.strip():
            raise RouteConfigError(f"{context}: source must be non-empty")
        # I3: Decimal prices >= 0 (float/int/bool rejected).
        for name in (
            "price_in_per_m",
            "price_out_per_m",
            "price_cache_read_per_m",
            "price_cache_write_per_m",
        ):
            value = getattr(spec, name, None)
            if isinstance(value, bool) or not isinstance(value, Decimal):
                raise RouteConfigError(
                    f"{context}: {name} must be Decimal "
                    f"(got {type(value).__name__})"
                )
            if not value.is_finite() or value < 0:
                raise RouteConfigError(f"{context}: {name} must be finite >= 0")

    def route_for(self, role: Role) -> RoleRoute:
        """Return the route for ``role``; unknown roles fail closed."""
        try:
            route = self.routes.get(role)  # type: ignore[arg-type]
        except TypeError:
            route = None
        if route is None:
            raise RouteConfigError(f"unknown role: {role!r}")
        return route

    def check_catalog_freshness(
        self, now: datetime | None = None
    ) -> tuple[bool, list[str]]:
        """Return ``(is_fresh, warnings)`` without raising on stale data.

        A stale catalog logs a loud warning and degrades cleanly; it must
        never crash the running service.
        """
        current = now if now is not None else self._clock()
        if not isinstance(current, datetime):
            raise RouteConfigError("now must be a datetime")
        if current.tzinfo is None or current.utcoffset() is None:
            current = current.replace(tzinfo=timezone.utc)
        warnings: list[str] = []
        limit = timedelta(days=self.max_verification_age_days)
        # Union catalog + runnable route specs (earliest verified_at per id)
        # so a stale runnable spec can never be reported fresh.
        earliest: dict[str, datetime] = {}
        for model_id, spec in self.catalog.items():
            prev = earliest.get(model_id)
            if prev is None or spec.verified_at < prev:
                earliest[model_id] = spec.verified_at
        for route in self.routes.values():
            if not isinstance(route, RoleRoute):
                continue
            for spec in (route.primary, *route.fallbacks):
                if not isinstance(spec, ModelSpec):
                    continue
                prev = earliest.get(spec.model_id)
                if prev is None or spec.verified_at < prev:
                    earliest[spec.model_id] = spec.verified_at
        for model_id in sorted(earliest):
            verified_at = earliest[model_id]
            age = current - verified_at
            if age > limit:
                msg = (
                    f"[router] STALE CATALOG: model {model_id!r} verified_at="
                    f"{verified_at.isoformat()} is "
                    f"{age.days} days old (> {self.max_verification_age_days} days); "
                    "degrading cleanly, re-verify before trusting prices"
                )
                warnings.append(msg)
                logger.warning(msg)
        return (len(warnings) == 0, warnings)

    def check_catalog_expiry_warning(
        self, now: datetime | None = None
    ) -> dict[str, Any]:
        """Structured 7-day expiry warning for this router's catalog.

        Delegates to the module helper using the earliest ``verified_at``
        across catalog + runnable route specs, so a stale spec can never be
        reported fresh.  Never raises on stale data.
        """
        earliest: datetime | None = None
        for spec in self.catalog.values():
            if earliest is None or spec.verified_at < earliest:
                earliest = spec.verified_at
        for route in self.routes.values():
            if not isinstance(route, RoleRoute):
                continue
            for spec in (route.primary, *route.fallbacks):
                if not isinstance(spec, ModelSpec):
                    continue
                if earliest is None or spec.verified_at < earliest:
                    earliest = spec.verified_at
        resolved_now = now if now is not None else self._clock()
        return check_catalog_expiry_warning(
            resolved_now,
            verified_at=earliest,
            max_age_days=self.max_verification_age_days,
        )

    def resolve_route(
        self, role: Role, *, reason: str | None = None
    ) -> ResolvedRoute:
        """Log the resolution and return it with freshness info."""
        route = self.route_for(role)
        logger.info(
            "[router] resolved role=%s primary=%s tier=%s reason=%s",
            route.role,
            route.primary.model_id,
            route.tier,
            reason,
        )
        is_fresh, warnings = self.check_catalog_freshness()
        return ResolvedRoute(
            route=route,
            reason=reason,
            is_fresh=is_fresh,
            freshness_warnings=warnings,
        )


__all__ = [
    "ROUTER_VERSION",
    "MODEL_VERIFICATION_MAX_AGE_DAYS",
    "CATALOG_EXPIRY_WARNING_DAYS",
    "BANNED_MODELS",
    "DEFAULT_CATALOG",
    "DEFAULT_ROUTES",
    "ResolvedRoute",
    "Router",
    "check_catalog_expiry_warning",
    "default_catalog",
    "default_routes",
]
