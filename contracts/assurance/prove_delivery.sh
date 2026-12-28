#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p cache
work=$(mktemp -d "$PWD/cache/delivery-proof.XXXXXXXX")
deps="$PWD/assurance/delivery-requirements.txt"
cp -R src lib foundry.toml "$work/"
mkdir "$work/test"
cp -R test/mocks test/DeliveryProof.t.sol "$work/test/"
cd "$work"
export FOUNDRY_DYNAMIC_TEST_LINKING=false FOUNDRY_OFFLINE=true NO_COLOR=1
uv run --offline --no-project --with-requirements "$deps" halmos --contract DeliveryProof --solver z3 --solver-timeout-assertion 90s --panic-error-codes '*' --no-status
