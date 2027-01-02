#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
printf '%s' $$ > bot.pid
printf 'paper
' > bot.mode
trap 'rm -f bot.pid' EXIT INT TERM
export PYTHONPATH=/home/ec2-user/polyhustle-hft/multiproduct
export LIVE_TRADING_ENABLED=false
export PAPER_ONLY=true
export MODE=late_edge
exec /home/ec2-user/polyhustle-hft/run_product_worker.sh btc5m_a_v2
