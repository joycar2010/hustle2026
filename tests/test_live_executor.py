from __future__ import annotations

from bot.live_executor import (
    RedemptionCandidate,
    RelayerRedeemer,
    build_redeem_calldata,
    preflight,
)


def test_preflight_defaults_to_paper_only_and_never_ready():
    report = preflight(env={})
    assert report.paper_only is True
    assert report.ok is False
    assert "PAPER_ONLY=false" in report.missing


def test_preflight_is_secret_free_and_validates_shape():
    env = {
        "PAPER_ONLY": "false",
        "LIVE_TRADING_ENABLED": "true",
        "LIVE_EXECUTION_ENABLED": "true",
        "CHAIN_ID": "137",
        "PRIVATE_KEY": "0x" + "1" * 64,
        "WALLET_ADDRESS": "0x" + "2" * 40,
        "FUNDER_ADDRESS": "0x" + "3" * 40,
        "CLOB_API_KEY": "secret",
        "CLOB_API_SECRET": "secret",
        "CLOB_API_PASSPHRASE": "secret",
        "RELAYER_URL": "https://relayer-v2.polymarket.com",
        "RELAYER_API_KEY": "secret",
        "RELAYER_API_KEY_ADDRESS": "0x" + "2" * 40,
    }
    report = preflight(env=env)
    assert report.ok is True
    rendered = str(report.as_dict())
    assert "'secret'" not in rendered


def test_build_redeem_calldata_is_unsigned_and_binary():
    tx = build_redeem_calldata("0x" + "a" * 64)
    assert tx["kind"] == "redeem"
    assert tx["data"].startswith("0x01b7037c")
    assert len(tx["data"]) > 10


def test_negative_risk_is_rejected():
    adapter = RelayerRedeemer(env={"RELAYER_API_KEY": "x", "RELAYER_API_KEY_ADDRESS": "0x" + "1" * 40})
    candidate = RedemptionCandidate("0x" + "1" * 40, "0x" + "a" * 64, negative_risk=True)
    try:
        adapter.build(candidate)
    except ValueError as exc:
        assert "negative-risk" in str(exc)
    else:
        raise AssertionError("negative-risk candidate must not build")


def test_redeem_wallet_must_match_configured_funder():
    adapter = RelayerRedeemer(env={"FUNDER_ADDRESS": "0x" + "2" * 40})
    candidate = RedemptionCandidate("0x" + "1" * 40, "0x" + "a" * 64)
    try:
        adapter.build(candidate)
    except ValueError as exc:
        assert "proxy wallet" in str(exc)
    else:
        raise AssertionError("redeem candidate must be bound to configured funder")


def test_submit_is_locked_by_default():
    adapter = RelayerRedeemer(env={})
    candidate = RedemptionCandidate("0x" + "1" * 40, "0x" + "a" * 64)
    try:
        adapter.submit(candidate)
    except RuntimeError as exc:
        assert "locked" in str(exc)
    else:
        raise AssertionError("submit must stay disabled")


def test_submit_requires_signed_relayer_envelope_even_when_enabled():
    env = {
        "LIVE_EXECUTION_ENABLED": "true",
        "RELAYER_REDEEM_ENABLED": "YES",
        "REDEEM_APPROVED": "YES",
        "RELAYER_API_KEY": "secret",
        "RELAYER_API_KEY_ADDRESS": "0x" + "1" * 40,
    }
    adapter = RelayerRedeemer(env=env)
    candidate = RedemptionCandidate("0x" + "1" * 40, "0x" + "a" * 64)
    try:
        adapter.submit(candidate)
    except RuntimeError as exc:
        assert "signed Relayer request_body" in str(exc)
    else:
        raise AssertionError("bare calldata must never be submitted")
