#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
#
# End-to-end run of WorkSettlement on Tempo testnet (chain 42431) with real MPP channel custody.
#
#   1. the caller opens an MPP channel on the TIP20ChannelReserve precompile, payee = WorkSettlement
#   2. the caller signs a voucher and two job authorizations (EIP-712)
#   3. providers A and B sign commits and reveals; the trusted provider signs its answer for job 2
#   4. the relayer pulls the voucher and settles both jobs (one agreed, one escalated) in ONE transaction
#   5. the providers withdraw what they earned
#   6. the caller closes the channel (the reserve refunds the unvouched deposit) and withdraws its
#      remaining credit
# It prints the gas of every transaction and the token balance change of every party, and fails if a
# credit or a balance differs from the expected amount.
#
# With `--batch N` (N >= 2, for example 10) steps 3 and 4 are replaced by a steady-state gas measurement
# with N + 3 agreed jobs, all in one nonce bitmap word:
#   a. pullAndSettleBatch with the voucher and 1 job: the warm-up, which creates the credit slots of the
#      providers and the nonce word (about 250,000 gas each on Tempo, once)
#   b. settle with 1 job:        the steady-state single settlement
#   c. settleBatch with 1 job
#   d. settleBatch with N jobs:  (d - c) / (N - 1) is the marginal gas per job
# and the summary prints b, d and the marginal figure from the real receipts.
#
# THIS SCRIPT SENDS TRANSACTIONS. It refuses every chain except 42431.
#
# Usage (from settlement/, after deploying with script/Deploy.s.sol):
#   tools/e2e.sh --owner NAME --caller NAME --provider-a NAME --provider-b NAME --trusted NAME \
#                --password-file FILE [--settlement ADDRESS] [--rpc URL] [--fee-token ADDRESS] [--batch N]
# NAME is a foundry keystore account name (`cast wallet list`). All keystores share the password file.
# The owner account is also the relayer; it must be the contract owner if the trusted provider is not
# allowlisted yet. The five accounts must be different. Each needs a little fee token for gas; the
# caller needs DEPOSIT (default 1.0) of the payment token (default testnet OUSD).
# Without --settlement the address is read from deployments/42431.json (must have "broadcast": true).
#
# Every transaction is first dry-run with `cast call` from the same sender; the script stops there if
# the dry run reverts.
#
# Test hooks (used by tools/e2e_verify.py; not for normal runs):
#   E2E_OFFLINE_DIR   build and sign everything, write the transactions to this directory, send nothing
#   E2E_SIGN_CMD      program called as `$E2E_SIGN_CMD ROLE TYPED_DATA_FILE` instead of `cast wallet sign`
#   E2E_ADDR_<ROLE>   address of a role instead of reading the keystore (OWNER, CALLER, A, B, TRUSTED)
#   E2E_OPEN_RECEIPT  a receipt JSON of the channel open to parse instead of sending the open
#   E2E_NOW, E2E_FEE_BPS  chain time and contract fee to assume when offline
set -euo pipefail

RPC="https://rpc.moderato.tempo.xyz"
CHAIN_ID=42431
RESERVE="0x4d50500000000000000000000000000000000000"
TOKEN="0x20c0000000000000000000006a37da5c996874be" # OUSD on Tempo testnet
SETTLEMENT=""
FEE_TOKEN=""
PASSWORD_FILE=""
BATCH=0
OWNER_NAME="" CALLER_NAME="" A_NAME="" B_NAME="" T_NAME=""

DEPOSIT="${DEPOSIT:-1000000}"   # channel deposit, token units (6 decimals)
VOUCHER="${VOUCHER:-300000}"    # cumulative voucher the caller signs; must cover both budgets
PRICE_A="${PRICE_A:-10000}"
PRICE_B="${PRICE_B:-12345}"
PRICE_T="${PRICE_T:-100000}"
FEE_TOLERANCE="${FEE_TOLERANCE:-20000}" # gas fees may be paid in the payment token; allowed shortfall per account

die() { echo "e2e: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "missing tool: $1"; }
need cast; need jq

while [ $# -gt 0 ]; do
  case "$1" in
    --owner) OWNER_NAME="$2"; shift 2 ;;
    --caller) CALLER_NAME="$2"; shift 2 ;;
    --provider-a) A_NAME="$2"; shift 2 ;;
    --provider-b) B_NAME="$2"; shift 2 ;;
    --trusted) T_NAME="$2"; shift 2 ;;
    --password-file) PASSWORD_FILE="$2"; shift 2 ;;
    --settlement) SETTLEMENT="$2"; shift 2 ;;
    --rpc) RPC="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --fee-token) FEE_TOKEN="$2"; shift 2 ;;
    --batch) BATCH="$2"; shift 2 ;;
    -h|--help) sed -n '2,36p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

