"""Regression coverage for runtime top-up Task 12 reconciliation."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import coin_manager
import database
import mutation_gate
import replacement_capacity


SOURCE = "01" * 32
MISFIT = "02" * 32
FEE = "03" * 32
TARGET = "11" * 32
CHANGE = "22" * 32


def _identity() -> dict:
    binding = mutation_gate.WalletIdentityBinding(
        backend="sage",
        name="TEST 7",
        fingerprint=736588221,
        network_id="mainnet",
        kind="bls",
        has_secrets=True,
        bound_at_utc="2026-08-22T19:59:59.000000Z",
        maximum_age_seconds=15,
    )
    return mutation_gate.wallet_identity_binding_payload(binding)


def _prep_contract() -> dict:
    return {
        "operation_kind": "split",
        "purpose": "replacement",
        "target_contract": {
            "wallet_type": "cat",
            "outputs": [
                {
                    "output_index": 0,
                    "amount_mojos": 100,
                    "purpose": "replacement",
                },
                {
                    "output_index": 1,
                    "amount_mojos": 400,
                    "purpose": "top_up",
                },
            ],
        },
        "pre_view_coin_ids": [SOURCE],
    }


def test_runtime_topup_persists_prepared_before_dispatch(monkeypatch):
    """A live top-up must become recoverable before Sage receives the spend."""

    events = []
    identity = _identity()

    def claim(**kwargs):
        events.append(("claim", kwargs))
        return {"claim_token": "a" * 64, "generation": 1}

    def prepare(**kwargs):
        events.append(("prepare", kwargs))
        contract = replacement_capacity.canonical_coin_prep_contract(
            operation_kind=kwargs["operation_kind"],
            purpose=kwargs["purpose"],
            source_coin_ids=kwargs["source_coin_ids"],
            target_contract=kwargs["target_contract"],
        )
        return {
            "operation": {
                "operation_id": contract["operation_id"],
                "source_coin_ids_json": json.dumps(kwargs["source_coin_ids"]),
                "target_contract_json": json.dumps(kwargs["target_contract"]),
                "wallet_identity_json": json.dumps(kwargs["wallet_identity_json"]),
                "prepared_evidence_json": json.dumps(kwargs["evidence_json"]),
                "effect_claim_token": kwargs["effect_claim_token"],
                "effect_claim_generation": kwargs["effect_claim_generation"],
            }
        }

    def begin(*_args, **_kwargs):
        events.append(("begin", {}))
        return object()

    def callback():
        events.append(("adapter", {}))
        return {"transaction_id": "0xtx"}

    outcomes = []
    monkeypatch.setattr(coin_manager, "claim_wallet_effect", claim)
    monkeypatch.setattr(coin_manager, "prepare_coin_prep_operation", prepare)
    monkeypatch.setattr(
        coin_manager, "wallet_effect_claim_is_current", lambda *_a, **_k: True
    )
    monkeypatch.setattr(coin_manager, "begin_wallet_effect_dispatch", begin)
    monkeypatch.setattr(
        coin_manager, "wallet_effect_adapter_dispatch_authority", nullcontext
    )
    monkeypatch.setattr(
        coin_manager, "complete_wallet_effect_dispatch", lambda *_a, **_k: "SUBMITTED"
    )
    monkeypatch.setattr(
        coin_manager,
        "record_coin_prep_operation_outcome",
        lambda *a, **k: outcomes.append((a, k)),
    )
    monkeypatch.setattr(
        coin_manager, "_current_coin_prep_wallet_identity", lambda: identity
    )

    receipt = coin_manager._run_claimed_wallet_effect(
        "coin_manager.topup_split_sage",
        callback,
        source_coin_ids=[SOURCE],
        _prep_contract=_prep_contract(),
    )

    assert [event[0] for event in events] == ["claim", "prepare", "begin", "adapter"]
    assert events[0][1]["operation_id"].startswith("coin-prep:")
    assert receipt.operation["operation_id"] == events[0][1]["operation_id"]
    assert receipt.result == {"transaction_id": "0xtx"}
    assert receipt.dispatch_outcome == "SUBMITTED"
    assert outcomes[0][1]["outcome"] == "SUBMITTED_UNKNOWN"


def test_runtime_topup_retry_gets_a_distinct_durable_operation_id(monkeypatch):
    """A proven no-effect retry must not collide with its immutable first attempt."""

    operation_ids = []
    monkeypatch.setattr(
        coin_manager,
        "claim_wallet_effect",
        lambda **kwargs: operation_ids.append(kwargs["operation_id"]),
    )
    monkeypatch.setattr(coin_manager, "_current_coin_prep_wallet_identity", _identity)

    for _attempt in range(2):
        result = coin_manager._run_claimed_wallet_effect(
            "coin_manager.topup_split_sage",
            lambda: {"transaction_id": "0xunused"},
            source_coin_ids=[SOURCE],
            _prep_contract=_prep_contract(),
        )
        assert result is coin_manager._WALLET_EFFECT_DENIED

    assert len(operation_ids) == 2
    assert operation_ids[0] != operation_ids[1]


def test_runtime_cat_consolidation_claims_dedicated_xch_fee_coin(monkeypatch):
    claims = []
    callbacks = []

    monkeypatch.setattr(
        coin_manager,
        "claim_wallet_effect",
        lambda **kwargs: (
            claims.append(kwargs) or {"claim_token": "a" * 64, "generation": 1}
        ),
    )
    monkeypatch.setattr(
        coin_manager, "wallet_effect_claim_is_current", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        coin_manager, "begin_wallet_effect_dispatch", lambda *_a, **_k: object()
    )
    monkeypatch.setattr(
        coin_manager, "wallet_effect_adapter_dispatch_authority", nullcontext
    )
    monkeypatch.setattr(
        coin_manager, "complete_wallet_effect_dispatch", lambda *_a, **_k: "SUBMITTED"
    )

    result = coin_manager._run_claimed_wallet_effect(
        "coin_manager.consolidate_cat_sage",
        lambda: callbacks.append(True) or {"transaction_id": "0xtx"},
        source_coin_ids=[SOURCE, MISFIT],
        fee_mojos=10,
        fee_coin_ids=[FEE],
    )

    assert result == {"transaction_id": "0xtx"}
    assert callbacks == [True]
    assert claims == [
        {
            "operation_id": "coin_manager.consolidate_cat_sage",
            "source_coin_ids": [SOURCE, MISFIT],
            "fee_coin_ids": [FEE],
        }
    ]


def test_cat_consolidation_journals_and_confirms_exact_post_view(monkeypatch):
    """A submitted CAT reserve combine must be restart-recoverable."""

    source_a = "0x" + SOURCE
    source_b = "0x" + MISFIT
    fee_coin = "0x" + FEE
    output = "0x" + TARGET
    pre_owned = {source_a: 40, source_b: 60, "0x" + CHANGE: 5}
    post_owned = {output: 100, "0x" + CHANGE: 5}
    captured = {}
    confirmations = []
    receipt = coin_manager._PreparedWalletEffectReceipt(
        result={
            "success": True,
            "transaction_id": "0xcatcombine",
            "coin_spends": [{}, {}, {}],
        },
        operation={"operation_id": "coin-prep:" + "c" * 64},
        dispatch_outcome="SUBMITTED",
    )

    def exact_effect(**kwargs):
        captured.update(kwargs)
        return receipt

    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    manager._recent_consolidate_submissions = {}
    manager.fee_pool = SimpleNamespace(reserve=lambda: fee_coin)
    monkeypatch.setattr(coin_manager, "get_wallet_type", lambda: "sage")
    monkeypatch.setattr(
        coin_manager,
        "authorize_wallet_effect_coin_ids",
        lambda coin_ids: list(coin_ids),
    )
    monkeypatch.setattr(manager, "_tx_fee_mojos", lambda: 10)
    monkeypatch.setattr(manager, "_fee_pool_enabled", lambda: True)
    monkeypatch.setattr(
        manager, "_filter_out_protected_coin_ids", lambda coin_ids: coin_ids
    )
    monkeypatch.setattr(
        coin_manager, "get_coin_reconciliation_protected_ids", lambda _ids: []
    )
    owned_views = iter([pre_owned, post_owned])
    monkeypatch.setattr(
        manager,
        "_get_owned_coin_amount_map",
        lambda *_args, **_kwargs: next(owned_views),
    )
    monkeypatch.setattr(manager, "_run_exact_cat_combine_effect", exact_effect)
    monkeypatch.setattr(
        manager,
        "_confirm_runtime_topup_prep",
        lambda actual_receipt, *, owned_map: (
            confirmations.append((actual_receipt, owned_map)) or True
        ),
    )

    result = manager._consolidate_coins(
        "CAT-inner", 2, 100, True, source_coin_ids=[source_a, source_b]
    )

    assert result is True
    assert captured["prep_contract"] == {
        "operation_kind": "combine",
        "purpose": "top_up",
        "target_contract": {
            "wallet_type": "cat",
            "outputs": [
                {
                    "output_index": 0,
                    "amount_mojos": 100,
                    "purpose": "top_up",
                }
            ],
        },
        "pre_view_coin_ids": sorted(
            coin_id.removeprefix("0x") for coin_id in pre_owned
        ),
    }
    assert confirmations == [(receipt, post_owned)]


def test_xch_pool_rebuild_journals_and_confirms_before_next_topup(monkeypatch):
    """An XCH pool rebuild must resolve its submitted claim before reuse.

    This reproduces the 2026-09-13 live failure: a fee-pool rebuild submitted
    successfully, but because the XCH combine had no Task 12 contract its
    wallet-effect latch remained blocking.  The next top-up then stopped the
    bot with ``MUTATION_GATE_SAFETY_STOP`` before it could spend the confirmed
    rebuilt output.
    """

    source_a = "0x" + SOURCE
    source_b = "0x" + MISFIT
    output = "0x" + TARGET
    fee_mojos = 10
    pre_owned = {source_a: 40, source_b: 60, "0x" + CHANGE: 5}
    post_owned = {output: 90, "0x" + CHANGE: 5}
    captured = {}
    confirmations = []
    receipt = coin_manager._PreparedWalletEffectReceipt(
        result={
            "success": True,
            "transaction_id": "0xxchcombine",
            "coin_spends": [{}, {}],
        },
        operation={"operation_id": "coin-prep:" + "d" * 64},
        dispatch_outcome="SUBMITTED",
    )

    def claimed_effect(operation, callback, **kwargs):
        captured["operation"] = operation
        captured.update(kwargs)
        callback()
        return receipt

    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    manager._recent_consolidate_submissions = {}
    monkeypatch.setattr(coin_manager, "get_wallet_type", lambda: "sage")
    monkeypatch.setattr(
        coin_manager,
        "authorize_wallet_effect_coin_ids",
        lambda coin_ids: list(coin_ids),
    )
    monkeypatch.setattr(manager, "_tx_fee_mojos", lambda: fee_mojos)
    monkeypatch.setattr(
        manager, "_filter_out_protected_coin_ids", lambda coin_ids: coin_ids
    )
    monkeypatch.setattr(
        coin_manager, "get_coin_reconciliation_protected_ids", lambda _ids: []
    )
    owned_views = iter([pre_owned, post_owned])
    monkeypatch.setattr(
        manager,
        "_get_owned_coin_amount_map",
        lambda *_args, **_kwargs: next(owned_views),
    )
    monkeypatch.setattr(coin_manager, "_run_claimed_wallet_effect", claimed_effect)
    monkeypatch.setattr(
        manager,
        "_confirm_runtime_topup_prep",
        lambda actual_receipt, *, owned_map: (
            confirmations.append((actual_receipt, owned_map)) or True
        ),
    )
    monkeypatch.setattr("wallet.combine_coins", lambda **_kwargs: {"success": True})

    result = manager._consolidate_coins(
        "XCH-fees", 1, 100, False, source_coin_ids=[source_a, source_b]
    )

    assert result is True
    assert captured["operation"] == "coin_manager.consolidate_sage"
    assert captured["_prep_contract"] == {
        "operation_kind": "combine",
        "purpose": "top_up",
        "target_contract": {
            "wallet_type": "xch",
            "outputs": [
                {
                    "output_index": 0,
                    "amount_mojos": 90,
                    "purpose": "top_up",
                }
            ],
        },
        "pre_view_coin_ids": sorted(
            coin_id.removeprefix("0x") for coin_id in pre_owned
        ),
    }
    assert confirmations == [(receipt, post_owned)]


def test_runtime_fee_topup_contract_purposes_new_coins_as_fee_reserve():
    """Fee-tier refills must create authoritative fee capacity, not replacements."""

    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    source = "0x" + SOURCE

    contract = manager._build_runtime_topup_prep_contract(
        pre_owned_map={source: 10_000},
        source_coin_id=source,
        num_to_create=4,
        trading_size_mojos=1_000,
        fee_mojos=10,
        is_cat=False,
        output_purpose="fee_reserve",
    )

    assert contract["purpose"] == "fee_reserve"
    assert contract["target_contract"]["outputs"] == [
        {
            "output_index": index,
            "amount_mojos": 1_000,
            "purpose": "fee_reserve",
        }
        for index in range(4)
    ] + [
        {
            "output_index": 4,
            "amount_mojos": 5_990,
            "purpose": "top_up",
        }
    ]


def _settled_detail(heights: dict) -> dict:
    return {
        "0x" + coin_id: {
            "amount": amount,
            "created_height": height,
            "spent_height": None,
        }
        for coin_id, (amount, height) in heights.items()
    }


def _runtime_confirmation_case(monkeypatch, detail):
    identity = _identity()
    operation = {
        "operation_id": "coin-prep:" + "c" * 64,
        "source_coin_ids_json": json.dumps([SOURCE]),
        "target_contract_json": json.dumps(_prep_contract()["target_contract"]),
        "wallet_identity_json": json.dumps(identity),
        "prepared_evidence_json": json.dumps({"pre_view_coin_ids": [SOURCE]}),
        "effect_claim_token": "a" * 64,
        "effect_claim_generation": 1,
    }
    receipt = coin_manager._PreparedWalletEffectReceipt(
        result={"transaction_id": "0xtx"},
        operation=operation,
        dispatch_outcome="SUBMITTED",
    )
    recorded = []
    observed = datetime(2026, 8, 22, 20, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        mutation_gate,
        "validate_wallet_identity",
        lambda *_a, **_k: {
            "allowed": True,
            "observed_at_utc": observed.isoformat(timespec="microseconds").replace(
                "+00:00", "Z"
            ),
        },
    )
    monkeypatch.setattr(
        coin_manager,
        "get_wallet_identity",
        lambda: {"success": True, "fingerprint": 736588221, "network_id": "mainnet"},
    )
    monkeypatch.setattr(coin_manager, "get_owned_coins_detailed", lambda _wid: detail)
    monkeypatch.setattr(
        coin_manager,
        "record_coin_prep_operation_outcome",
        lambda *args, **kwargs: recorded.append((args, kwargs)),
    )
    monkeypatch.setattr(database, "upsert_coin", lambda **kwargs: True)
    monkeypatch.setattr(database, "set_coin_designation", lambda *a, **k: True)
    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    confirmed = manager._confirm_runtime_topup_prep(
        receipt,
        owned_map={"0x" + TARGET: 100, "0x" + CHANGE: 400},
    )
    return confirmed, recorded


@pytest.mark.parametrize(
    "detail",
    [
        # Live 2026-11-22: Sage listed the predicted output one second after
        # submission; it never settled and later vanished.
        _settled_detail({TARGET: (100, None), CHANGE: (400, None)}),
        _settled_detail({TARGET: (100, 5_000_000), CHANGE: (400, 0)}),
        _settled_detail({TARGET: (100, 5_000_000)}),
        None,
    ],
)
def test_runtime_topup_optimistic_output_view_is_not_confirmation(monkeypatch, detail):
    """Only outputs with a positive created_height prove the effect settled."""

    confirmed, recorded = _runtime_confirmation_case(monkeypatch, detail)
    assert confirmed is False
    assert recorded == []


def test_runtime_topup_settled_outputs_confirm(monkeypatch):
    confirmed, recorded = _runtime_confirmation_case(
        monkeypatch,
        _settled_detail({TARGET: (100, 5_000_000), CHANGE: (400, 5_000_000)}),
    )
    assert confirmed is True
    assert recorded[0][1]["outcome"] == "CONFIRMED"


def test_runtime_topup_confirmation_records_exact_new_outputs(monkeypatch):
    """A fresh complete post-view clears the submitted latch with exact outputs."""

    identity = _identity()
    monkeypatch.setattr(
        coin_manager,
        "get_owned_coins_detailed",
        lambda _wid: _settled_detail({TARGET: (100, 7), CHANGE: (400, 7)}),
    )
    operation = {
        "operation_id": "coin-prep:" + "b" * 64,
        "source_coin_ids_json": json.dumps([SOURCE]),
        "target_contract_json": json.dumps(_prep_contract()["target_contract"]),
        "wallet_identity_json": json.dumps(identity),
        "prepared_evidence_json": json.dumps({"pre_view_coin_ids": [SOURCE]}),
        "effect_claim_token": "a" * 64,
        "effect_claim_generation": 1,
    }
    receipt = coin_manager._PreparedWalletEffectReceipt(
        result={"transaction_id": "0xtx"},
        operation=operation,
        dispatch_outcome="SUBMITTED",
    )
    recorded = []
    upserted = []
    designated = []
    observed = datetime(2026, 8, 22, 20, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        mutation_gate,
        "validate_wallet_identity",
        lambda *_a, **_k: {
            "allowed": True,
            "observed_at_utc": observed.isoformat(timespec="microseconds").replace(
                "+00:00", "Z"
            ),
        },
    )
    monkeypatch.setattr(
        coin_manager,
        "get_wallet_identity",
        lambda: {"success": True, "fingerprint": 736588221, "network_id": "mainnet"},
    )
    monkeypatch.setattr(
        coin_manager,
        "record_coin_prep_operation_outcome",
        lambda *args, **kwargs: recorded.append((args, kwargs)),
    )
    monkeypatch.setattr(
        database,
        "upsert_coin",
        lambda **kwargs: upserted.append(kwargs) or True,
    )
    monkeypatch.setattr(
        database,
        "set_coin_designation",
        lambda *args, **kwargs: designated.append((args, kwargs)) or True,
    )

    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    confirmed = manager._confirm_runtime_topup_prep(
        receipt,
        owned_map={"0x" + TARGET: 100, "0x" + CHANGE: 400},
    )

    assert confirmed is True
    args, kwargs = recorded[0]
    assert args == (operation["operation_id"],)
    assert kwargs["outcome"] == "CONFIRMED"
    evidence = kwargs["evidence_json"]
    assert evidence["source_coin_ids"] == [SOURCE]
    assert sorted(
        (item["coin_id"], item["amount_mojos"], item["purpose"])
        for item in evidence["expected_outputs"]
    ) == sorted(
        [
            (TARGET, 100, "replacement"),
            (CHANGE, 400, "top_up"),
        ]
    )
    assert evidence["authoritative_view"]["fresh"] is True
    assert evidence["authoritative_view"]["complete"] is True
    expected_expiry = observed + timedelta(seconds=identity["maximum_age_seconds"])
    assert evidence["authoritative_view"]["expires_at"] == expected_expiry.isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")
    assert upserted == [
        {
            "coin_id": CHANGE,
            "wallet_type": "cat",
            "amount_mojos": 400,
            "tier": "reserve",
            "designation": "reserve",
            "assigned_tier": "none",
            "purpose": "top_up",
        }
    ]
    assert designated == [((CHANGE, "reserve", "none"), {"purpose": "top_up"})]


def test_top_up_purpose_repairs_stale_tier_designation(monkeypatch):
    """Confirmed top-up capacity must remain reserve across later scans."""

    coin_id = "0x" + CHANGE
    record = {"coin_id": coin_id, "coin": {"amount": 3_094_659_619_179}}
    stale_row = {
        "coin_id": coin_id,
        "amount_mojos": 3_094_659_619_179,
        "status": "free",
        "designation": "tier_spare",
        "assigned_tier": "inner",
        "purpose": "top_up",
    }
    designated = []

    monkeypatch.setattr(database, "get_free_coins", lambda _wallet: [stale_row])
    monkeypatch.setattr(database, "get_locked_coins", lambda _wallet: [])
    monkeypatch.setattr(database, "get_tier_spare_counts", lambda _wallet: {})
    monkeypatch.setattr(
        database,
        "set_coin_designation",
        lambda *args, **kwargs: designated.append((args, kwargs)) or True,
    )

    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    inventory = manager._classify_coins_by_designation(
        [record],
        "xch",
        {
            "inner": 2_253_552_000_000,
            "mid": 1_877_904_000_000,
            "outer": 1_408_400_000_000,
            "extreme": 751_184_000_000,
            "fees": 1_000_000_000,
        },
    )

    assert inventory["reserve"] == [record]
    assert inventory["inner"] == []
    assert designated == [((coin_id, "reserve", "none"), {"purpose": "top_up"})]


def test_stop_request_ends_the_absorb_confirmation_wait(monkeypatch):
    """Live 2026-11-26: Stop waited out a 2-minute confirmation (topup_stop_zombie)."""

    output = "33" * 32
    reserve_amount = 1_000
    misfit_amount = 200
    fee_mojos = 1
    pre_owned = {SOURCE: reserve_amount, MISFIT: misfit_amount, TARGET: 50}
    post_owned = {TARGET: 50, output: reserve_amount + misfit_amount - fee_mojos}
    inventory = {
        "reserve": [{"coin_id": "0x" + SOURCE, "coin": {"amount": reserve_amount}}],
        "small": [{"coin_id": "0x" + MISFIT, "coin": {"amount": misfit_amount}}],
        "inner": [],
        "mid": [],
        "outer": [],
        "extreme": [],
    }
    captured = {}
    confirmations = []
    receipt = coin_manager._PreparedWalletEffectReceipt(
        result={
            "success": True,
            "transaction_id": "0xabsorbtx",
            "coin_spends": [{}, {}],
        },
        operation={"operation_id": "coin-prep:" + "c" * 64},
        dispatch_outcome="SUBMITTED",
    )

    def claimed_effect(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return receipt

    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    manager._recent_absorb_submissions = {}
    monkeypatch.setattr(coin_manager, "get_wallet_type", lambda: "sage")
    monkeypatch.setattr(
        coin_manager,
        "_get_free_coins_rpc",
        lambda _wallet_id: {
            "confirmed_records": inventory["reserve"] + inventory["small"]
        },
    )
    monkeypatch.setattr(coin_manager, "_run_claimed_wallet_effect", claimed_effect)
    monkeypatch.setattr(manager, "_get_coin_prep_headroom_multiplier", lambda *_: 1)
    monkeypatch.setattr(manager, "_tx_fee_mojos", lambda: fee_mojos)
    monkeypatch.setattr(
        manager, "_filter_out_protected_coin_ids", lambda coin_ids: coin_ids
    )
    monkeypatch.setattr(
        coin_manager, "get_coin_reconciliation_protected_ids", lambda _ids: []
    )
    owned_views = iter([pre_owned] + [post_owned] * 40)
    monkeypatch.setattr(
        manager,
        "_get_owned_coin_amount_map",
        lambda *_args, **_kwargs: next(owned_views),
    )
    monkeypatch.setattr(
        manager,
        "_confirm_runtime_topup_prep",
        lambda actual_receipt, *, owned_map: (
            confirmations.append((actual_receipt, owned_map)) and False
        ),
    )
    monkeypatch.setattr(manager, "_record_topup_pool_refund", lambda *_a, **_k: None)
    monkeypatch.setattr(coin_manager.time, "sleep", lambda *_a, **_k: None)

    manager._topup_stop_requested = True

    submitted = manager._absorb_misfits_to_reserve(
        "XCH",
        1,
        inventory,
        {
            "inner": 500,
            "mid": 250,
            "outer": 125,
            "extreme": 60,
        },
        is_cat=False,
    )

    assert submitted == coin_manager._TOPUP_PENDING
    assert len(confirmations) == 1


def test_runtime_absorb_journals_and_confirms_exact_combined_output(monkeypatch):
    """A submitted live reserve absorption must resolve its own safety latch."""

    output = "33" * 32
    reserve_amount = 1_000
    misfit_amount = 200
    fee_mojos = 1
    pre_owned = {SOURCE: reserve_amount, MISFIT: misfit_amount, TARGET: 50}
    post_owned = {TARGET: 50, output: reserve_amount + misfit_amount - fee_mojos}
    inventory = {
        "reserve": [{"coin_id": "0x" + SOURCE, "coin": {"amount": reserve_amount}}],
        "small": [{"coin_id": "0x" + MISFIT, "coin": {"amount": misfit_amount}}],
        "inner": [],
        "mid": [],
        "outer": [],
        "extreme": [],
    }
    captured = {}
    confirmations = []
    receipt = coin_manager._PreparedWalletEffectReceipt(
        result={
            "success": True,
            "transaction_id": "0xabsorbtx",
            "coin_spends": [{}, {}],
        },
        operation={"operation_id": "coin-prep:" + "c" * 64},
        dispatch_outcome="SUBMITTED",
    )

    def claimed_effect(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return receipt

    manager = coin_manager.CoinManager.__new__(coin_manager.CoinManager)
    manager._recent_absorb_submissions = {}
    monkeypatch.setattr(coin_manager, "get_wallet_type", lambda: "sage")
    monkeypatch.setattr(
        coin_manager,
        "_get_free_coins_rpc",
        lambda _wallet_id: {
            "confirmed_records": inventory["reserve"] + inventory["small"]
        },
    )
    monkeypatch.setattr(coin_manager, "_run_claimed_wallet_effect", claimed_effect)
    monkeypatch.setattr(manager, "_get_coin_prep_headroom_multiplier", lambda *_: 1)
    monkeypatch.setattr(manager, "_tx_fee_mojos", lambda: fee_mojos)
    monkeypatch.setattr(
        manager, "_filter_out_protected_coin_ids", lambda coin_ids: coin_ids
    )
    monkeypatch.setattr(
        coin_manager, "get_coin_reconciliation_protected_ids", lambda _ids: []
    )
    owned_views = iter([pre_owned, post_owned])
    monkeypatch.setattr(
        manager,
        "_get_owned_coin_amount_map",
        lambda *_args, **_kwargs: next(owned_views),
    )
    monkeypatch.setattr(
        manager,
        "_confirm_runtime_topup_prep",
        lambda actual_receipt, *, owned_map: (
            confirmations.append((actual_receipt, owned_map)) or True
        ),
    )
    monkeypatch.setattr(manager, "_record_topup_pool_refund", lambda *_a, **_k: None)
    monkeypatch.setattr(coin_manager.time, "sleep", lambda *_a, **_k: None)

    submitted = manager._absorb_misfits_to_reserve(
        "XCH",
        1,
        inventory,
        {
            "inner": 500,
            "mid": 250,
            "outer": 125,
            "extreme": 60,
        },
        is_cat=False,
    )

    assert submitted is True
    assert captured["args"][0] == "coin_manager.absorb_sage"
    assert captured["kwargs"]["source_coin_ids"] == [
        "0x" + SOURCE,
        "0x" + MISFIT,
    ]
    assert captured["kwargs"]["_prep_contract"] == {
        "operation_kind": "combine",
        "purpose": "top_up",
        "target_contract": {
            "wallet_type": "xch",
            "outputs": [
                {
                    "output_index": 0,
                    "amount_mojos": reserve_amount + misfit_amount - fee_mojos,
                    "purpose": "top_up",
                }
            ],
        },
        "pre_view_coin_ids": sorted(pre_owned),
    }
    assert confirmations == [(receipt, post_owned)]
