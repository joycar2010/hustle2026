#!/usr/bin/env bash
set -euo pipefail
release=/home/ec2-user/polymarketbot-test/releases/polytest-p2p3-20261113T152356Z
printf '%s\n' "$$" > "$release/bot_btc.pid"
printf '%s\n' paper > "$release/bot.mode"
trap 'rm -f "$release/bot_btc.pid"' EXIT
exec "$release/.venv/bin/python" -m bot.main --asset BTC