case "$BATCH" in ''|*[!0-9]*) die "--batch needs a number" ;; esac
{ [ "$BATCH" -eq 0 ] || { [ "$BATCH" -ge 2 ] && [ "$BATCH" -le 200 ]; }; } || die "--batch must be between 2 and 200"

OFFLINE="${E2E_OFFLINE_DIR:-}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/vw-e2e.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

lower() { printf '%s' "$1" | tr 'A-Z' 'a-z'; }

# ---------------------------------------------------------------------------------------------------
# Accounts and signing
# ---------------------------------------------------------------------------------------------------

name_of() { # role -> keystore name
  case "$1" in OWNER) echo "$OWNER_NAME" ;; CALLER) echo "$CALLER_NAME" ;; A) echo "$A_NAME" ;;
    B) echo "$B_NAME" ;; TRUSTED) echo "$T_NAME" ;; *) die "unknown role $1" ;; esac
}

address_of() { # role -> address
  local override="E2E_ADDR_$1"
  if [ -n "${!override:-}" ]; then echo "${!override}"; return; fi
  local name; name="$(name_of "$1")"
  [ -n "$name" ] || die "no account given for role $1"
  [ -n "$PASSWORD_FILE" ] || die "--password-file is required"
  cast wallet address --account "$name" --password-file "$PASSWORD_FILE"
}

sign_typed() { # role, typed-data file -> 0x signature (65 bytes)
  local sig
  if [ -n "${E2E_SIGN_CMD:-}" ]; then
    sig="$($E2E_SIGN_CMD "$1" "$2")"
  else
    sig="$(cast wallet sign --data --from-file "$2" --account "$(name_of "$1")" --password-file "$PASSWORD_FILE")"
  fi
  [ "${#sig}" -eq 132 ] || die "unexpected signature length from role $1: ${#sig}"
  echo "$sig"
}

OWNER="$(address_of OWNER)"; CALLER="$(address_of CALLER)"; PA="$(address_of A)"; PB="$(address_of B)"; TP="$(address_of TRUSTED)"
for pair in "$OWNER $CALLER" "$OWNER $PA" "$OWNER $PB" "$OWNER $TP" "$CALLER $PA" "$CALLER $PB" "$CALLER $TP" "$PA $PB" "$PA $TP" "$PB $TP"; do
  set -- $pair
  [ "$(lower "$1")" != "$(lower "$2")" ] || die "the five accounts must be different ($1 is used twice)"
done

# ---------------------------------------------------------------------------------------------------
# Chain access
# ---------------------------------------------------------------------------------------------------

STEP=0
TX_LOG="$WORK/txs.jsonl"; : > "$TX_LOG"
GAS_REPORT="$WORK/gas.txt"; : > "$GAS_REPORT"

rcall() { cast call --rpc-url "$RPC" "$@"; }
first_word() { awk '{print $1}'; }
balance() { rcall "$TOKEN" "balanceOf(address)(uint256)" "$1" | first_word; }
credit() { rcall "$SETTLEMENT" "creditOf(address,address)(uint256)" "$TOKEN" "$1" | first_word; }

# send ROLE LABEL TO SIGNATURE ARGS...   -> receipt JSON path in $RECEIPT
send() {
  local role="$1" label="$2" to="$3"; shift 3
  local from; from="$(address_of "$role")"
  STEP=$((STEP + 1))
  local data; data="$(cast calldata "$@")"
  if [ -n "$OFFLINE" ]; then
    jq -cn --arg label "$label" --arg from "$from" --arg to "$to" --arg data "$data" \
      '{label: $label, from: $from, to: $to, data: $data}' >> "$OFFLINE/txs.jsonl"
    RECEIPT=""
    return
  fi
  # Dry run from the same sender first: a revert here costs nothing and shows the reason.
  cast call --rpc-url "$RPC" --from "$from" "$to" "$@" >/dev/null || die "dry run of '$label' reverted"
  local fee=()
  [ -z "$FEE_TOKEN" ] || fee=(--tempo.fee-token "$FEE_TOKEN")
  RECEIPT="$WORK/receipt-$STEP.json"
  cast send --json --rpc-url "$RPC" --account "$(name_of "$role")" --password-file "$PASSWORD_FILE" \
    ${fee[@]+"${fee[@]}"} "$to" "$@" > "$RECEIPT"
  [ "$(jq -r .status "$RECEIPT")" = "0x1" ] || die "transaction '$label' failed: $(jq -r .transactionHash "$RECEIPT")"
  local gas; gas="$(printf '%d' "$(jq -r .gasUsed "$RECEIPT")")"
  LAST_GAS="$gas"
  printf '%10d  %s  %s\n' "$gas" "$(jq -r .transactionHash "$RECEIPT")" "$label" | tee -a "$GAS_REPORT"
}

