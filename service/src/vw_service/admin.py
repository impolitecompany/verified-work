"""Operator CLI. Stands in for signup and checkout, neither of which is built.

    python -m vw_service.admin create-key --label X
    python -m vw_service.admin add-credit --key-id N --usd 5
    python -m vw_service.admin list-keys
    python -m vw_service.admin revoke-key --key-id N
    python -m vw_service.admin list-benchmarks              # id, key, status, examples done, paid or unpaid
    python -m vw_service.admin mark-benchmark-paid --id bench_.. [--unpaid]   # for a buyer who paid by invoice or card
    python -m vw_service.admin list-mpp-payments [--refunds]   # payments by MPP credential; --refunds: owed or sent
    python -m vw_service.admin mark-refund-paid --payment-id pay_.. --tx 0x..   # after the operator sent the refund

Market mode (the provider market):

    python -m vw_service.admin list-providers               # ends each line with the registration's issued_at
    python -m vw_service.admin set-provider --address 0x.. [--status approved|pending|suspended] [--kind wrapped|independent]
                                            [--issued-at N]    # required with --status approved: what was reviewed
    python -m vw_service.admin list-batches [--all]         # unsigned transactions waiting for an operator
    python -m vw_service.admin show-batch --id N            # the unsigned transaction, as JSON
    python -m vw_service.admin flush                        # simulate and store the next settlement batch
    python -m vw_service.admin confirm-batch --id N --tx 0x..   # after the operator sent it: read the events back
    python -m vw_service.admin send-status                  # with VW_MARKET_SEND=1: what the service sent, its gas spend
    python -m vw_service.admin retry-batch --id N           # let the sender try again a batch it left for the operator

None of these sends a transaction (with VW_MARKET_SEND=1 it is the running service that sends, never this
program). `flush` and `confirm-batch` read the market settings from the
environment (VW_MODE=market and the VW_MARKET_* variables) and only call `eth_call`,
`eth_estimateGas` and `eth_getLogs`.

The database is `--db PATH_OR_URL`, else VW_DATABASE_URL, DATABASE_URL or VW_DB_PATH from the process
environment, else the default SQLite file.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from .config import BenchmarkSettings, ConfigError, Settings, database_url_from, micro_to_usd_str, usd_to_micro
from .db import DatabaseError
from .payments import ManualPayments
from .store import Store


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vw_service.admin", description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=None, help="SQLite path or database URL (default: from the environment)")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-key", help="create an API key; the key is printed once")
    create.add_argument("--label", required=True)
    credit = commands.add_parser("add-credit", help="manual credit, standing in for checkout")
    credit.add_argument("--key-id", type=int, required=True)
    credit.add_argument("--usd", required=True, help="decimal USD, at most 6 decimal places")
    credit.add_argument("--note", default="")
    commands.add_parser("list-keys")
    revoke = commands.add_parser("revoke-key")
    revoke.add_argument("--key-id", type=int, required=True)
    commands.add_parser("list-benchmarks")
    paid = commands.add_parser("mark-benchmark-paid", help="record that a benchmark was paid for (or undo it)")
    paid.add_argument("--id", required=True)
    paid.add_argument("--unpaid", action="store_true")
    mpp_list = commands.add_parser("list-mpp-payments", help="payments taken by MPP credential, and refunds owed")
    mpp_list.add_argument("--refunds", action="store_true", help="only payments with a refund owed or sent")
    refund = commands.add_parser("mark-refund-paid", help="record a refund the operator sent by hand (sends nothing)")
    refund.add_argument("--payment-id", required=True)
    refund.add_argument("--tx", required=True, help="hash of the refund transfer")
    commands.add_parser("list-providers")
    provider = commands.add_parser("set-provider", help="approve or suspend a provider, or mark it wrapped")
    provider.add_argument("--address", required=True)
    provider.add_argument("--status", default=None)
    provider.add_argument("--kind", default=None)
    provider.add_argument(
        "--issued-at", type=int, default=None,
        help="the issued_at list-providers showed for the registration you reviewed; required to approve",
    )  # fmt: skip
    batches = commands.add_parser("list-batches")
    batches.add_argument("--all", action="store_true")
    show = commands.add_parser("show-batch")
    show.add_argument("--id", type=int, required=True)
    commands.add_parser("flush")
    confirm = commands.add_parser("confirm-batch")
    confirm.add_argument("--id", type=int, required=True)
    confirm.add_argument("--tx", required=True)
    commands.add_parser("send-status", help="what the sender sent, what is in flight, today's gas spend (reads only)")
    retry = commands.add_parser("retry-batch", help="clear a batch's failure count so that the running sender tries it again")
    retry.add_argument("--id", type=int, required=True)
    args = parser.parse_args(argv)

    target = args.db or database_url_from(os.environ) or os.environ.get("VW_DB_PATH") or Settings.db_path
    try:
        store = Store(target)
    except DatabaseError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.command == "create-key":
        key_id, raw_key = store.create_key(args.label)
        print(f"key_id: {key_id}")
        print(f"api_key: {raw_key}")
        print("Store the key now. Only its SHA-256 hash is kept; it cannot be shown again.")
    elif args.command == "add-credit":
        try:
            amount = usd_to_micro(args.usd)
            grant = ManualPayments(store).add_credit(args.key_id, amount, args.note)
        except ConfigError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except (KeyError, ValueError):
            print(f"error: no key {args.key_id}, or the amount is not above zero", file=sys.stderr)
            return 2
        print(f"credited {micro_to_usd_str(grant.amount_micro)} USD to key {grant.key_id}")
        print(f"balance: {micro_to_usd_str(grant.balance_micro)} USD ({grant.balance_micro} micro-dollars)")
    elif args.command == "list-keys":
        for key, revoked in store.list_keys():
            state = "revoked" if revoked else "active"
            print(f"{key.id}\t{state}\t{micro_to_usd_str(key.balance_micro)}\t{key.label}")
    elif args.command in ("list-benchmarks", "mark-benchmark-paid"):
        from .benchmarks import BenchmarkStore

        benchmarks = BenchmarkStore(store.database, store.now, None, BenchmarkSettings.retention_days, fresh=False)
        if args.command == "list-benchmarks":
            for ident, key_id, status, done, was_paid, created in benchmarks.listing():
                print(f"{ident}\tkey={key_id}\t{status}\texamples={done}\t{'paid' if was_paid else 'unpaid'}\tcreated_at={created}")
        elif not benchmarks.set_paid(args.id, not args.unpaid):
            print(f"error: no benchmark {args.id}", file=sys.stderr)
            return 2
        else:
            print(f"{args.id}: {'unpaid' if args.unpaid else 'paid'}")
    elif args.command in ("list-mpp-payments", "mark-refund-paid"):
        from .mpp_gateway import PaymentLedger

        ledger = PaymentLedger(store.database, store.now)
        if args.command == "list-mpp-payments":
            ledger.reconcile()
            owed = 0
            for row in ledger.listing(refunds_only=args.refunds):
                owed += row.refund_amount if row.status == "refund_owed" else 0
                refund_text = f"\trefund={row.refund_amount}\tto={row.payer}\treason={row.refund_reason}" if row.refund_amount else ""
                print(
                    f"{row.payment_id}\t{row.status}\t{row.product}\tamount={row.amount}\tpayer={row.payer}"
                    f"\ttx={row.reference}\tbought={row.receipt_id}\tpaid_at={row.created_at}{refund_text}"
                    f"{chr(9) + 'refund_tx=' + row.refund_reference if row.refund_reference else ''}"
                )
            print(f"refunds owed, base units: {owed}", file=sys.stderr)
        elif not ledger.mark_refunded(args.payment_id, args.tx.lower()):
            print(f"error: no payment {args.payment_id} with a refund owed", file=sys.stderr)
            return 2
        else:
            print(f"{args.payment_id}: refund recorded as sent in {args.tx.lower()}")
    elif args.command == "revoke-key":
        if not store.revoke_key(args.key_id):
            print(f"error: no active key {args.key_id}", file=sys.stderr)
            return 2
        print(f"revoked key {args.key_id}")
    else:
        return market_command(args, store)
    return 0


def market_command(args: argparse.Namespace, store: Store) -> int:
    from .market_store import MarketStore

    market = MarketStore(store.database)
    if args.command == "list-providers":
        for row in market.providers(with_tokens=False):
            print(
                f"{row.address}\t{row.status}\t{row.kind}\t{row.family}\t{','.join(row.roles)}\t{row.endpoint}"
                f"\t{','.join(row.task_classes)}\tissued_at={row.issued_at}"
            )
    elif args.command == "set-provider":
        try:
            found = market.set_provider(args.address.lower(), status=args.status, kind=args.kind, issued_at=args.issued_at)
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        if not found:
            print(f"error: no provider {args.address}", file=sys.stderr)
            return 2
        print(f"updated {args.address}")
    elif args.command == "list-batches":
        for batch in market.batches(unsent_only=not args.all):
            purpose = batch["transaction"].get("purpose", "settle")
            print(f"{batch['id']}\t{purpose}\tjobs={batch['jobs']}\ttx={batch['tx_hash'] or 'not sent'}")
    elif args.command in ("send-status", "retry-batch"):
        import time

        from .sender import SendLedger

        ledger = SendLedger(store.database, time.time)
        if args.command == "retry-batch":
            ledger.retry(args.id)
            print(f"batch {args.id}: failure count cleared")
        else:
            for send in reversed(ledger.recent(50)):
                print(json.dumps(send.public()))
            failures = {str(batch): value for batch, value in ledger.failures().items()}
            print(json.dumps({"gas_spent_today_micro_usd": ledger.spent_today(), "stopped": ledger.halted(), "failures": failures}), file=sys.stderr)
    elif args.command == "show-batch":
        found_batch = [batch for batch in market.batches() if batch["id"] == args.id]
        if not found_batch:
            print(f"error: no batch {args.id}", file=sys.stderr)
            return 2
        print(json.dumps(found_batch[0]["transaction"], indent=1))
    else:
        from .market_api import build_market, confirm_batch

        try:
            runtime = build_market(Settings.from_env(os.environ), store)
            if args.command == "flush":
                print(json.dumps(runtime.relayer.flush()))
            else:
                print(json.dumps(confirm_batch(runtime, args.id, args.tx)))
        except (ConfigError, ValueError, AssertionError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
