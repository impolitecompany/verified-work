#!/bin/sh
# Simulates script/Upgrade.s.sol against a local anvil that this script starts and stops itself: deploys a
# throwaway stack and upgrades its evaluator, all inside forge's simulation.
# Nothing is broadcast: forge script runs without --broadcast and without any key.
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
forge script script/Upgrade.s.sol --sig "dryRun()" --rpc-url "http://127.0.0.1:$PORT" --sender "$SENDER" -vvvv \
  | grep -E "Script ran|Gas used|new AgreementEvaluator@|upgradeToAndCall|Upgraded|Error|revert" || true
echo "--- chain untouched: block number $(cast block-number --rpc-url "http://127.0.0.1:$PORT"), sender nonce $(cast nonce "$SENDER" --rpc-url "http://127.0.0.1:$PORT")"
