#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
#
# Compares the storage struct of the deployed WorkSettlement (test/fixtures/WorkSettlementV3.sol, whose
# runtime code equals the testnet implementation) with the current one, and each earlier deployed
# version (WorkSettlementV1.sol, WorkSettlementV2.sol) with the next. A step passes if every member of
# the older struct is still at the same slot and offset with the same type, and every member the newer
# struct adds is at a slot, or at an offset within a slot, that no older member used: the newer layout
# only appends, at the end of the struct or in the unused high bytes of a packed slot. Structs that are
# mapping values (Account) are walked too. Member names may change. Run from settlement/.
set -euo pipefail
cd "$(dirname "$0")/.."

members() { # contract -> "slot offset type" per member of the struct, nested structs and mapping values included
  forge inspect "test/utils/LayoutProbe.sol:$1" storageLayout --json | jq -r '
    .types as $t
    | def clean: gsub("WorkSettlementV[0-9]+"; "WorkSettlement") | gsub("\\)[0-9]+_storage"; ")_storage");
      def walk($type; $prefix):
        (($t[$type].members // [])[] | "\($prefix)\(.slot) \(.offset) \(.type | clean)", walk(.type; "\($prefix)\(.slot)."))
        , (if $t[$type].value then walk($t[$type].value; "\($prefix)value.") else empty end);
      walk(.storage[0].type; "")'
}

compare() { # older probe, newer probe, label
  local old new added
  old="$(members "$1")"; new="$(members "$2")"
  # Every old line must still be there (same path of slots, same offset, same type) ...
  if [ -n "$(comm -23 <(echo "$old" | sort) <(echo "$new" | sort))" ]; then
    echo "storage layout $3: INCOMPATIBLE (an existing member moved or changed type)" >&2
    diff <(echo "$old") <(echo "$new") >&2 || true
    exit 1
  fi
  # ... and a new line must not share its slot path and offset with an old one (that would be two
  # members in the same place, which the compiler never lays out; kept as a check of this script).
  added="$(comm -13 <(echo "$old" | sort) <(echo "$new" | sort))"
  if [ -n "$(comm -12 <(echo "$old" | cut -d' ' -f1,2 | sort) <(echo "$added" | cut -d' ' -f1,2 | sort))" ]; then
    echo "storage layout $3: INCOMPATIBLE (a new member overlaps an existing one)" >&2
    exit 1
  fi
  echo "storage layout $3: compatible, added (slot offset type):"
  echo "$added" | sed 's/^/    /'
}

echo "current layout (slot offset type):"; members LayoutProbe | sed 's/^/  /'
compare LayoutProbeV1 LayoutProbeV2 "first deployed version -> second"
compare LayoutProbeV2 LayoutProbeV3 "second -> deployed version"
compare LayoutProbeV3 LayoutProbe "deployed version -> current"
