from __future__ import annotations

import time

from bot import store


def _paper_buy(*, condition: str, token: str, size: float = 10.0, price: float = 0.50) -> None:
    store.log_order(
        asset="BTC",
        market_slug=f"btc-{condition}",
        condition_id=condition,
        token_id=token,
        side="UP",
        size=size,
        price=price,
        order_id=None,
        status="dry_run",
        dry_run=True,
    )


def test_paper_resolution_reports_gross_fee_and_net(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "paper.db")
    _paper_buy(condition="c1", token="up1")
    # The resolver writes the authoritative winner separately from the order
    # event.  Use an explicit cutoff so the test is independent of local TZ.
    cutoff = time.time() - 1.0
    store.record_resolution("c1", "up1")

    summary = store.realized_pnl_summary_today(True, cutoff=cutoff)

    # 10 shares at 0.50 resolve to $1/share: gross = $5.00.  The crypto
    # taker fee is 0.07 * 0.50 * 0.50 * 10 = $0.175.
    assert abs(summary["gross_usd"] - 5.0) < 1e-9
    assert abs(summary["fees_usd"] - 0.175) < 1e-9
    assert abs(summary["realized_usd"] - 4.825) < 1e-9
    assert summary["net_usd"] == summary["realized_usd"]
    assert summary["wins"] == 1
    assert summary["losses"] == 0


def test_partial_paper_exit_allocates_entry_and_exit_fees_once(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "paper.db")
    _paper_buy(condition="c2", token="up2", size=10.0, price=0.50)
    store.log_order(
        asset="BTC",
        market_slug="btc-c2",
        condition_id="c2",
        token_id="up2",
        side="SELL_UP",
        size=4.0,
        price=0.60,
        order_id=None,
        status="exit_dry_run",
        filled_size=4.0,
        dry_run=True,
    )
    cutoff = time.time() - 1.0
    store.record_resolution("c2", "up2")
    summary = store.realized_pnl_summary_today(True, cutoff=cutoff)

    # Gross: early exit 4*(.60-.50) + settlement 6*(1-.50) = $3.40.
    entry_fee = 0.07 * 0.50 * 0.50 * 10.0
    exit_fee = 0.07 * 0.60 * 0.40 * 4.0
    assert abs(summary["gross_usd"] - 3.40) < 1e-9
    assert abs(summary["fees_usd"] - (entry_fee + exit_fee)) < 1e-9
    assert abs(summary["realized_usd"] - (3.40 - entry_fee - exit_fee)) < 1e-9


def test_failed_exit_does_not_charge_a_fee(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "paper.db")
    store.log_order(
        asset="BTC",
        market_slug="btc-c3",
        condition_id="c3",
        token_id="up3",
        side="SELL_UP",
        size=10.0,
        price=0.60,
        order_id=None,
        status="exit_error",
        filled_size=0.0,
        dry_run=True,
    )
    with store.db() as conn:
        row = conn.execute("SELECT fee_usd FROM orders").fetchone()
    assert float(row[0]) == 0.0


def test_execution_audit_fields_and_settlement_source(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "paper.db")
    store.log_order(
        asset="BTC",
        market_slug="btc-c4",
        condition_id="c4",
        token_id="up4",
        side="UP",
        size=10.0,
        price=0.50,
        order_id="paper-4",
        status="dry_run",
        quote_age_ms=125.0,
        request_latency_ms=18.0,
        dry_run=True,
    )
    store.record_resolution("c4", "up4", settlement_source="chainlink_gamma")
    with store.db() as conn:
        row = conn.execute(
            "SELECT quote_age_ms, request_latency_ms, fill_ratio, fee_type "
            "FROM orders WHERE condition_id='c4'"
        ).fetchone()
        resolution = conn.execute(
            "SELECT settlement_source FROM resolutions WHERE condition_id='c4'"
        ).fetchone()
    assert float(row[0]) == 125.0
    assert float(row[1]) == 18.0
    assert float(row[2]) == 1.0
    assert row[3] == "taker"
    assert resolution[0] == "chainlink_gamma"


def test_legacy_unknown_fee_rows_are_reconstructed_without_rewrite(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "legacy.db")
    # Simulate a pre-P1 row by explicitly setting fee_usd=0/unknown after the
    # normal migration has created the additive columns.
    _paper_buy(condition="c5", token="up5", size=10.0, price=0.50)
    with store.db() as conn:
        conn.execute(
            "UPDATE orders SET fee_usd=0, fee_type='unknown' WHERE condition_id='c5'"
        )
    store.record_resolution("c5", "up5")
    summary = store.realized_pnl_summary_today(True, cutoff=time.time() - 1.0)
    assert abs(summary["fees_usd"] - 0.175) < 1e-9
    with store.db() as conn:
        row = conn.execute(
            "SELECT fee_usd, fee_type FROM orders WHERE condition_id='c5'"
        ).fetchone()
    assert float(row[0]) == 0.0
    assert row[1] == "unknown"

