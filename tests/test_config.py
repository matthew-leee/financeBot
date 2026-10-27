from __future__ import annotations

import importlib

import pytest

import config


def test_guardrail_constants_are_present_and_typed() -> None:
    assert hasattr(config, "MAX_POSITION_SIZE")
    assert isinstance(config.MAX_POSITION_SIZE, float)
    assert config.MAX_POSITION_SIZE == 5.00

    assert hasattr(config, "DAILY_LOSS_LIMIT")
    assert isinstance(config.DAILY_LOSS_LIMIT, float)
    assert config.DAILY_LOSS_LIMIT < 0

    assert hasattr(config, "API_CALL_DELAY_SECONDS")
    assert isinstance(config.API_CALL_DELAY_SECONDS, float)
    assert config.API_CALL_DELAY_SECONDS >= 1.0

    assert hasattr(config, "MAX_OPEN_POSITIONS")
    assert isinstance(config.MAX_OPEN_POSITIONS, int)
    assert config.MAX_OPEN_POSITIONS > 0


def test_live_decision_thresholds_are_sane() -> None:
    assert isinstance(config.BUY_THRESHOLD, float)
    assert isinstance(config.SELL_THRESHOLD, float)
    assert 0.0 < config.SELL_THRESHOLD < config.BUY_THRESHOLD < 1.0


def test_secret_values_are_not_hardcoded_in_config() -> None:
    assert not hasattr(config, "APCA_API_KEY_ID")
    assert not hasattr(config, "APCA_API_SECRET_KEY")


def test_loop_interval_env_knob(monkeypatch):
    monkeypatch.setenv("FINANCEBOT_LOOP_INTERVAL_SECONDS", "150")
    cfg = importlib.reload(config)
    assert cfg.LOOP_INTERVAL_SECONDS == 150.0
    monkeypatch.setenv("FINANCEBOT_LOOP_INTERVAL_SECONDS", "1")
    with pytest.raises(ValueError):
        importlib.reload(config)
    monkeypatch.delenv("FINANCEBOT_LOOP_INTERVAL_SECONDS")
    importlib.reload(config)


# ---------------------------------------------------------------------------
# SPEC-W2-02 / FBOT-03(b): crypto spot execution posture
# ---------------------------------------------------------------------------


def test_crypto_spot_execution_defaults_off() -> None:
    assert config.CRYPTO_SPOT_EXECUTION_ENABLED is False


@pytest.mark.parametrize(
    "raw,expected",
    [("true", True), ("True", True), ("1", True), ("false", False), ("0", False)],
)
def test_crypto_spot_flag_accepts_only_strict_booleans(monkeypatch, raw, expected):
    monkeypatch.setenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raw)
    try:
        cfg = importlib.reload(config)
        assert cfg.CRYPTO_SPOT_EXECUTION_ENABLED is expected
    finally:
        monkeypatch.delenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raising=False)
        importlib.reload(config)


@pytest.mark.parametrize("raw", ["yes", "on", "enable", "2", "-1"])
def test_crypto_spot_flag_rejects_ambiguous_values(monkeypatch, raw):
    """I5: no silent truthy coercion -- an ambiguous value is a config error."""
    monkeypatch.setenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raw)
    try:
        with pytest.raises(ValueError):
            importlib.reload(config)
    finally:
        monkeypatch.delenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raising=False)
        importlib.reload(config)


def test_empty_crypto_spot_env_means_default(monkeypatch):
    monkeypatch.setenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", "")
    try:
        cfg = importlib.reload(config)
        assert cfg.CRYPTO_SPOT_EXECUTION_ENABLED is False
    finally:
        monkeypatch.delenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raising=False)
        importlib.reload(config)


def test_crypto_posture_banner(monkeypatch, capsys):
    cfg = importlib.reload(config)
    assert "DISABLED (FBOT-03b)" in cfg.log_crypto_execution_posture()
    assert "crypto spot execution DISABLED (FBOT-03b)" in capsys.readouterr().out

    monkeypatch.setenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", "true")
    try:
        cfg = importlib.reload(config)
        enabled_banner = cfg.log_crypto_execution_posture()
        assert "CRYPTO-LEGACY" in enabled_banner
        assert "WARNING" in enabled_banner
    finally:
        monkeypatch.delenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raising=False)
        importlib.reload(config)


# ---------------------------------------------------------------------------
# SPEC-W2-01 / FBOT-03(a): sentiment veto + macro overlay posture
# ---------------------------------------------------------------------------


def test_macro_hedge_overlay_defaults_off() -> None:
    assert config.MACRO_HEDGE_OVERLAY_ENABLED is False


@pytest.mark.parametrize("raw", ["yes", "on", "maybe"])
def test_macro_hedge_overlay_rejects_ambiguous_values(monkeypatch, raw):
    monkeypatch.setenv("FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED", raw)
    try:
        with pytest.raises(ValueError):
            importlib.reload(config)
    finally:
        monkeypatch.delenv("FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED", raising=False)
        importlib.reload(config)


def test_macro_hedge_overlay_accepts_bare_alias(monkeypatch):
    monkeypatch.setenv("MACRO_HEDGE_OVERLAY_ENABLED", "true")
    try:
        cfg = importlib.reload(config)
        assert cfg.MACRO_HEDGE_OVERLAY_ENABLED is True
    finally:
        monkeypatch.delenv("MACRO_HEDGE_OVERLAY_ENABLED", raising=False)
        importlib.reload(config)
    assert config.MACRO_HEDGE_OVERLAY_ENABLED is False


def test_sentiment_min_score_defaults_to_the_scale_midpoint() -> None:
    assert config.SENTIMENT_MIN_SCORE == pytest.approx(5.0)


@pytest.mark.parametrize("raw", ["0", "-2", "nan", "inf", "10.5", "not-a-number"])
def test_sentiment_min_score_env_is_validated_at_load(monkeypatch, raw):
    """An invalid/diarmed sentiment veto must crash startup, not guess."""
    monkeypatch.setenv("FINANCEBOT_SENTIMENT_MIN_SCORE", raw)
    try:
        with pytest.raises(ValueError):
            importlib.reload(config)
    finally:
        monkeypatch.delenv("FINANCEBOT_SENTIMENT_MIN_SCORE", raising=False)
        importlib.reload(config)
    assert config.SENTIMENT_MIN_SCORE == pytest.approx(5.0)


def test_sentiment_min_score_env_override_is_accepted(monkeypatch):
    monkeypatch.setenv("FINANCEBOT_SENTIMENT_MIN_SCORE", "6.5")
    try:
        cfg = importlib.reload(config)
        assert cfg.SENTIMENT_MIN_SCORE == pytest.approx(6.5)
    finally:
        monkeypatch.delenv("FINANCEBOT_SENTIMENT_MIN_SCORE", raising=False)
        importlib.reload(config)


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), 10.1])
def test_validate_sentiment_min_score_rejects(value):
    with pytest.raises(ValueError):
        config.validate_sentiment_min_score(value)