expect_eq() { # label actual expected
  [ "$2" = "$3" ] || die "ASSERTION FAILED: $1: got $2, expected $3"
  echo "  ok  $1 = $2"
}

expect_between() { # label actual low high
  { [ "$2" -ge "$3" ] && [ "$2" -le "$4" ]; } || die "ASSERTION FAILED: $1: got $2, expected $3..$4"
  echo "  ok  $1 = $2 (allowed $3..$4)"
}

# ---------------------------------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------------------------------

if [ -z "$SETTLEMENT" ]; then
  DEPLOYMENT="$(dirname "$0")/../deployments/$CHAIN_ID.json"
  [ -f "$DEPLOYMENT" ] || die "no --settlement and no $DEPLOYMENT"
  [ "$(jq -r .broadcast "$DEPLOYMENT")" = "true" ] || die "$DEPLOYMENT is a simulation, not a deployment"
  SETTLEMENT="$(jq -r .settlement "$DEPLOYMENT")"
fi

if [ -z "$OFFLINE" ]; then
  [ "$(cast chain-id --rpc-url "$RPC")" = "$CHAIN_ID" ] || die "the RPC is not Tempo testnet ($CHAIN_ID); refusing"
  [ "$(cast code --rpc-url "$RPC" "$SETTLEMENT")" != "0x" ] || die "no code at settlement address $SETTLEMENT"
  [ "$(rcall "$SETTLEMENT" "isTokenAllowed(address)(bool)" "$TOKEN")" = "true" ] || die "token $TOKEN is not allowlisted"
  [ "$(rcall "$SETTLEMENT" "paused()(bool)")" = "false" ] || die "settlement is paused"
  [ "$(rcall "$RESERVE" "CLOSE_GRACE_PERIOD()(uint64)" | first_word)" = "900" ] || die "unexpected reserve at $RESERVE"
  FEE_BPS="$(rcall "$SETTLEMENT" "feeBps()(uint256)" | first_word)"
  NOW="$(cast block latest --field timestamp --rpc-url "$RPC" | first_word)"
  [ "$(balance "$CALLER")" -ge "$DEPOSIT" ] || die "caller $CALLER holds less than $DEPOSIT of $TOKEN"
  [ "$(rcall "$SETTLEMENT" "lockedUntil(address,address)(uint256)" "$TOKEN" "$CALLER" | first_word)" -le "$NOW" ] \
    || die "the caller's credit is locked; the final withdrawal would fail"
else
  mkdir -p "$OFFLINE"; : > "$OFFLINE/txs.jsonl"
  FEE_BPS="${E2E_FEE_BPS:?}"; NOW="${E2E_NOW:?}"
fi

HALF_A=$((PRICE_A * FEE_BPS / 20000)); HALF_B=$((PRICE_B * FEE_BPS / 20000)); HALF_T=$((PRICE_T * FEE_BPS / 20000))
BUDGET=$((PRICE_A + HALF_A + PRICE_B + HALF_B + PRICE_T + HALF_T))
if [ "$BATCH" -eq 0 ]; then
  # Job 1 agreed (A and B paid). Job 2 escalated, the trusted answer equals A's (trusted and A paid).
  EARN_A=$((2 * (PRICE_A - HALF_A))); EARN_B=$((PRICE_B - HALF_B)); EARN_T=$((PRICE_T - HALF_T))
  EARN_FEE=$((4 * HALF_A + 2 * HALF_B + 2 * HALF_T))
  [ "$VOUCHER" -ge $((2 * BUDGET)) ] || die "VOUCHER must cover two budgets of $BUDGET"
else
  # N + 3 agreed jobs: A and B are paid for each, the trusted provider for none.
  JOBS=$((BATCH + 3))
  EARN_A=$((JOBS * (PRICE_A - HALF_A))); EARN_B=$((JOBS * (PRICE_B - HALF_B))); EARN_T=0
  EARN_FEE=$((JOBS * 2 * (HALF_A + HALF_B)))
  [ "$VOUCHER" -ge $((EARN_A + EARN_B + EARN_FEE)) ] \
    || die "VOUCHER must cover $JOBS agreed jobs: $((EARN_A + EARN_B + EARN_FEE)) (set VOUCHER and DEPOSIT)"
fi
[ "$DEPOSIT" -ge "$VOUCHER" ] || die "DEPOSIT must be at least VOUCHER"
CHARGED=$((EARN_A + EARN_B + EARN_T + EARN_FEE))

echo "settlement $SETTLEMENT  token $TOKEN  fee ${FEE_BPS} bps"
echo "owner/relayer $OWNER"; echo "caller        $CALLER"; echo "provider A    $PA"; echo "provider B    $PB"; echo "trusted       $TP"

