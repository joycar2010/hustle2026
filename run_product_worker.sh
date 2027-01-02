#!/usr/bin/env bash
set -euo pipefail
product=${1:?product key required}
export PYTHONPATH=/home/ec2-user/polyhustle-hft/multiproduct
export LIVE_TRADING_ENABLED=false
export PAPER_ONLY=true
export MODE=late_edge
export POLL_INTERVAL_SEC=${POLL_INTERVAL_SEC:-1}
exec /home/ec2-user/polyhustle-hft/.venv/bin/python -m btc5m --series "$product" --mode late_edge
