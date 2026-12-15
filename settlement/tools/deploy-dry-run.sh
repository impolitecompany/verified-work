#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
# Simulates script/Deploy.s.sol against a local anvil that this script starts and stops itself.
# Nothing is broadcast: forge script runs without --broadcast and without any key.
# Run from settlement/.
set -eu
PORT="${PORT:-8547}"
SENDER="${SENDER:-0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266}" # anvil's first default account, public test address
anvil --port "$PORT" --silent &
ANVIL_PID=$!
trap 'kill "$ANVIL_PID" 2>/dev/null || true' EXIT
i=0
until cast chain-id --rpc-url "http://127.0.0.1:$PORT" >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -gt 50 ] && { echo "anvil did not start"; exit 1; }
  sleep 0.2
done
forge script script/Deploy.s.sol --rpc-url "http://127.0.0.1:$PORT" --sender "$SENDER"
echo "--- deployments/31337.json"
cat deployments/31337.json
echo
echo "--- chain untouched: block number $(cast block-number --rpc-url "http://127.0.0.1:$PORT"), sender nonce $(cast nonce "$SENDER" --rpc-url "http://127.0.0.1:$PORT")"
