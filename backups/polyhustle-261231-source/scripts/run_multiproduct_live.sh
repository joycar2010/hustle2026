#!/usr/bin/env bash
# Guarded multi-product Live launcher. It never bypasses preflight or canary.
set -euo pipefail
cd "$(dirname "$0")/.."
product=${1:?product key required}
case "$product" in
  btc5m_a_v2) series="btc-up-or-down-5m" ;;
  eth5m) series="eth-up-or-down-5m" ;;
  btc15m_le) series="btc-up-or-down-15m" ;;
  sol5m) series="sol-up-or-down-5m" ;;
  xrp5m) series="xrp-up-or-down-5m" ;;
  bnb5m) series="bnb-up-or-down-5m" ;;
  *) echo "unsupported product: $product" >&2; exit 2 ;;
esac
# A Live process may only start after the read-only report passes and the
# operator has explicitly selected one product as the canary.
.venv/bin/python scripts/live_executor_preflight.py
if ! grep -Eiq '^PAPER_ONLY="?false"?[[:space:]]*$' .env; then echo 'PAPER_ONLY=false is required' >&2; exit 3; fi
if ! grep -Eiq '^LIVE_TRADING_ENABLED="?(true|1|yes|on)"?[[:space:]]*$' .env; then echo 'LIVE_TRADING_ENABLED=true is required' >&2; exit 3; fi
if ! grep -Eiq '^LIVE_EXECUTION_ENABLED="?(true|1|yes|on)"?[[:space:]]*$' .env; then echo 'LIVE_EXECUTION_ENABLED=true is required' >&2; exit 3; fi
canary=$(grep -E '^LIVE_CANARY_PRODUCT=' .env | cut -d= -f2- | tr -d '"' || true)
max=$(grep -E '^LIVE_CANARY_MAX_NOTIONAL_USD=' .env | cut -d= -f2- | tr -d '"' || true)
if [[ "$canary" != "$product" || -z "$max" ]]; then echo "canary gate requires LIVE_CANARY_PRODUCT=$product and LIVE_CANARY_MAX_NOTIONAL_USD" >&2; exit 3; fi
# Do not start beside its Paper worker. Operators stop the Paper unit first.
paper_unit="polyhustle-product-${product}.service"
if systemctl is-active --quiet "$paper_unit"; then echo "$paper_unit is active; stop Paper worker before Live" >&2; exit 4; fi
export PRODUCT_KEY="$product" SERIES_SLUG="$series" LATE_EDGE_DB_NAME="live_${product}.db" MODE=late_edge PAPER_ONLY=false LIVE_TRADING_ENABLED=true LIVE_EXECUTION_ENABLED=true
exec .venv/bin/python -m btc5m --series "$series" --mode late_edge --live
