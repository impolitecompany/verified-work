"""Operator CLI: keys, paid credit (checkout is not built), benchmarks, payments, billing, the market.

    python -m vw_service.admin create-key --label X
    python -m vw_service.admin add-credit --key-id N --usd 5      # paid credit (manual invoicing); or --account-id N
    python -m vw_service.admin list-accounts                # id, keys, balance (trial and paid), last grant
    python -m vw_service.admin billing-report [--days 30]   # price against execution cost, over-price jobs, settlement
    python -m vw_service.admin dashboard --account-id N [--days 30]   # the customer's dashboard, with our cost
    python -m vw_service.admin list-keys                    # id, state, balance, terms, label
    python -m vw_service.admin set-terms --key-id N [--price-usd X | --standard-price] [--operator | --customer]
                                         [--source TEXT]    # or --account-id N: the wallet's price, owner, origin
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
from .store import KeyRow, Store


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vw_service.admin", description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=None, help="SQLite path or database URL (default: from the environment)")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create-key", help="create an API key; the key is printed once")
    create.add_argument("--label", required=True)
    credit = commands.add_parser("add-credit", help="manual credit, standing in for checkout")
    credit_target = credit.add_mutually_exclusive_group(required=True)
    credit_target.add_argument("--key-id", type=int)
    credit_target.add_argument("--account-id", type=int)
    credit.add_argument("--usd", required=True, help="decimal USD, at most 6 decimal places")
    credit.add_argument("--note", default="")
    commands.add_parser("list-keys")
    terms = commands.add_parser("set-terms", help="a wallet's own price, whether it is the operator's, where it came from")
    terms_target = terms.add_mutually_exclusive_group(required=True)
    terms_target.add_argument("--key-id", type=int)
    terms_target.add_argument("--account-id", type=int)
    terms_price = terms.add_mutually_exclusive_group()
    terms_price.add_argument("--price-usd", help="the price of every job and shadow job, decimal USD")
    terms_price.add_argument("--standard-price", action="store_true", help="return to the standard prices")
    terms_owner = terms.add_mutually_exclusive_group()
    terms_owner.add_argument("--operator", action="store_true", help="the operator's own wallet: never customer traffic")
    terms_owner.add_argument("--customer", action="store_true", help="a customer's wallet (the default)")
    terms.add_argument("--source", help="where the account came from, at most 80 characters; '' clears it")
    commands.add_parser("list-accounts")
    report = commands.add_parser("billing-report", help="price against execution cost per kind and class, and over-price jobs")
    report.add_argument("--days", type=int, default=30)
    commands.add_parser("unresolved-holds", help="holds older than an hour that were neither kept nor given back (reads only)")
    board = commands.add_parser("dashboard", help="an account's dashboard as JSON, with our execution cost")
    board.add_argument("--account-id", type=int, required=True)
    board.add_argument("--days", type=int, default=30, choices=(7, 30))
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
    provider.add_argument("--name", default=None, help="who runs it, as the market's list shows it")
    provider.add_argument("--model", default=None, help="the model, as the market's list shows it")
    provider.add_argument("--size", default=None, help="small, medium or large; empty for not known")
    provider.add_argument("--privacy", default=None, help="no_retention or attested, once checked; empty for not checked")
    provider.add_argument(
        "--issued-at", type=int, default=None,
        help="the issued_at list-providers showed for the registration you reviewed; required to approve or label",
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
        credit_key: int | None = args.key_id if args.account_id is None else wallet_of(store, args.account_id)
        if credit_key is None:
            print(f"error: no account {args.account_id}", file=sys.stderr)
            return 2
        try:
            amount = usd_to_micro(args.usd)
            grant = ManualPayments(store).add_credit(credit_key, amount, args.note)
        except ConfigError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        except (KeyError, ValueError):
            print(f"error: no key {credit_key}, or the amount is not above zero", file=sys.stderr)
            return 2
        print(f"credited {micro_to_usd_str(grant.amount_micro)} USD of paid credit to key {grant.key_id}")
        print(f"balance: {micro_to_usd_str(grant.balance_micro)} USD ({grant.balance_micro} micro-dollars)")
    elif args.command == "list-keys":
        for key, revoked in store.list_keys():
            state = "revoked" if revoked else "active"
            print(f"{key.id}\t{state}\t{micro_to_usd_str(key.balance_micro)}\t{terms_text(key)}\t{key.label}")
    elif args.command == "set-terms":
        wallet_key: int | None = args.key_id if args.account_id is None else wallet_of(store, args.account_id)
        if wallet_key is None or store.get_key(wallet_key) is None:
            missing = f"account {args.account_id}" if args.account_id is not None else f"key {args.key_id}"
            print(f"error: no {missing}", file=sys.stderr)
            return 2
        try:
            price_micro: int | None | bool = None if args.standard_price else (usd_to_micro(args.price_usd) if args.price_usd else False)
            changed = store.set_terms(
                wallet_key, price_micro=price_micro, operator=True if args.operator else (False if args.customer else None),
                source=args.source,
            )  # fmt: skip
        except (ConfigError, ValueError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        print(f"wallet {changed.wallet_id}: {terms_text(changed)}")
    elif args.command == "list-accounts":
        with store.database.begin(False) as con:
            rows = con.execute("SELECT id, wallet_key_id, last_grant_micro, created_at FROM accounts ORDER BY id").fetchall()
        for account_id, wallet, last_grant, created in rows:
            keys = store.list_keys(int(account_id))
            active = sum(1 for _, revoked in keys if not revoked)
            current = store.get_key(int(wallet)) if wallet is not None else None
            balance = f"{micro_to_usd_str(current.balance_micro)}\ttrial={micro_to_usd_str(current.trial_micro)}" if current else "-"
            wallet_terms = terms_text(current) if current else "-"
            print(f"{account_id}\tkeys={active}/{len(keys)}\t{balance}\t{wallet_terms}\tlast_grant={micro_to_usd_str(int(last_grant))}\tcreated_at={created}")
    elif args.command in ("billing-report", "unresolved-holds"):
        from .billing import Billing
        from .config import SignupSettings
        from .mailer import NullMailer

        billing = Billing(Settings.from_env({}).billing, SignupSettings(), store, NullMailer())
        if args.command == "billing-report":
            print(json.dumps(billing.report(store.now() - args.days * 86_400), indent=1))
        else:
            holds = billing.unresolved_holds()
            print(json.dumps({"count": len(holds), "price_micro": sum(h["price_micro"] for h in holds), "holds": holds}, indent=1))
    elif args.command == "dashboard":
        from .benchmarks import data_cipher_from_env
        from .dashboard import dashboard_data
        from .shadow import ShadowStore

        wallet = wallet_of(store, args.account_id)
        owner = store.get_key(wallet) if wallet is not None else None
        if owner is None:
            print(f"error: no account {args.account_id}", file=sys.stderr)
            return 2
        shadows = ShadowStore(store, data_cipher_from_env(BenchmarkSettings()), 30, fresh=False)
        print(json.dumps(dashboard_data(store, shadows, owner, args.days, include_cost=True), indent=1))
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
                owed += row.refund_due if row.refund_state == "owed" else 0
                back = row.refund_amount if row.refund_state in ("sending", "sent") else row.refund_due
                refund_text = (
                    f"\trefund={back}\trefund_state={row.refund_state}\tto={row.payer}\treason={row.refund_reason}"
                    if row.refund_state
                    else ""
                )
                cost_text = "" if row.job_cost is None else f"\tcost={row.job_cost}"
                print(
                    f"{row.payment_id}\t{row.status}\t{row.product}\tamount={row.amount}{cost_text}\tpayer={row.payer}"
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


def terms_text(key: KeyRow) -> str:
    price = "standard" if key.price_micro is None else micro_to_usd_str(key.price_micro)
    return f"price={price}\t{'operator' if key.operator else 'customer'}\tsource={key.source or '-'}"


def wallet_of(store: Store, account_id: int) -> int | None:
    with store.database.begin(False) as con:
        row = con.execute("SELECT wallet_key_id FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return None if row is None or row[0] is None else int(row[0])


def market_command(args: argparse.Namespace, store: Store) -> int:
    from .market_store import MarketStore

    market = MarketStore(store.database)
    if args.command == "list-providers":
        for row in market.providers(with_tokens=False):
            print(
                f"{row.address}\t{row.status}\t{row.kind}\t{row.family}\t{','.join(row.roles)}\t{row.endpoint}"
                f"\t{','.join(row.task_classes)}\t{row.name}\t{row.model}\t{row.size}\t{row.privacy}\tissued_at={row.issued_at}"
            )
    elif args.command == "set-provider":
        try:
            found = market.set_provider(
                args.address.lower(), status=args.status, kind=args.kind, issued_at=args.issued_at, name=args.name,
                model=args.model, size=args.size, privacy=args.privacy,
            )  # fmt: skip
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
        from .billing import Billing
        from .mailer import NullMailer
        from .market_api import build_market, confirm_batch

        try:
            market_env = Settings.from_env(os.environ)
            runtime = build_market(market_env, store)
            if args.command == "flush":
                # As in the service: a job it rejects gives back its price, now or when the price is recorded.
                biller = Billing(market_env.billing, market_env.signup, store, NullMailer())
                runtime.relayer.refund_hook = biller.refund_rejected_in
                print(json.dumps(runtime.relayer.flush()))
            else:
                print(json.dumps(confirm_batch(runtime, args.id, args.tx)))
        except (ConfigError, ValueError, AssertionError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
