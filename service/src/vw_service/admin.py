"""Operator CLI. Stands in for signup and checkout, neither of which is built.

    python -m vw_service.admin create-key --label X
    python -m vw_service.admin add-credit --key-id N --usd 5
    python -m vw_service.admin list-keys
    python -m vw_service.admin revoke-key --key-id N

The database is `--db PATH`, else VW_DB_PATH from the process environment, else the default.
"""

from __future__ import annotations

import argparse
import os
import sys

from .config import ConfigError, Settings, micro_to_usd_str, usd_to_micro
from .payments import ManualPayments
from .store import Store


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vw_service.admin", description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=None, help="SQLite path (default: VW_DB_PATH or vw_service.sqlite3)")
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
    args = parser.parse_args(argv)

    store = Store(args.db or os.environ.get("VW_DB_PATH") or Settings.db_path)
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
    elif args.command == "revoke-key":
        if not store.revoke_key(args.key_id):
            print(f"error: no active key {args.key_id}", file=sys.stderr)
            return 2
        print(f"revoked key {args.key_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
