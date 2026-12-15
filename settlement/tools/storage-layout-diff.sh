#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
#
# Compares the storage struct of the deployed WorkSettlement (test/fixtures/WorkSettlementV1.sol) with
# the current one. Passes if every member of the old struct is still at the same slot and offset with the
# same type, i.e. the new layout only appends. Member names may change. Run from settlement/.
set -euo pipefail
cd "$(dirname "$0")/.."

members() { # contract -> "slot offset type" per member of the struct, nested structs included
  forge inspect "test/utils/LayoutProbe.sol:$1" storageLayout --json | jq -r '
    .types as $t
    | def walk($type; $prefix):
        ($t[$type].members // [])[] |
        "\($prefix)\(.slot) \(.offset) \(.type | gsub("WorkSettlementV1"; "WorkSettlement") | gsub("\\)[0-9]+_storage"; ")_storage"))",
        walk(.type; "\($prefix)\(.slot).");
      walk(.storage[0].type; "")'
}

old="$(members LayoutProbeV1)"
new="$(members LayoutProbe)"
echo "deployed layout (slot offset type):"; echo "$old" | sed 's/^/  /'
echo "current layout:"; echo "$new" | sed 's/^/  /'
count="$(echo "$old" | wc -l | tr -d ' ')"
if [ "$(echo "$new" | head -n "$count")" != "$old" ]; then
  echo "storage layout: INCOMPATIBLE (an existing member moved or changed type)" >&2
  diff <(echo "$old") <(echo "$new" | head -n "$count") >&2 || true
  exit 1
fi
echo "storage layout: compatible, $(( $(echo "$new" | wc -l) - count )) member(s) appended"
