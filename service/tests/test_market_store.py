"""The market tables: columns added after they first shipped, and provider tokens encrypted at rest."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from vw_service.config import ConfigError, MarketConfig
from vw_service.db import open_database
from vw_service.market_api import token_cipher
from vw_service.market_store import MIGRATIONS, MarketStore
from vw_service.token_vault import TokenCipher, TokenKeyError, is_sealed

ADDRESS = "0x" + "ab" * 20
OTHER = "0x" + "cd" * 20
TOKEN = "relayer-token-" + "x" * 32
KEY = "11" * 32

# The two tables as the first deployed version created them: without access_token, position, settle_by, posted.
OLD_SCHEMA = """
CREATE TABLE market_providers (
    address TEXT PRIMARY KEY, endpoint TEXT NOT NULL, task_classes TEXT NOT NULL, roles TEXT NOT NULL,
    family TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, issued_at BIGINT NOT NULL,
    registered_at BIGINT NOT NULL, signature TEXT NOT NULL
);
CREATE TABLE market_jobs (
    job_key TEXT PRIMARY KEY, receipt_id TEXT NOT NULL, created_at BIGINT NOT NULL, origin TEXT NOT NULL,
    custody TEXT NOT NULL, key_id BIGINT, caller TEXT NOT NULL, task_class TEXT NOT NULL, provider_a TEXT NOT NULL,
    provider_b TEXT NOT NULL, trusted TEXT NOT NULL, status TEXT NOT NULL, outcome TEXT,
    agreed BIGINT NOT NULL DEFAULT 0, paid_a BIGINT NOT NULL DEFAULT 0, paid_b BIGINT NOT NULL DEFAULT 0,
    paid_trusted BIGINT NOT NULL DEFAULT 0, fee BIGINT NOT NULL DEFAULT 0, charged BIGINT NOT NULL DEFAULT 0,
    budget BIGINT NOT NULL, expiry BIGINT NOT NULL, not_before BIGINT NOT NULL DEFAULT 0, settlement TEXT,
    batch_id BIGINT, channel_id TEXT, reason TEXT, settled_at BIGINT
);
INSERT INTO market_providers VALUES
    ('0xabababababababababababababababababababab', 'https://p.example', '["arith"]', '["low_cost"]', 'x',
     'independent', 'approved', 5, 6, '0x00');
INSERT INTO market_jobs (job_key, receipt_id, created_at, origin, custody, caller, task_class, provider_a,
    provider_b, trusted, status, budget, expiry, settlement)
    VALUES ('0x01', 'rcpt_old', 1, 'third_party', 'custodial', '0xcc', 'arith', '0xaa', '0xbb', '0xdd', 'queued', 10, 99, '{}');
"""


def save(store: MarketStore, address: str = ADDRESS, token: str = TOKEN, issued_at: int = 10) -> None:
    store.save_provider(
        address=address, endpoint="https://p.example", task_classes=("arith",), roles=("low_cost",), family="x",
        kind="independent", status="approved", issued_at=issued_at, signature="0x00", access_token=token,
    )  # fmt: skip


def raw_token(path: Path, address: str = ADDRESS) -> str:
    with sqlite3.connect(path) as con:
        return str(con.execute("SELECT access_token FROM market_providers WHERE address = ?", (address,)).fetchone()[0])


def test_columns_added_after_the_first_release_are_migrated_into_an_old_database(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as con:
        con.executescript(OLD_SCHEMA)
    store = MarketStore(open_database(str(path)), clock=lambda: 50.0)
    assert store.migrated == [f"{table}.{column}" for table, column, _ in MIGRATIONS]
    assert {"market_providers.access_token", "market_jobs.position"} <= set(store.migrated)
    # Old rows read with the defaults, and the new columns work.
    (row,) = store.providers()
    assert row.address == ADDRESS and row.access_token == ""
    (job,) = store.due()
    assert job.job_key == "0x01"
    save(store, issued_at=11)
    assert store.providers()[0].access_token == TOKEN
    store.add_job(
        job_key="0x02", receipt_id="rcpt_new", origin="third_party", custody="custodial", key_id=None, caller="0xcc",
        task_class="arith", provider_a="0xaa", provider_b="0xbb", trusted="0xdd", status="queued", budget=10,
        expiry=999, settlement={}, position=1, settle_by=400,
    )  # fmt: skip
    assert [j.job_key for j in store.due()] == ["0x02", "0x01"]  # the one with a trusted-window deadline first
    assert [j.job_key for j in store.at_risk(400)] == ["0x02"] and store.at_risk(399) == []
    store.mark_posted("0x02")
    assert store.at_risk(400) == []
    # A second start finds nothing to do.
    assert MarketStore(open_database(str(path))).migrated == []


def test_a_fresh_database_needs_no_migration(tmp_path: Path) -> None:
    assert MarketStore(open_database(str(tmp_path / "new.sqlite3"))).migrated == []


def test_provider_tokens_are_encrypted_at_rest_and_bound_to_their_provider(tmp_path: Path) -> None:
    path = tmp_path / "vault.sqlite3"
    store = MarketStore(open_database(str(path)), token_cipher=TokenCipher.from_text(KEY))
    save(store)
    save(store, OTHER, "")
    stored = raw_token(path)
    assert is_sealed(stored) and TOKEN not in stored and "relayer-token" not in path.read_bytes().decode("latin-1")
    assert raw_token(path, OTHER) == ""  # no token: nothing to hide
    assert {row.address: row.access_token for row in store.providers()} == {ADDRESS: TOKEN, OTHER: ""}
    assert TOKEN not in repr(store.providers()) and KEY not in repr(TokenCipher.from_text(KEY))
    # Without the key the listing still works, the tokens do not.
    keyless = MarketStore(open_database(str(path)))
    assert [row.access_token for row in keyless.providers(with_tokens=False)] == ["", ""]
    with pytest.raises(TokenKeyError):
        keyless.providers()
    with pytest.raises(TokenKeyError):
        MarketStore(open_database(str(path)), token_cipher=TokenCipher.from_text("22" * 32)).providers()
    # A ciphertext copied into another provider's row does not open.
    with sqlite3.connect(path) as con:
        con.execute("UPDATE market_providers SET access_token = ? WHERE address = ?", (stored, OTHER))
    with pytest.raises(TokenKeyError):
        store.providers()


def test_tokens_stored_before_a_key_was_configured_are_encrypted_at_the_next_start(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    save(MarketStore(open_database(str(path))))
    assert raw_token(path) == TOKEN
    store = MarketStore(open_database(str(path)), token_cipher=TokenCipher.from_text("0x" + KEY))
    assert is_sealed(raw_token(path)) and store.providers()[0].access_token == TOKEN


def test_the_chain_backend_refuses_to_start_without_a_token_key() -> None:
    chain = MarketConfig(settlement_address="0x" + "11" * 20, backend="chain", rpc_url="http://127.0.0.1:1")
    with pytest.raises(ConfigError, match="VW_MARKET_TOKEN_KEY"):
        token_cipher(chain, {})
    with pytest.raises(ConfigError, match="64 hex digits"):
        token_cipher(chain, {"VW_MARKET_TOKEN_KEY": "too-short"})
    assert token_cipher(chain, {"VW_MARKET_TOKEN_KEY": KEY}) is not None
    import base64

    assert token_cipher(chain, {"VW_MARKET_TOKEN_KEY": base64.b64encode(bytes(32)).decode()}) is not None
    memory = MarketConfig(settlement_address="0x" + "11" * 20, backend="memory")
    assert token_cipher(memory, {}) is None
