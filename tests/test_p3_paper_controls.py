from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from bot import config
from bot.book import TopOfBook
from bot.markets import LiveMarket
from bot.paper_profiles import profile_env
from bot.strategy import _candidate_for, decide


def _cfg(**changes):
    base = config.Config(
        private_key="",
        wallet_address="",
        funder_address="",
        signature_type=0,
        chain_id=137,
        clob_host="https://clob.polymarket.com",
        gamma_host="https://gamma-api.polymarket.com",
        polygon_rpc="https://polygon-rpc.com",
        api_key="",
        api_secret="",
        api_passphrase="",
    )
    defaults = {
        "min_entry_price": 0.80,
        "max_entry_price": 0.90,
        "up_min_entry_price": 0.80,
        "up_max_entry_price": 0.90,
        "btc_delta_filter_enabled": False,
        "seconds_before_close": 90.0,
        "min_t_remaining_sec": 10.0,
        "min_net_edge": 0.01,
    }
    defaults.update(changes)
    return replace(base, **defaults)


def _market() -> LiveMarket:
    return LiveMarket(
        condition_id="c-p3",
        market_slug="btc-up-or-down-5m-p3",
        up_token="up",
        down_token="down",
        start_ts=0.0,
        end_ts=60.0,
        tick_size=0.01,
        neg_risk=False,
    )


def _book(ask: float = 0.84, size: float = 10.0) -> TopOfBook:
    return TopOfBook(best_bid=ask - 0.01, bid_size=size, best_ask=ask, ask_size=size)


def test_paper_net_edge_gate_rejects_fee_negative_entry():
    cfg = _cfg(paper_net_edge_gate_all_entries=True, min_net_edge=0.16)
    decision = decide(
        cfg,
        _market(),
        _book(0.84),
        _book(0.20),
        t_remaining=60.0,
    )
    # 1 - .84 - (.07*.84*.16) = .150592, below the .16 Paper gate.
    assert decision.action == "SKIP_EDGE"
    assert "net_edge" in decision.reason


def test_paper_b_queue_factor_rejects_thin_displayed_depth():
    book = _book(0.84, size=4.0)
    assert _candidate_for(_cfg(paper_queue_factor=1.0), "UP", "up", book) is not None
    # B treats only 25% of displayed top-level size as executable: 1 share is
    # below the $1 minimum notional requirement at 0.84 (1.19 shares).
    assert _candidate_for(_cfg(paper_queue_factor=0.25), "UP", "up", book) is None


def test_paper_inventory_cap_limits_order_size_without_crossing_minimum():
    cfg = _cfg(paper_inventory_cap_shares=6.0)
    decision = decide(
        cfg,
        _market(),
        _book(0.84, size=100.0),
        _book(0.20, size=100.0),
        t_remaining=60.0,
        order_size=20.0,
    )
    assert decision.action == "BUY"
    assert decision.size == 6.0
    assert decision.size * decision.price >= cfg.effective_min_order_notional_usd


def test_paper_profiles_isolate_ledgers_and_force_live_off(tmp_path: Path, monkeypatch):
    a_env = profile_env("A", tmp_path / "paper_a.db")
    b_env = profile_env("B", tmp_path / "paper_b.db")
    assert a_env["TRADES_DB_PATH"] != b_env["TRADES_DB_PATH"]
    assert a_env["PAPER_PROFILE"] == "A"
    assert b_env["PAPER_PROFILE"] == "B"
    for key in ("BTC_LIVE_ENABLED", "ETH_TRADING_ENABLED", "WEATHER_LIVE_TRADING_ENABLED"):
        assert a_env[key].lower() == "false"
        assert b_env[key].lower() == "false"

    # Applying the overlay to a child environment cannot inherit a copied
    # wallet's live permission.
    for key, value in a_env.items():
        monkeypatch.setenv(key, value)
    loaded = config.load()
    assert loaded.btc_live_enabled is False
    assert loaded.eth_trading_enabled is False