if [ -z "$OFFLINE" ]; then
  if [ "$(rcall "$SETTLEMENT" "isTrustedProvider(address)(bool)" "$TP")" != "true" ]; then
    send OWNER "owner: setTrustedProvider" "$SETTLEMENT" "setTrustedProvider(address,bool)" "$TP" true
  fi
  BAL0_CALLER="$(balance "$CALLER")"; BAL0_PA="$(balance "$PA")"; BAL0_PB="$(balance "$PB")"
  BAL0_TP="$(balance "$TP")"; BAL0_OWNER="$(balance "$OWNER")"
  CRED0_CALLER="$(credit "$CALLER")"; CRED0_PA="$(credit "$PA")"; CRED0_PB="$(credit "$PB")"; CRED0_TP="$(credit "$TP")"
  TREASURY="$(rcall "$SETTLEMENT" "treasury()(address)")"
  TREASURY_CREDIT0="$(credit "$TREASURY")"
fi

# ---------------------------------------------------------------------------------------------------
# 1. Open the channel
# ---------------------------------------------------------------------------------------------------

ZERO_ADDR="0x0000000000000000000000000000000000000000"
SALT="$(cast keccak "vw-e2e-salt-$NOW")"
echo; echo "--- transactions (gas, hash, step)"
if [ -n "${E2E_OPEN_RECEIPT:-}" ]; then
  RECEIPT="$E2E_OPEN_RECEIPT"
  SALT="${E2E_OPEN_SALT:?}"
else
  send CALLER "caller: open MPP channel (reserve.open)" "$RESERVE" \
    "open(address,address,address,uint96,bytes32,address)" "$SETTLEMENT" "$ZERO_ADDR" "$TOKEN" "$DEPOSIT" "$SALT" "$ZERO_ADDR"
fi
[ -n "$RECEIPT" ] || die "offline mode needs E2E_OPEN_RECEIPT"
# The channel id and the transaction-derived expiringNonceHash are only in the ChannelOpened event:
# ChannelOpened(bytes32 indexed channelId, address indexed payer, address indexed payee, address operator,
#               address token, address authorizedSigner, bytes32 salt, bytes32 expiringNonceHash, uint96 deposit)
OPENED_TOPIC="$(cast keccak "ChannelOpened(bytes32,address,address,address,address,address,bytes32,bytes32,uint96)")"
OPEN_LOG="$(jq -c --arg a "$RESERVE" --arg t "$OPENED_TOPIC" \
  '[.logs[] | select((.address | ascii_downcase) == $a and .topics[0] == $t)][0]' "$RECEIPT")"
[ "$OPEN_LOG" != "null" ] || die "no ChannelOpened event in the open receipt"
CHANNEL_ID="$(jq -r '.topics[1]' <<<"$OPEN_LOG")"
OPEN_DATA="$(jq -r '.data' <<<"$OPEN_LOG")"
NONCE_HASH="0x${OPEN_DATA:$((2 + 4 * 64)):64}"
DESC="($CALLER,$SETTLEMENT,$ZERO_ADDR,$TOKEN,$SALT,$ZERO_ADDR,$NONCE_HASH)"
if [ -z "$OFFLINE" ]; then
  expect_eq "channel id recomputed by the reserve" \
    "$(rcall "$RESERVE" "computeChannelId(address,address,address,address,bytes32,address,bytes32)(bytes32)" \
        "$CALLER" "$SETTLEMENT" "$ZERO_ADDR" "$TOKEN" "$SALT" "$ZERO_ADDR" "$NONCE_HASH")" "$CHANNEL_ID"
fi

# ---------------------------------------------------------------------------------------------------
# 2. Voucher
# ---------------------------------------------------------------------------------------------------

DOMAIN_TYPE='[{"name":"name","type":"string"},{"name":"version","type":"string"},{"name":"chainId","type":"uint256"},{"name":"verifyingContract","type":"address"}]'

cat > "$WORK/voucher.json" <<EOF
{"types":{"EIP712Domain":$DOMAIN_TYPE,
  "Voucher":[{"name":"channelId","type":"bytes32"},{"name":"cumulativeAmount","type":"uint96"}]},
 "primaryType":"Voucher",
 "domain":{"name":"TIP20 Channel Reserve","version":"1","chainId":$CHAIN_ID,"verifyingContract":"$RESERVE"},
 "message":{"channelId":"$CHANNEL_ID","cumulativeAmount":"$VOUCHER"}}
EOF
VOUCHER_SIG="$(sign_typed CALLER "$WORK/voucher.json")"
if [ -z "$OFFLINE" ]; then
  # The testnet reserve has no verifyVoucher (UnknownFunctionSelector), so recover the signer of the
  # reserve's own digest with the signature verifier precompile.
  VOUCHER_DIGEST="$(rcall "$RESERVE" "getVoucherDigest(bytes32,uint96)(bytes32)" "$CHANNEL_ID" "$VOUCHER")"
  expect_eq "voucher signer recovered from the reserve's digest" \
    "$(lower "$(rcall 0x5165300000000000000000000000000000000000 "recover(bytes32,bytes)(address)" "$VOUCHER_DIGEST" "$VOUCHER_SIG")")" "$(lower "$CALLER")"
