"""A cancelled offer still listed on Dexie is ours, not outside liquidity.

Live 2026-11-23 23:13: sell f7099175 (Dexie V6jAmVg6) was closed in the
wallet and marked cancelled while Dexie still listed it.  Market confidence
read it as an outside ask, the trusted midpoint fell 30%, and Close the Gap
began steering the sell side to 0.0000842.
"""

import sqlite3

import bot_loop
import database

ASSET = "b8" * 32


def _db(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "own.db")
    conn.execute(
        "CREATE TABLE offers (trade_id TEXT, dexie_id TEXT, cat_asset_id TEXT, "
        "status TEXT)"
    )
    conn.execute(
        "CREATE TABLE offer_intents (sage_trade_id TEXT, offer_text_sha256 TEXT, "
        "publication_identity TEXT, asset_id TEXT, lifecycle_state TEXT)"
    )
    conn.executemany(
        "INSERT INTO offers VALUES (?,?,?,?)",
        [
            ("f7099175", "V6jAmVg6", ASSET.upper(), "cancelled"),
            ("c535d535", "31Rn7MVq", ASSET, "open"),
            ("other", "elsewhere", "cc" * 32, "cancelled"),
        ],
    )
    conn.execute(
        "INSERT INTO offer_intents VALUES (?,?,?,?,?)",
        ("f7099175", "sha-v6j", "dexie:sha-v6j", ASSET, "cancelled"),
    )
    conn.commit()
    monkeypatch.setattr(database, "get_connection", lambda: conn)


def test_history_includes_cancelled_offers_for_the_asset(tmp_path, monkeypatch):
    _db(tmp_path, monkeypatch)

    identities = database.get_all_offer_market_identities(ASSET)

    assert {"f7099175", "V6jAmVg6", "sha-v6j", "dexie:sha-v6j"} <= identities
    assert {"c535d535", "31Rn7MVq"} <= identities
    assert "elsewhere" not in identities


def test_market_excludes_a_locally_cancelled_offer_still_on_dexie(monkeypatch):
    monkeypatch.setattr(bot_loop, "get_open_offers", lambda **_k: [])
    monkeypatch.setattr(
        bot_loop, "get_active_offer_market_identities", lambda _a: frozenset()
    )
    monkeypatch.setattr(
        bot_loop,
        "get_all_offer_market_identities",
        lambda _a: frozenset({"V6jAmVg6"}),
    )
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)

    assert "V6jAmVg6" in loop._market_own_offer_identities(ASSET)


def test_history_failure_keeps_the_open_offer_identities(monkeypatch):
    monkeypatch.setattr(
        bot_loop, "get_open_offers", lambda **_k: [{"dexie_id": "31Rn7MVq"}]
    )
    monkeypatch.setattr(
        bot_loop, "get_active_offer_market_identities", lambda _a: frozenset()
    )

    def boom(_asset):
        raise RuntimeError("db locked")

    monkeypatch.setattr(bot_loop, "get_all_offer_market_identities", boom)
    monkeypatch.setattr(bot_loop, "log_event", lambda *_a, **_k: None)
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)

    assert loop._market_own_offer_identities(ASSET) == frozenset({"31Rn7MVq"})
