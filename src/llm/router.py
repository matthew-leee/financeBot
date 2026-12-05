"""Hybrid 2-tier router (``SPEC-W4-01`` / ``D-031``).

The default catalog is embedded verbatim from the live-verified snapshot
``tests/llm/fixtures/openrouter_catalog_verified.json`` (2026-12-05) so
``src/`` never reads from ``tests/`` at runtime.  The unit test
``test_catalog_matches_verified_fixture_verbatim`` proves exact parity.

Default routes (``D-031``):

* Tier-A ``digestor`` / ``sentiment``:
  ``deepseek/deepseek-v4.1-flash-1017`` -> ``meta/muse-ember``
  (never ``z-ai/glm-5.3-flash``).
* Tier-B ``curator`` (cap 2/day) / ``strategist`` (cap 10/day):
  ``agy/gemini-4-carbon-high`` ->
  ``google/gemini-4-carbon`` -> ``meta/muse-ember`` ->
  ``deepseek/deepseek-v4.1-flash-1017``.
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
HISTORICAL_BASELINE_MODELS = frozenset({"z-ai/glm-5.3-flash"})

_VERIFIED_AT = datetime(2026, 12, 5, 14, 50, 58, tzinfo=timezone.utc)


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
    glm = ModelSpec(
        model_id="z-ai/glm-5.3-flash",
        provider="openrouter",
        tier="A",
        price_in_per_m=Decimal("0.0356"),
        price_out_per_m=Decimal("0.0815"),
        price_cache_read_per_m=Decimal("0.03"),
        price_cache_write_per_m=Decimal("0"),
        context_window=1048576,
        supports_structured_outputs=True,
        supports_logprobs=False,
        supports_reasoning_effort=True,
        verified_at=_VERIFIED_AT,
        source=(
            "https://openrouter.ai/api/v1/models/z-ai/glm-5.3-flash/endpoints"
            "#sha256=87e2d4c2b3a2167a"
        ),
        canonical_aliases=("z-ai/glm-5.3-flash-20260826",),
        cli_model_arg=None,
    )
    return {
        deepseek.model_id: deepseek,
        ember.model_id: ember,
        carbon_or.model_id: carbon_or,
        carbon_agy.model_id: carbon_agy,
        glm.model_id: glm,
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
            max_output_tokens=4096,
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
            max_output_tokens=8192,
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
            if role_key not in ("digestor", "sentiment", "curator", "strategist"):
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
                # Historical baseline models are never runnable.
                if spec.model_id in HISTORICAL_BASELINE_MODELS:
                    raise RouteConfigError(
                        f"route {role_key!r} must not use historical baseline "
                        f"model {spec.model_id!r}"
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
    "HISTORICAL_BASELINE_MODELS",
    "DEFAULT_CATALOG",
    "DEFAULT_ROUTES",
    "ResolvedRoute",
    "Router",
    "default_catalog",
    "default_routes",
]
