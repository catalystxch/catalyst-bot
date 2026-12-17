"""Single Sage cancels: CATalyst picks the fee coin and pays for real cost.

Sage 0.14 accepts ``coin_ids`` and ``fee_per_cost`` on ``cancel_offer``; 0.13
ignores both.  Off unless SAGE_PRICED_SINGLE_CANCELS is set.
"""

from types import SimpleNamespace

import pytest

import offer_manager
import super_log
import wallet
import wallet_sage
from cancel_outcomes import CANCEL_SUBMITTED_UNCONFIRMED
from offer_manager import OfferManager

TRADE = "a" * 64
FEE_COIN = "b" * 64
OPTIONS = {"fee_coin_id": "0x" + FEE_COIN, "fee_per_cost": 6}


def _built(fee):
    return {
        "summary": {"fee": fee, "inputs": [{}, {}]},
        "coin_spends": [{"coin": {}}],
    }


@pytest.fixture
def sage(monkeypatch):
    calls = []
    replies = []

    def post(endpoint, payload, **_kwargs):
        assert endpoint == "cancel_offer"
        calls.append(payload)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def submit(result, *_args, **_kwargs):
        calls.append(("submitted", result["summary"]["fee"]))
        return {"success": True, "transaction_id": "e" * 64}

    monkeypatch.setattr(wallet_sage, "_require_signing_capability", lambda: True)
    monkeypatch.setattr(wallet_sage, "_sage_post", post)
    monkeypatch.setattr(wallet_sage, "_submit_coin_spends_if_needed", submit)
    return SimpleNamespace(calls=calls, replies=replies)


def test_options_are_sent_and_the_raised_fee_is_accepted(sage):
    sage.replies.append(_built("300000000"))
    result = wallet_sage.cancel_offer(TRADE, fee_mojos=1000, **OPTIONS)
    assert result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert sage.calls == [
        {
            "offer_id": TRADE,
            "fee": "1000",
            "auto_submit": False,
            "coin_ids": [FEE_COIN],
            "fee_per_cost": 6,
        },
        ("submitted", "300000000"),
    ]


def test_payload_is_unchanged_without_options(sage):
    sage.replies.append(_built("1000"))
    wallet_sage.cancel_offer(TRADE, fee_mojos=1000)
    assert sage.calls[0] == {"offer_id": TRADE, "fee": "1000", "auto_submit": False}


@pytest.mark.parametrize(
    "first",
    [
        wallet_sage.SageHTTPError(error_code="SAGE_HTTP_ERROR", status=400),
        _built("99000000000"),  # far above the cost of two inputs
        {"summary": {}, "coin_spends": [{"coin": {}}]},
    ],
)
def test_a_refused_or_implausible_build_falls_back_to_a_plain_cancel(
    sage, first, monkeypatch
):
    """Building has no wallet effect, so a plain rebuild is always safe."""
    logged = []
    monkeypatch.setattr(
        super_log, "slog", lambda *args, **kwargs: logged.append((args, kwargs))
    )
    sage.replies.extend([first, _built("1000")])
    result = wallet_sage.cancel_offer(TRADE, fee_mojos=1000, **OPTIONS)
    assert result["outcome"] == CANCEL_SUBMITTED_UNCONFIRMED
    assert sage.calls[1] == {"offer_id": TRADE, "fee": "1000", "auto_submit": False}
    assert sage.calls[2:] == [("submitted", "1000")]
    assert [(args[0], kwargs["level"]) for args, kwargs in logged] == [
        ("WALLET", "warn")
    ]


def _manager(monkeypatch, *, enabled=True, kind="sage", fee=1000, coin=FEE_COIN):
    asked = []
    manager = OfferManager()
    manager._fee_pool = SimpleNamespace(
        reserve=lambda minimum_amount_mojos: asked.append(minimum_amount_mojos) or coin
    )
    monkeypatch.setattr(
        offer_manager.cfg, "SAGE_PRICED_SINGLE_CANCELS", enabled, raising=False
    )
    monkeypatch.setattr(offer_manager, "get_wallet_type", lambda: kind)
    monkeypatch.setattr(
        offer_manager, "get_effective_transaction_fee_mojos", lambda: fee
    )
    return manager, asked


def test_manager_picks_a_coin_that_covers_the_cost(monkeypatch):
    manager, asked = _manager(monkeypatch)
    assert manager._single_cancel_fee_options() == {
        "fee_coin_id": FEE_COIN,
        "fee_per_cost": 6,
    }
    assert asked == [82_000_000 * 6]


def test_manager_still_prices_by_cost_without_a_big_enough_coin(monkeypatch):
    manager, _asked = _manager(monkeypatch, coin=None)
    assert manager._single_cancel_fee_options() == {"fee_per_cost": 6}


@pytest.mark.parametrize("change", [{"enabled": False}, {"kind": "chia"}, {"fee": 0}])
def test_manager_leaves_cancels_alone(monkeypatch, change):
    manager, asked = _manager(monkeypatch, **change)
    assert manager._single_cancel_fee_options() == {}
    assert asked == []


def test_option_is_off_by_default(monkeypatch):
    from config import Config

    monkeypatch.delenv("SAGE_PRICED_SINGLE_CANCELS", raising=False)
    assert Config().SAGE_PRICED_SINGLE_CANCELS is False


def test_facade_passes_the_options_to_the_adapter(monkeypatch):
    seen = {}

    def run(*_args, **kwargs):
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(wallet, "_run_offer_operation_continuation", run)
    bound = dict(
        _cancel_continuation=object(),
        _cancel_operation_id="cancel:x",
        _cancel_intent_id="i",
    )
    wallet.cancel_offer(TRADE, fee_coin_id=FEE_COIN, fee_per_cost=6, **bound)
    assert seen["callback_kwargs"] == {"fee_coin_id": FEE_COIN, "fee_per_cost": 6}
    wallet.cancel_offer(TRADE, **bound)
    assert seen["callback_kwargs"] == {}
