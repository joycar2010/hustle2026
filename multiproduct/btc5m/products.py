"""Multi-series product profiles (P7 / P8).

BTC 5m defaults are preserved: selecting another series only overlays
parameters / ledger names. Disabled products refuse to run.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import Any, Optional

from btc5m.config import Config


@dataclass(frozen=True)
class ProductProfile:
    key: str
    series_slug: str
    family: str  # crypto_updown | sports_main | sports_tree | esports_props | soccer_live
    phase: int
    enabled: bool
    window_sec: int
    market_slug_prefix: str
    split_db_name: str
    maker_db_name: str
    preferred_mode: str
    description: str
    # Optional Config field overlays (never applied to btc5m baseline when key matches default)
    overlays: dict[str, Any]


# --- Phase 1: crypto up/down -------------------------------------------------
BTC_5M = ProductProfile(
    key="btc5m",
    series_slug="btc-up-or-down-5m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=300,
    market_slug_prefix="btc-updown-5m",
    split_db_name="split_sell_paper.db",
    maker_db_name="maker_paper.db",
    preferred_mode="split_sell",
    description="BTC Up/Down 5m — production baseline (do not alter defaults)",
    overlays={},
)

BTC_5M_A_LATE_EDGE_V2 = ProductProfile(
    key="btc5m_a_v2",
    series_slug="btc-up-or-down-5m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=300,
    market_slug_prefix="btc-updown-5m",
    split_db_name="unused_btc5m_a_v2_split.db",
    maker_db_name="unused_btc5m_a_v2_maker.db",
    preferred_mode="late_edge",
    description=(
        "BTC Up/Down 5m ? A-late-edge-v2, ETH5M late-edge structure "
        "with BTC-specific delta gates and an isolated Paper ledger"
    ),
    overlays={
        "mode": "late_edge",
        "crypto_asset": "btc",
        "late_edge_db_name": "paper_btc5m_a_v2.db",
        # ETH5M late-edge structure scaled to BTC at a 90k reference.
        "up_min_delta_usd": 40.0,
        "down_max_delta_usd": -50.0,
        "lead_min_bp": 2.0,
        "up_lead_min_bp": 1.5,
        "down_lead_min_bp": 3.0,
        "opening_gap_min_bp": 5.0,
        "lead_table_enabled": False,
        "max_entry_price": 0.78,
        "opening_gap_max_entry_price": 0.76,
    },
)


BTC_15M = ProductProfile(
    key="btc15m",
    series_slug="btc-up-or-down-15m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=900,
    market_slug_prefix="btc-updown-15m",
    split_db_name="split_sell_15m_paper.db",
    maker_db_name="maker_15m_paper.db",
    preferred_mode="split_sell",
    description="BTC Up/Down 15m — reuse C closed loop with longer SLAs",
    overlays={
        # Longer window → more patient fill / residual windows
        "split_touch_fill_sec": 6.0,
        "split_catchup_touch_fill_sec": 4.0,
        "split_lean_abort_sec": 35.0,
        "split_residual_sla_sec": 35.0,
        "split_stop_before_end_sec": 90.0,
        "split_merge_before_end_sec": 30.0,
        "mode": "split_sell",
    },
)


def _btc_half_solgate(
    *,
    db_name: str,
    spot_ref: float = 90_000.0,
    # Half-tier vs SOL full (~17.1 / 28.5 bp): mid of 8–12 / 14–18
    up_bp: float = 10.0,
    down_bp: float = 16.0,
    lead_min_bp: float = 2.5,
    up_lead_min_bp: float = 2.0,
    down_lead_min_bp: float = 3.5,
    opening_gap_min_bp: float = 6.5,
    max_entry_price: float = 0.78,
    opening_gap_max_entry_price: float = 0.76,
    min_entry_price: Optional[float] = None,
    entry_window_sec: Optional[float] = None,
    min_t_remaining_sec: Optional[float] = None,
    opening_gap_window_sec: Optional[float] = None,
    confirm_checks: Optional[int] = None,
) -> dict[str, Any]:
    """BTC late_edge gates: SOL-structure half-tier bp, keep BTC hold table."""
    up = round(spot_ref * (up_bp / 10_000.0), 2)
    down = -round(spot_ref * (down_bp / 10_000.0), 2)
    out: dict[str, Any] = {
        "mode": "late_edge",
        "crypto_asset": "btc",
        "late_edge_db_name": db_name,
        "up_min_delta_usd": up,
        "down_max_delta_usd": down,
        "lead_min_bp": lead_min_bp,
        "up_lead_min_bp": up_lead_min_bp,
        "down_lead_min_bp": down_lead_min_bp,
        "opening_gap_min_bp": opening_gap_min_bp,
        "taker_fee_rate": 0.05,
        # Keep BTC lead/hold table — do not clone SOL's lead_table=False
        "lead_table_enabled": True,
        "max_entry_price": max_entry_price,
        "opening_gap_max_entry_price": opening_gap_max_entry_price,
    }
    if min_entry_price is not None:
        out["min_entry_price"] = min_entry_price
    if entry_window_sec is not None:
        out["entry_window_sec"] = entry_window_sec
    if min_t_remaining_sec is not None:
        out["min_t_remaining_sec"] = min_t_remaining_sec
    if opening_gap_window_sec is not None:
        out["opening_gap_window_sec"] = opening_gap_window_sec
    if confirm_checks is not None:
        out["confirm_checks"] = confirm_checks
    return out


# P11-A: BTC 5m A shadow lane (SOL-structure half gates; independent ledger)
BTC_5M_SOLGATE = ProductProfile(
    key="btc5m_solgate",
    series_slug="btc-up-or-down-5m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=300,
    market_slug_prefix="btc-updown-5m",
    split_db_name="unused_btc5m_solgate_split.db",
    maker_db_name="unused_btc5m_solgate_maker.db",
    preferred_mode="late_edge",
    description=(
        "BTC 5m A′ shadow — SOL-structure half-tier bp gates; "
        "keep hold table; paper_btc5m_solgate.db (baseline A untouched)"
    ),
    overlays=_btc_half_solgate(db_name="paper_btc5m_solgate.db"),
)

# P11-B: BTC 15m late_edge paper (parallel to C split_sell; does not replace C)
BTC_15M_LE = ProductProfile(
    key="btc15m_le",
    series_slug="btc-up-or-down-15m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=900,
    market_slug_prefix="btc-updown-15m",
    split_db_name="split_sell_15m_paper.db",
    maker_db_name="maker_15m_paper.db",
    preferred_mode="late_edge",
    description=(
        "BTC 15m late_edge paper — half-tier SOL gates + time-stretched windows; "
        "ledger paper_btc15m.db (C split_sell_15m untouched)"
    ),
    overlays=_btc_half_solgate(
        db_name="paper_btc15m.db",
        entry_window_sec=120.0,
        min_t_remaining_sec=45.0,
        opening_gap_window_sec=120.0,
        confirm_checks=5,
        min_entry_price=0.55,
        max_entry_price=0.72,
        opening_gap_max_entry_price=0.70,
        lead_min_bp=4.0,
        up_lead_min_bp=3.0,
        down_lead_min_bp=5.0,
        opening_gap_min_bp=8.0,
    ),
)

ETH_5M = ProductProfile(
    key="eth5m",
    series_slug="eth-up-or-down-5m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=300,
    market_slug_prefix="eth-updown-5m",
    split_db_name="unused_eth_split.db",
    maker_db_name="unused_eth_maker.db",
    preferred_mode="late_edge",
    description="ETH Up/Down 5m — paper late_edge A (no BTC hold table; tighter band)",
    overlays={
        "mode": "late_edge",
        "crypto_asset": "eth",
        "late_edge_db_name": "paper_eth5m.db",
        # ~4.5 bp at ~$1770
        "up_min_delta_usd": 0.80,
        "down_max_delta_usd": -1.00,  # asymmetric: stricter DOWN
        "lead_min_bp": 2.0,
        "up_lead_min_bp": 1.5,
        "down_lead_min_bp": 3.0,
        "opening_gap_min_bp": 5.0,
        "taker_fee_rate": 0.01,
        # P2: do not reuse BTC hold table; Δ/bp + tight price only until ETH table exists
        "lead_table_enabled": False,
        "max_entry_price": 0.78,
        "opening_gap_max_entry_price": 0.76,
    },
)

SOL_5M = ProductProfile(
    key="sol5m",
    series_slug="sol-up-or-down-5m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=300,
    market_slug_prefix="sol-updown-5m",
    split_db_name="unused_sol_split.db",
    maker_db_name="unused_sol_maker.db",
    preferred_mode="late_edge",
    description="SOL Up/Down 5m — paper late_edge A (no BTC hold table; tighter band)",
    overlays={
        "mode": "late_edge",
        "crypto_asset": "sol",
        "late_edge_db_name": "paper_sol5m.db",
        # ~20 bp at ~$73 — keep absolute Δ small but lead gates stricter
        "up_min_delta_usd": 0.12,
        "down_max_delta_usd": -0.20,
        "lead_min_bp": 3.0,
        "up_lead_min_bp": 2.5,
        "down_lead_min_bp": 4.0,
        "opening_gap_min_bp": 8.0,
        "lead_table_enabled": False,
        "max_entry_price": 0.78,
        "opening_gap_max_entry_price": 0.76,
    },
)


def _sol_like_late_edge(
    *,
    asset: str,
    spot_ref: float,
    db_name: str,
    # SOL template ≈ +17.1bp / −28.5bp absolute Δ at ~$70
    up_bp: float = 17.1,
    down_bp: float = 28.5,
    lead_min_bp: float = 3.0,
    up_lead_min_bp: float = 2.5,
    down_lead_min_bp: float = 4.0,
    opening_gap_min_bp: float = 8.0,
    max_entry_price: float = 0.78,
    opening_gap_max_entry_price: float = 0.76,
    price_hosts: Optional[str] = None,
) -> dict[str, Any]:
    """Clone SOL5m late_edge gates with bp→USD scaling for other crypto 5m series."""
    up = round(spot_ref * (up_bp / 10_000.0), 6)
    down = -round(spot_ref * (down_bp / 10_000.0), 6)
    out: dict[str, Any] = {
        "mode": "late_edge",
        "crypto_asset": asset,
        "late_edge_db_name": db_name,
        "up_min_delta_usd": up,
        "down_max_delta_usd": down,
        "lead_min_bp": lead_min_bp,
        "up_lead_min_bp": up_lead_min_bp,
        "down_lead_min_bp": down_lead_min_bp,
        "opening_gap_min_bp": opening_gap_min_bp,
        "taker_fee_rate": 0.01,
        "lead_table_enabled": False,
        "max_entry_price": max_entry_price,
        "opening_gap_max_entry_price": opening_gap_max_entry_price,
    }
    if price_hosts:
        out["price_hosts"] = price_hosts
    return out


# P10: alt crypto 5m paper scaffolds (SOL-like late_edge; independent ledgers)
XRP_5M = ProductProfile(
    key="xrp5m",
    series_slug="xrp-up-or-down-5m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=300,
    market_slug_prefix="xrp-updown-5m",
    split_db_name="unused_xrp_split.db",
    maker_db_name="unused_xrp_maker.db",
    preferred_mode="late_edge",
    description="XRP Up/Down 5m — paper late_edge (SOL-like bp gates; first alt pilot)",
    overlays=_sol_like_late_edge(
        asset="xrp",
        spot_ref=0.93,
        db_name="paper_xrp5m.db",
        opening_gap_min_bp=6.0,
    ),
)

BNB_5M = ProductProfile(
    key="bnb5m",
    series_slug="bnb-up-or-down-5m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=300,
    market_slug_prefix="bnb-updown-5m",
    split_db_name="unused_bnb_split.db",
    maker_db_name="unused_bnb_maker.db",
    preferred_mode="late_edge",
    description="BNB Up/Down 5m — paper late_edge (thinner book → slightly tighter entry)",
    overlays=_sol_like_late_edge(
        asset="bnb",
        spot_ref=558.0,
        db_name="paper_bnb5m.db",
        lead_min_bp=3.5,
        up_lead_min_bp=3.0,
        down_lead_min_bp=4.5,
        opening_gap_min_bp=9.0,
        max_entry_price=0.77,
        opening_gap_max_entry_price=0.75,
        price_hosts="okx,binance",
    ),
)

DOGE_5M = ProductProfile(
    key="doge5m",
    series_slug="doge-up-or-down-5m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=300,
    market_slug_prefix="doge-updown-5m",
    split_db_name="unused_doge_split.db",
    maker_db_name="unused_doge_maker.db",
    preferred_mode="late_edge",
    description="DOGE Up/Down 5m — paper late_edge (thin book; stricter bp/entry)",
    overlays=_sol_like_late_edge(
        asset="doge",
        spot_ref=0.055,
        db_name="paper_doge5m.db",
        lead_min_bp=4.0,
        up_lead_min_bp=3.0,
        down_lead_min_bp=5.0,
        opening_gap_min_bp=10.0,
        max_entry_price=0.76,
        opening_gap_max_entry_price=0.74,
    ),
)

HYPE_5M = ProductProfile(
    key="hype5m",
    series_slug="hype-up-or-down-5m",
    family="crypto_updown",
    phase=1,
    enabled=True,
    window_sec=300,
    market_slug_prefix="hype-updown-5m",
    split_db_name="unused_hype_split.db",
    maker_db_name="unused_hype_maker.db",
    preferred_mode="late_edge",
    description="HYPE Up/Down 5m — paper late_edge (thinnest; okx+binance hosts)",
    overlays=_sol_like_late_edge(
        asset="hype",
        spot_ref=63.0,
        db_name="paper_hype5m.db",
        lead_min_bp=4.0,
        up_lead_min_bp=3.0,
        down_lead_min_bp=5.0,
        opening_gap_min_bp=10.0,
        max_entry_price=0.76,
        opening_gap_max_entry_price=0.74,
        price_hosts="okx,binance",
    ),
)

# --- Phase 2: odds bus + event state (mainline only) -------------------------
ATP = ProductProfile(
    key="atp",
    series_slug="atp",
    family="sports_main",
    phase=2,
    enabled=True,
    window_sec=0,
    market_slug_prefix="",
    split_db_name="unused.db",
    maker_db_name="unused.db",
    preferred_mode="sports_mm",
    description="ATP match winner mainline — cross-book fair MM (paper)",
    overlays={"mode": "sports_mm"},
)

CS = ProductProfile(
    key="cs",
    series_slug="counter-strike",
    family="sports_main",
    phase=2,
    enabled=True,
    window_sec=0,
    market_slug_prefix="",
    split_db_name="unused.db",
    maker_db_name="unused.db",
    preferred_mode="sports_mm",
    description="CS match winner mainline — cross-book fair MM (paper)",
    overlays={"mode": "sports_mm"},
)

# --- Phase 3: sports tree (moneyline paper via OddsAPI) ----------------------
NBA = ProductProfile(
    key="nba",
    series_slug="nba-2026",
    family="sports_tree",
    phase=3,
    enabled=True,
    window_sec=0,
    market_slug_prefix="",
    split_db_name="unused.db",
    maker_db_name="unused.db",
    preferred_mode="sports_mm",
    description="NBA 2026 moneyline mainline — OddsAPI fair MM (paper; spread tree deferred)",
    overlays={
        "mode": "sports_mm",
        "sports_min_edge": 0.045,
        "sports_quote_on_mock": False,
        "odds_sport_keys": "basketball_nba",
    },
)

NFL = ProductProfile(
    key="nfl",
    series_slug="nfl-2026",
    family="sports_tree",
    phase=3,
    enabled=True,
    window_sec=0,
    market_slug_prefix="",
    split_db_name="unused.db",
    maker_db_name="unused.db",
    preferred_mode="sports_mm",
    description="NFL 2026 moneyline mainline — OddsAPI fair MM (paper; spread tree deferred)",
    overlays={
        "mode": "sports_mm",
        "sports_min_edge": 0.045,
        "sports_quote_on_mock": False,
        "odds_sport_keys": "americanfootball_nfl",
    },
)

# --- Phase 4: toxic / live (mainline-only, live gated) -----------------------
DOTA = ProductProfile(
    key="dota",
    series_slug="dota-2",
    family="esports_props",
    phase=4,
    enabled=True,
    window_sec=0,
    market_slug_prefix="",
    split_db_name="unused.db",
    maker_db_name="unused.db",
    preferred_mode="sports_mm",
    description="Dota-2 mainline-only paper (no OddsAPI sport; props/live still filtered)",
    overlays={
        "mode": "sports_mm",
        "sports_min_edge": 0.06,
        "sports_quote_on_mock": False,
        "sports_daily_loss_limit_usd": 15.0,
        "odds_sport_keys": "",
    },
)

SOCCER_UNL = ProductProfile(
    key="soccer_unl",
    series_slug="soccer-unl",
    family="soccer_live",
    phase=4,
    enabled=True,
    window_sec=0,
    market_slug_prefix="",
    split_db_name="unused.db",
    maker_db_name="unused.db",
    preferred_mode="sports_mm",
    description=(
        "Soccer-UNL mainline-only paper (OddsAPI best-effort soccer keys; "
        "starting-XI / live props filtered; Nations League sparse on OddsAPI)"
    ),
    overlays={
        "mode": "sports_mm",
        "sports_min_edge": 0.06,
        "sports_quote_on_mock": False,
        "sports_daily_loss_limit_usd": 15.0,
        "odds_sport_keys": (
            "soccer_uefa_champs_league,soccer_uefa_europa_league,"
            "soccer_uefa_europa_conference_league,soccer_epl,"
            "soccer_spain_la_liga,soccer_italy_serie_a,"
            "soccer_germany_bundesliga,soccer_france_ligue_one,soccer_usa_mls"
        ),
    },
)

PRODUCTS: dict[str, ProductProfile] = {
    BTC_5M.series_slug: BTC_5M,
    BTC_5M.key: BTC_5M,
    BTC_5M_A_LATE_EDGE_V2.key: BTC_5M_A_LATE_EDGE_V2,
    # Shadow / dual-mode keys share series_slug with baseline — key-only registration
    BTC_5M_SOLGATE.key: BTC_5M_SOLGATE,
    BTC_15M.series_slug: BTC_15M,
    BTC_15M.key: BTC_15M,
    BTC_15M_LE.key: BTC_15M_LE,
    ETH_5M.series_slug: ETH_5M,
    ETH_5M.key: ETH_5M,
    SOL_5M.series_slug: SOL_5M,
    SOL_5M.key: SOL_5M,
    XRP_5M.series_slug: XRP_5M,
    XRP_5M.key: XRP_5M,
    BNB_5M.series_slug: BNB_5M,
    BNB_5M.key: BNB_5M,
    DOGE_5M.series_slug: DOGE_5M,
    DOGE_5M.key: DOGE_5M,
    HYPE_5M.series_slug: HYPE_5M,
    HYPE_5M.key: HYPE_5M,
    ATP.series_slug: ATP,
    ATP.key: ATP,
    CS.series_slug: CS,
    CS.key: CS,
    NBA.series_slug: NBA,
    NBA.key: NBA,
    NFL.series_slug: NFL,
    NFL.key: NFL,
    DOTA.series_slug: DOTA,
    DOTA.key: DOTA,
    SOCCER_UNL.series_slug: SOCCER_UNL,
    SOCCER_UNL.key: SOCCER_UNL,
}


# P3 Paper shadow lane.  These overlays are applied only when a dedicated
# PAPER_SHADOW worker is launched, and always use a separate ledger.
SHADOW_OVERRIDES: dict[str, dict[str, Any]] = {
    "btc15m_le": {
        "entry_window_sec": 180.0,
        "min_t_remaining_sec": 60.0,
        "opening_gap_window_sec": 180.0,
        "confirm_checks": 3,
        "min_entry_price": 0.55,
        "max_entry_price": 0.75,
        "opening_gap_max_entry_price": 0.72,
        "lead_min_bp": 3.0,
        "up_lead_min_bp": 2.0,
        "down_lead_min_bp": 4.0,
        "opening_gap_min_bp": 6.0,
    },
    "sol5m": {
        "opening_gap_min_bp": 6.0,
    },
    "xrp5m": {
        "opening_gap_min_bp": 6.0,
        "lead_min_bp": 2.5,
        "up_lead_min_bp": 2.0,
        "down_lead_min_bp": 3.5,
    },
    "bnb5m": {
        # BNB remains closed on thin books by the execution guard.  A 7bp
        # opening gate is allowed only when the spread/depth checks pass.
        "opening_gap_min_bp": 7.0,
        "lead_min_bp": 3.0,
        "up_lead_min_bp": 2.5,
        "down_lead_min_bp": 4.0,
    },
}


def get_product(name: str) -> ProductProfile:
    key = (name or "").strip().lower()
    if key not in PRODUCTS:
        known = sorted({p.series_slug for p in PRODUCTS.values()})
        raise KeyError(f"unknown product {name!r}; known={known}")
    return PRODUCTS[key]


def apply_product(cfg: Config, name: Optional[str] = None) -> tuple[Config, ProductProfile]:
    """Overlay product profile onto Config. BTC 5m → identity (no behavioral change)."""
    slug = (name or cfg.series_slug or BTC_5M.series_slug).strip()
    product = get_product(slug)
    if not product.enabled:
        raise RuntimeError(
            f"product {product.series_slug} is phase-{product.phase} scaffold only "
            f"({product.description})"
        )
    updates: dict[str, Any] = {
        "series_slug": product.series_slug,
        "window_sec": product.window_sec if product.window_sec > 0 else cfg.window_sec,
        "market_slug_prefix": product.market_slug_prefix or cfg.market_slug_prefix,
        "split_db_name": product.split_db_name,
        "maker_db_name": product.maker_db_name,
        "product_key": product.key,
    }
    updates.update(product.overlays)
    if str(os.getenv("PAPER_SHADOW", "")).strip().lower() in {"1", "true", "yes", "on"}:
        shadow = SHADOW_OVERRIDES.get(product.key)
        if shadow:
            updates.update(shadow)
        # Never share a Paper ledger with the baseline worker.
        updates["late_edge_db_name"] = f"shadow_{product.key}.db"
    return replace(cfg, **updates), product


def list_products() -> list[ProductProfile]:
    seen: set[str] = set()
    out: list[ProductProfile] = []
    for p in (
        BTC_5M,
        BTC_5M_A_LATE_EDGE_V2,
        BTC_15M,
        ETH_5M,
        SOL_5M,
        BTC_5M_SOLGATE,
        BTC_15M_LE,
        XRP_5M,
        BNB_5M,
        DOGE_5M,
        HYPE_5M,
        ATP,
        CS,
        NBA,
        NFL,
        DOTA,
        SOCCER_UNL,
    ):
        if p.key in seen:
            continue
        seen.add(p.key)
        out.append(p)
    return out