fi

# ---------------------------------------------------------------------------------------------------
# 3. Jobs: authorization, commits, reveals, trusted answer
# ---------------------------------------------------------------------------------------------------

SETTLEMENT_DOMAIN="{\"name\":\"WorkSettlement\",\"version\":\"1\",\"chainId\":$CHAIN_ID,\"verifyingContract\":\"$SETTLEMENT\"}"
AUTH_TYPE='[{"name":"caller","type":"address"},{"name":"nonce","type":"uint256"},{"name":"token","type":"address"},{"name":"providerA","type":"address"},{"name":"providerB","type":"address"},{"name":"trustedProvider","type":"address"},{"name":"taskClass","type":"bytes32"},{"name":"specHash","type":"bytes32"},{"name":"maxPriceA","type":"uint256"},{"name":"maxPriceB","type":"uint256"},{"name":"maxPriceTrusted","type":"uint256"},{"name":"maxFeeBps","type":"uint256"},{"name":"budget","type":"uint256"},{"name":"revealDeadline","type":"uint256"},{"name":"expiry","type":"uint256"}]'
COMMIT_TYPE='[{"name":"jobKey","type":"bytes32"},{"name":"provider","type":"address"},{"name":"price","type":"uint256"},{"name":"commitment","type":"bytes32"}]'
REVEAL_TYPE='[{"name":"jobKey","type":"bytes32"},{"name":"provider","type":"address"},{"name":"price","type":"uint256"},{"name":"answerHash","type":"bytes32"},{"name":"salt","type":"bytes32"},{"name":"counterpartyCommitment","type":"bytes32"}]'
TRUSTED_TYPE='[{"name":"jobKey","type":"bytes32"},{"name":"price","type":"uint256"},{"name":"commitmentA","type":"bytes32"},{"name":"commitmentB","type":"bytes32"},{"name":"answerHash","type":"bytes32"}]'
AUTH_TYPEHASH="$(cast keccak "JobAuthorization(address caller,uint256 nonce,address token,address providerA,address providerB,address trustedProvider,bytes32 taskClass,bytes32 specHash,uint256 maxPriceA,uint256 maxPriceB,uint256 maxPriceTrusted,uint256 maxFeeBps,uint256 budget,uint256 revealDeadline,uint256 expiry)")"
AUTH_T='(address,uint256,address,address,address,address,bytes32,bytes32,uint256,uint256,uint256,uint256,uint256,uint256,uint256)'
SETTLEMENT_T="($AUTH_T,uint256,bytes32,bytes32,bytes32,uint256,bytes32,bytes32,bytes32,uint256,bytes32,bytes,bytes,bytes,bytes)"
DESC_T='(address,address,address,address,bytes32,address,bytes32)'

TASK_CLASS="$(cast format-bytes32-string "arith")"
REVEAL_DEADLINE=$((NOW + 3600)); EXPIRY=$((NOW + 86400))
ZERO32="0x0000000000000000000000000000000000000000000000000000000000000000"
ANSWER_X="$(cast keccak "95095")"; ANSWER_Y="$(cast keccak "101")"

