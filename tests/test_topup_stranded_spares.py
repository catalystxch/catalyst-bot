"""Live top-up must not count stranded tier coins as healthy spares.

Found on the live MZ bot (2026-12-03): the CAT-outer pool rebuild combined the
three extreme coins the previous top-up had just made, 11 times in a row. The
extreme bucket also held older coins with no durable purpose. The top-up check
ignores those (they can never back an offer), but the rebuild counted them
toward the extreme target, called the fresh coins "excess" and took them.

On 2026-12-04 the same mismatch left the inner tier empty (sells 24/25): the
emergency source gate only looked at reserve and small coins, so the inner
top-up never tried a rebuild even though the outer tier held ~450k MZ of
surplus and stranded spare coins.
"""

from decimal import Decimal
from unittest.mock import patch

import pytest

import coin_manager
from config import cfg

EXTREME = 11_547_219
OUTER = 22_350_590
INNER = 38_901_199


def _rec(cid, amount, purpose="replacement", known=True):
    rec = {"coin_id": cid, "coin": {"amount": amount}}
    # Production classification annotates every record; ``known`` mirrors
    # whether the coin already has a row in CATalyst's database.
    rec["_catalyst_policy_purpose"] = purpose
    rec["_catalyst_db_known"] = known
    return rec


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(cfg, "MAX_ACTIVE_SELL_OFFERS", 25, raising=False)
    monkeypatch.setattr(cfg, "MAX_ACTIVE_BUY_OFFERS", 25, raising=False)
    monkeypatch.setattr(cfg, "COIN_PREP_MULTIPLIER", Decimal("1"), raising=False)
    monkeypatch.setattr(cfg, "TIER_ENABLED", True, raising=False)
    mgr = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    sizes = {
        "inner": Decimal("4.0281"),
        "mid": Decimal("3.3567"),
        "outer": Decimal("2.5176"),
        "extreme": Decimal("1.3427"),
    }
    monkeypatch.setattr(
        mgr, "_configured_tier_sizes_xch", lambda *a, **k: dict(sizes)
    )
    return mgr


def _loop_inventory():
    fresh_extreme = [_rec(f"0xfreshext{i}", EXTREME) for i in range(3)]
    stranded_extreme = [_rec(f"0xoldext{i}", 9_993_314, purpose=None) for i in range(6)]
    return {
        "reserve": [],
        "small": [],
        "inner": [],
        "mid": [],
        "outer": [_rec("0xout0", OUTER), _rec("0xout1", OUTER)],
        # Fresh coins first: the bucket order is not a quality signal.
        "extreme": fresh_extreme + stranded_extreme,
    }


def test_excess_counts_only_usable_coins_toward_target(manager):
    # Extreme target is 6. Only 3 usable coins → nothing usable is excess,
    # but all 6 stranded coins are recyclable.
    inv = _loop_inventory()
    ids = {
        coin_manager._coin_id_from_record(r)
        for r in manager._pool_rebuild_excess_records(inv, is_cat=True)
    }
    assert ids == {f"0xoldext{i}" for i in range(6)}
    assert manager._unlocked_excess_spare_mojos(inv, is_cat=True) == 6 * 9_993_314


def test_unknown_coins_without_db_row_are_never_recycled(manager):
    # A wallet coin CATalyst has not recorded yet (e.g. a split output still
    # being registered) is not stranded — leave it alone.
    inv = _loop_inventory()
    inv["extreme"] = inv["extreme"][:3] + [
        _rec("0xunregistered", 9_993_314, purpose=None, known=False)
    ]
    assert manager._pool_rebuild_excess_records(inv, is_cat=True) == []


def test_unannotated_legacy_records_keep_old_counting(manager):
    target = 9
    inv = {
        "outer": [
            {"coin_id": f"0xo{i}", "coin": {"amount": OUTER}} for i in range(target + 2)
        ],
    }
    # Unannotated (legacy/test) records all count as usable: 2 excess.
    got = manager._pool_rebuild_excess_records(
        inv, is_cat=True, per_tier_targets={"outer": target}
    )
    assert len(got) == 2


def test_outer_rebuild_recycles_stranded_coins_not_fresh_extreme(manager):
    inv = _loop_inventory()
    captured = {}

    def fake_consolidate(name, wallet_id, total, is_cat, source_coin_ids=None):
        captured["ids"] = list(source_coin_ids or [])
        return True

    with (
        patch.object(manager, "_consolidate_coins", side_effect=fake_consolidate),
        patch.object(
            manager,
            "_filter_out_durable_reconciliation_protected_ids",
            side_effect=lambda ids: list(ids),
        ),
        patch.object(manager, "_filter_out_protected_coin_ids", side_effect=lambda ids: list(ids), create=True),
        patch.object(manager, "_record_topup_pool_refund", lambda *a, **k: None, create=True),
        patch.object(manager, "_is_topup_source_backed_off", return_value=False),
        patch.object(coin_manager, "log_event"),
    ):
        result = manager._smart_topup_wallet(
            "CAT-outer",
            wallet_id=2,
            inventory=inv,
            trading_size_mojos=OUTER,
            needed=2,
            is_cat=True,
        )

    assert result == "rebuild"
    assert not any(cid.startswith("0xfreshext") for cid in captured["ids"])
    assert set(captured["ids"]) == {f"0xoldext{i}" for i in range(6)}


def test_inner_topup_source_sees_surplus_in_other_tiers(manager):
    manager._cat_inventory = {
        "reserve": [],
        "small": [],
        "inner": [],
        "mid": [_rec(f"0xmid{i}", 33_369_496) for i in range(11)],
        "outer": [_rec(f"0xout{i}", 26_563_226) for i in range(11)]
        + [_rec(f"0xoutold{i}", 24_401_685, purpose=None) for i in range(7)],
        "extreme": [_rec(f"0xext{i}", EXTREME) for i in range(3)],
    }
    assert not manager._optional_topup_source_available("cat", INNER)
    assert manager._optional_topup_source_available(
        "cat", INNER, include_excess_spares=True
    )


def test_source_gate_still_false_without_surplus(manager):
    manager._cat_inventory = {
        "reserve": [],
        "small": [],
        "mid": [_rec(f"0xmid{i}", 33_369_496) for i in range(11)],
        "outer": [_rec(f"0xout{i}", OUTER) for i in range(9)],
    }
    assert not manager._optional_topup_source_available(
        "cat", INNER, include_excess_spares=True
    )
