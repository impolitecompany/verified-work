#!/bin/sh
# Aggregates cache/invariant-stats.csv (one line per invariant run, written by
# test/invariant/MarketInvariant.t.sol when INVARIANT_STATS=1) into a call-distribution table.
# "attempts" are calls that reached the system under test; "ok" are the ones that did not revert there.
set -eu
f="${1:-cache/invariant-stats.csv}"
awk -F, '
BEGIN {
  split("setPrice setFeeBps setTreasury openJob openJobBad fund commit commitBad reveal revealBad submitTrusted submitTrustedBad finalize claimRefund warp adversary donate clientRejectOpen", n, " ")
}
{
  runs++
  for (i = 0; i < 18; i++) { a[i] += $(2*i+1); s[i] += $(2*i+2) }
  jobs += $37; passed += $38; resolved += $39; refunded += $40; expiry += $41; payments += $42
}
END {
  printf "runs: %d\n", runs
  printf "%-18s %10s %10s %7s\n", "operation", "attempts", "ok", "ok%"
  for (i = 0; i < 18; i++) {
    ta += a[i]; ts += s[i]
    printf "%-18s %10d %10d %6.1f%%\n", n[i+1], a[i], s[i], a[i] ? 100*s[i]/a[i] : 0
  }
  printf "%-18s %10d %10d %6.1f%%\n", "total", ta, ts, ta ? 100*ts/ta : 0
  printf "jobs opened: %d (%.1f per run)\n", jobs, jobs/runs
  printf "finalized Passed: %d, Resolved: %d, Refunded: %d; budgets refunded by escrow claimRefund: %d\n", passed, resolved, refunded, expiry
  printf "provider payments made: %d\n", payments
}' "$f"