# build_job INDEX NONCE HASH_A HASH_B HASH_TRUSTED|none   -> JOB (the Settlement tuple), JOB_KEY
build_job() {
  local i="$1" nonce="$2" ha="$3" hb="$4" ht="$5"
  local spec; spec="$(cast keccak "vw-e2e-spec-$nonce")"
  local auth="($CALLER,$nonce,$TOKEN,$PA,$PB,$TP,$TASK_CLASS,$spec,$PRICE_A,$PRICE_B,$PRICE_T,$FEE_BPS,$BUDGET,$REVEAL_DEADLINE,$EXPIRY)"
  # jobKey = EIP-712 struct hash of the authorization
  JOB_KEY="$(cast keccak "$(cast abi-encode "f(bytes32,$AUTH_T)" "$AUTH_TYPEHASH" "$auth")")"
  if [ -z "$OFFLINE" ]; then
    expect_eq "job $i key, contract vs local" "$(rcall "$SETTLEMENT" "hashJobAuthorization($AUTH_T)(bytes32)" "$auth")" "$JOB_KEY"
  fi
  cat > "$WORK/auth-$i.json" <<EOF
{"types":{"EIP712Domain":$DOMAIN_TYPE,"JobAuthorization":$AUTH_TYPE},"primaryType":"JobAuthorization","domain":$SETTLEMENT_DOMAIN,
 "message":{"caller":"$CALLER","nonce":"$nonce","token":"$TOKEN","providerA":"$PA","providerB":"$PB","trustedProvider":"$TP",
  "taskClass":"$TASK_CLASS","specHash":"$spec","maxPriceA":"$PRICE_A","maxPriceB":"$PRICE_B","maxPriceTrusted":"$PRICE_T",
  "maxFeeBps":"$FEE_BPS","budget":"$BUDGET","revealDeadline":"$REVEAL_DEADLINE","expiry":"$EXPIRY"}}
EOF
  local caller_sig; caller_sig="$(sign_typed CALLER "$WORK/auth-$i.json")"

  # Each provider picks a salt and commits: commitment = keccak256(jobKey ++ provider ++ answerHash ++ salt)
  local salt_a salt_b c_a c_b
  salt_a="$(cast keccak "vw-e2e-salt-a-$JOB_KEY")"; salt_b="$(cast keccak "vw-e2e-salt-b-$JOB_KEY")"
  c_a="$(cast keccak "$(cast concat-hex "$JOB_KEY" "$PA" "$ha" "$salt_a")")"
  c_b="$(cast keccak "$(cast concat-hex "$JOB_KEY" "$PB" "$hb" "$salt_b")")"
  cat > "$WORK/commit-a-$i.json" <<EOF
{"types":{"EIP712Domain":$DOMAIN_TYPE,"ProviderCommit":$COMMIT_TYPE},"primaryType":"ProviderCommit","domain":$SETTLEMENT_DOMAIN,
 "message":{"jobKey":"$JOB_KEY","provider":"$PA","price":"$PRICE_A","commitment":"$c_a"}}
EOF
  cat > "$WORK/commit-b-$i.json" <<EOF
{"types":{"EIP712Domain":$DOMAIN_TYPE,"ProviderCommit":$COMMIT_TYPE},"primaryType":"ProviderCommit","domain":$SETTLEMENT_DOMAIN,
 "message":{"jobKey":"$JOB_KEY","provider":"$PB","price":"$PRICE_B","commitment":"$c_b"}}
EOF
  # Signed and exchanged off-chain before anybody reveals. Not sent on-chain in this run: the contract
  # needs a commit signature only for a provider that did not reveal. (Skipped in batch mode, which only
  # measures gas, to keep the number of keystore signatures down.)
  if [ "$BATCH" -eq 0 ]; then
    sign_typed A "$WORK/commit-a-$i.json" > "$WORK/commit-a-$i.sig"
    sign_typed B "$WORK/commit-b-$i.json" > "$WORK/commit-b-$i.sig"
  fi

  # Each provider reveals, naming the other's commitment.
  cat > "$WORK/reveal-a-$i.json" <<EOF
{"types":{"EIP712Domain":$DOMAIN_TYPE,"ProviderReveal":$REVEAL_TYPE},"primaryType":"ProviderReveal","domain":$SETTLEMENT_DOMAIN,
 "message":{"jobKey":"$JOB_KEY","provider":"$PA","price":"$PRICE_A","answerHash":"$ha","salt":"$salt_a","counterpartyCommitment":"$c_b"}}
EOF
  cat > "$WORK/reveal-b-$i.json" <<EOF
{"types":{"EIP712Domain":$DOMAIN_TYPE,"ProviderReveal":$REVEAL_TYPE},"primaryType":"ProviderReveal","domain":$SETTLEMENT_DOMAIN,
 "message":{"jobKey":"$JOB_KEY","provider":"$PB","price":"$PRICE_B","answerHash":"$hb","salt":"$salt_b","counterpartyCommitment":"$c_a"}}
EOF
  local sig_a sig_b
  sig_a="$(sign_typed A "$WORK/reveal-a-$i.json")"; sig_b="$(sign_typed B "$WORK/reveal-b-$i.json")"

  local price_t=0 hash_t="$ZERO32" sig_t="0x"
  if [ "$ht" != "none" ]; then
    # The trusted provider answers after seeing both commitments, and signs them.
    cat > "$WORK/trusted-$i.json" <<EOF
{"types":{"EIP712Domain":$DOMAIN_TYPE,"TrustedAnswer":$TRUSTED_TYPE},"primaryType":"TrustedAnswer","domain":$SETTLEMENT_DOMAIN,
 "message":{"jobKey":"$JOB_KEY","price":"$PRICE_T","commitmentA":"$c_a","commitmentB":"$c_b","answerHash":"$ht"}}
EOF
    price_t="$PRICE_T"; hash_t="$ht"; sig_t="$(sign_typed TRUSTED "$WORK/trusted-$i.json")"
  fi
  JOB="($auth,$PRICE_A,$ha,$salt_a,$ZERO32,$PRICE_B,$hb,$salt_b,$ZERO32,$price_t,$hash_t,$caller_sig,$sig_a,$sig_b,$sig_t)"
  if [ -n "$OFFLINE" ]; then cp "$WORK"/*-"$i".json "$OFFLINE"/; fi
}

if [ "$BATCH" -eq 0 ]; then
  NONCE0=$((NOW * 4))
  build_job 1 "$NONCE0" "$ANSWER_X" "$ANSWER_X" none
  JOB1="$JOB"; JOB1_KEY="$JOB_KEY"
  build_job 2 $((NONCE0 + 1)) "$ANSWER_X" "$ANSWER_Y" "$ANSWER_X"
  JOB2="$JOB"; JOB2_KEY="$JOB_KEY"
  LAST_NONCE=$((NONCE0 + 1))
else
  # The first nonce of a bitmap word nobody has used: the warm-up creates the word, the rest reuse it.
  NONCE0=$(( (NOW / 64 + 1) * 256 ))
  [ "$JOBS" -le 256 ] || die "too many jobs for one nonce word"
  echo "signing $JOBS jobs (3 signatures each) ..." >&2
  build_job 1 "$NONCE0" "$ANSWER_X" "$ANSWER_X" none
  JOB1="$JOB"; JOB1_KEY="$JOB_KEY"
  build_job 2 $((NONCE0 + 1)) "$ANSWER_X" "$ANSWER_X" none
  JOB2="$JOB"; JOB2_KEY="$JOB_KEY"
  build_job 3 $((NONCE0 + 2)) "$ANSWER_X" "$ANSWER_X" none
  JOB3="$JOB"
  JOB_LIST=""
  n=3
  while [ "$n" -lt "$JOBS" ]; do
    build_job $((n + 1)) $((NONCE0 + n)) "$ANSWER_X" "$ANSWER_X" none
    JOB_LIST="${JOB_LIST:+$JOB_LIST,}$JOB"
    n=$((n + 1))
  done
  LAST_NONCE=$((NONCE0 + JOBS - 1))
fi
if [ -n "$OFFLINE" ]; then cp "$WORK/voucher.json" "$OFFLINE"/; fi

# ---------------------------------------------------------------------------------------------------
# 4. Pull and settle
# ---------------------------------------------------------------------------------------------------

LAST_GAS=0
if [ "$BATCH" -eq 0 ]; then
  # Both jobs in one transaction.
  send OWNER "relayer: pullAndSettleBatch (1 voucher, 1 agreed + 1 escalated job)" "$SETTLEMENT" \
    "pullAndSettleBatch(($DESC_T,uint96,bytes)[],${SETTLEMENT_T}[],bool)" "[($DESC,$VOUCHER,$VOUCHER_SIG)]" "[$JOB1,$JOB2]" true
else
  send OWNER "relayer: pullAndSettleBatch (1 voucher, 1 agreed job) - warm-up, creates slots" "$SETTLEMENT" \
    "pullAndSettleBatch(($DESC_T,uint96,bytes)[],${SETTLEMENT_T}[],bool)" "[($DESC,$VOUCHER,$VOUCHER_SIG)]" "[$JOB1]" true
  send OWNER "relayer: settle (1 agreed job) - STEADY-STATE SINGLE SETTLE" "$SETTLEMENT" "settle($SETTLEMENT_T)" "$JOB2"
  GAS_SINGLE="$LAST_GAS"
  send OWNER "relayer: settleBatch (1 agreed job)" "$SETTLEMENT" "settleBatch(${SETTLEMENT_T}[],bool)" "[$JOB3]" true
  GAS_BATCH_1="$LAST_GAS"
  send OWNER "relayer: settleBatch ($BATCH agreed jobs)" "$SETTLEMENT" "settleBatch(${SETTLEMENT_T}[],bool)" "[$JOB_LIST]" true
  GAS_BATCH_N="$LAST_GAS"
fi

if [ -z "$OFFLINE" ]; then
  echo "--- credits after settlement"
  expect_eq "credit of provider A" "$(($(credit "$PA") - CRED0_PA))" "$EARN_A"
  expect_eq "credit of provider B" "$(($(credit "$PB") - CRED0_PB))" "$EARN_B"
  expect_eq "credit of the trusted provider" "$(($(credit "$TP") - CRED0_TP))" "$EARN_T"
  expect_eq "credit of the treasury (fees)" "$(($(credit "$TREASURY") - TREASURY_CREDIT0))" "$EARN_FEE"
  expect_eq "credit of the caller (voucher minus charges)" "$(($(credit "$CALLER") - CRED0_CALLER))" "$((VOUCHER - CHARGED))"
  expect_eq "first job's nonce used" "$(rcall "$SETTLEMENT" "isNonceUsed(address,uint256)(bool)" "$CALLER" "$NONCE0")" "true"
  expect_eq "last job's nonce used" "$(rcall "$SETTLEMENT" "isNonceUsed(address,uint256)(bool)" "$CALLER" "$LAST_NONCE")" "true"
  echo "--- transactions (continued)"
fi

# ---------------------------------------------------------------------------------------------------
# 5. Providers withdraw   6. Caller closes the channel and withdraws its remaining credit
# ---------------------------------------------------------------------------------------------------

W="withdraw(address,uint256,address)"
send A "provider A: withdraw" "$SETTLEMENT" "$W" "$TOKEN" "$EARN_A" "$PA"
send B "provider B: withdraw" "$SETTLEMENT" "$W" "$TOKEN" "$EARN_B" "$PB"
if [ "$EARN_T" -gt 0 ]; then
  send TRUSTED "trusted provider: withdraw" "$SETTLEMENT" "$W" "$TOKEN" "$EARN_T" "$TP"
fi
send CALLER "caller: closeChannel (capture = settled, reserve refunds the rest)" "$SETTLEMENT" \
  "closeChannel($DESC_T,uint96,uint96,bytes)" "$DESC" "$VOUCHER" "$VOUCHER" 0x
send CALLER "caller: withdraw remaining credit" "$SETTLEMENT" "$W" "$TOKEN" "$((VOUCHER - CHARGED))" "$CALLER"

if [ -n "$OFFLINE" ]; then
  jq -n --arg a "$EARN_A" --arg b "$EARN_B" --arg t "$EARN_T" --arg fee "$EARN_FEE" --arg charged "$CHARGED" \
    --arg j1 "$JOB1_KEY" --arg j2 "$JOB2_KEY" --arg channel "$CHANNEL_ID" \
    '{earnA: $a, earnB: $b, earnTrusted: $t, fee: $fee, charged: $charged, jobKey1: $j1, jobKey2: $j2, channelId: $channel}' \
    > "$OFFLINE/expected.json"
  echo "offline: wrote $(wc -l < "$OFFLINE/txs.jsonl" | tr -d ' ') transactions to $OFFLINE/txs.jsonl; nothing was sent"
  exit 0
fi

echo "--- final state"
expect_eq "credit of provider A back to its start" "$(credit "$PA")" "$CRED0_PA"
expect_eq "credit of provider B back to its start" "$(credit "$PB")" "$CRED0_PB"
expect_eq "credit of the trusted provider back to its start" "$(credit "$TP")" "$CRED0_TP"
expect_eq "credit of the caller back to its start" "$(credit "$CALLER")" "$CRED0_CALLER"
expect_eq "channel is closed (deposit 0)" \
  "$(rcall "$RESERVE" "getChannelState(bytes32)((uint96,uint96,uint32))" "$CHANNEL_ID" | tr -d ' ')" "(0,0,0)"

echo "--- token balance changes (gas fees may be paid in the same token; tolerance $FEE_TOLERANCE units each)"
DELTA_A=$(($(balance "$PA") - BAL0_PA)); DELTA_B=$(($(balance "$PB") - BAL0_PB)); DELTA_T=$(($(balance "$TP") - BAL0_TP))
DELTA_C=$(($(balance "$CALLER") - BAL0_CALLER)); DELTA_O=$(($(balance "$OWNER") - BAL0_OWNER))
expect_between "provider A balance change" "$DELTA_A" "$((EARN_A - FEE_TOLERANCE))" "$EARN_A"
expect_between "provider B balance change" "$DELTA_B" "$((EARN_B - FEE_TOLERANCE))" "$EARN_B"
expect_between "trusted provider balance change" "$DELTA_T" "$((EARN_T - FEE_TOLERANCE))" "$EARN_T"
# The caller gets everything back except what the two jobs cost: deposit refunded, credit withdrawn.
expect_between "caller balance change" "$DELTA_C" "$((-CHARGED - FEE_TOLERANCE))" "$((-CHARGED))"
echo "      owner/relayer balance change = $DELTA_O (gas only; the treasury credit of $EARN_FEE stays in the contract)"

echo "--- gas per transaction"
cat "$GAS_REPORT"
if [ "$BATCH" -gt 0 ]; then
  echo "--- steady-state gas from the receipts above"
  echo "  single settle (settle, 1 agreed job):        $GAS_SINGLE"
  echo "  settleBatch, 1 job:                          $GAS_BATCH_1"
  echo "  settleBatch, $BATCH jobs:                         $GAS_BATCH_N"
  echo "  marginal per job ((N jobs - 1 job) / (N-1)): $(( (GAS_BATCH_N - GAS_BATCH_1) / (BATCH - 1) ))"
  echo "  average per job in the batch of $BATCH:           $(( GAS_BATCH_N / BATCH ))"
fi
echo "e2e: all assertions passed"
