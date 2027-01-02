#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH=/home/ec2-user/polyhustle-hft/multiproduct
export API_KEY="${API_KEY:-${CLOB_API_KEY:-}}"
export API_SECRET="${API_SECRET:-${CLOB_API_SECRET:-}}"
export API_PASSPHRASE="${API_PASSPHRASE:-${CLOB_API_PASSPHRASE:-}}"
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
.venv/bin/python scripts/live_executor_preflight.py
if ! grep -Eiq '^PAPER_ONLY="?false"?[[:space:]]*$' .env; then echo 'PAPER_ONLY=false is required' >&2; exit 3; fi
if ! grep -Eiq '^LIVE_TRADING_ENABLED="?(true|1|yes|on)"?[[:space:]]*$' .env; then echo 'LIVE_TRADING_ENABLED=true is required' >&2; exit 3; fi
if ! grep -Eiq '^LIVE_EXECUTION_ENABLED="?(true|1|yes|on)"?[[:space:]]*$' .env; then echo 'LIVE_EXECUTION_ENABLED=true is required' >&2; exit 3; fi
allow=$(grep -E '^LIVE_CANARY_PRODUCTS=' .env | cut -d= -f2- | tr -d '"' | tr ',' ' ' || true)
legacy=$(grep -E '^LIVE_CANARY_PRODUCT=' .env | cut -d= -f2- | tr -d '"' || true)
if [[ -z "$allow" ]]; then allow="$legacy"; fi
if ! printf '%s\n' $allow | grep -Fxq "$product"; then echo "product is not in LIVE_CANARY_PRODUCTS" >&2; exit 3; fi
max=$(grep -E '^LIVE_CANARY_MAX_NOTIONAL_USD=' .env | cut -d= -f2- | tr -d '"' || true)
if [[ -z "$max" || "$max" == "0" ]]; then echo 'LIVE_CANARY_MAX_NOTIONAL_USD is required' >&2; exit 3; fi
shares=$(grep -E '^LIVE_CANARY_MAX_SHARES=' .env | cut -d= -f2- | tr -d '"' || true)
if [[ -z "$shares" || "$shares" == "0" ]]; then echo 'LIVE_CANARY_MAX_SHARES is required (<=5)' >&2; exit 3; fi
if ! awk -v n="$shares" 'BEGIN { exit !(n > 0 && n <= 5) }'; then echo 'LIVE_CANARY_MAX_SHARES must be >0 and <=5' >&2; exit 3; fi
orders=$(grep -E '^LIVE_CANARY_MAX_ORDERS=' .env | cut -d= -f2- | tr -d '"' || true)
if [[ -z "$orders" ]] || ! awk -v n="$orders" 'BEGIN { exit !(n >= 1 && n <= 5) }'; then echo 'LIVE_CANARY_MAX_ORDERS must be between 1 and 5' >&2; exit 3; fi
marker="multiproduct/data/live_geo_blocked_"$product".json"
reset_value=$(printenv LIVE_GEO_BLOCK_RESET || true)
if [[ -f "$marker" && "$reset_value" != "YES" ]]; then
  echo "live disabled after CLOB geographic restriction marker: $marker (set LIVE_GEO_BLOCK_RESET=YES only after validating a new egress)" >&2
  exit 5
fi
case "$product" in
  btc5m_a_v2) paper_unit="polyhustle-product-btc5m-a.service" ;;
  eth5m) paper_unit="polyhustle-product-eth5m.service" ;;
  btc15m_le) paper_unit="polyhustle-product-btc15m-le.service" ;;
  sol5m) paper_unit="polyhustle-product-sol5m.service" ;;
  xrp5m) paper_unit="polyhustle-product-xrp5m.service" ;;
  bnb5m) paper_unit="polyhustle-product-bnb5m.service" ;;
  *) echo "unsupported product: $product" >&2; exit 2 ;;
esac
if systemctl is-active --quiet "$paper_unit"; then echo "$paper_unit is active; stop Paper coordinator before Live" >&2; exit 4; fi
export PRODUCT_KEY="$product" SERIES_SLUG="$series" LATE_EDGE_DB_NAME="live_${product}.db" MODE=late_edge PAPER_ONLY=false LIVE_TRADING_ENABLED=true LIVE_EXECUTION_ENABLED=true
exec .venv/bin/python -m btc5m --series "$product" --mode late_edge --live
