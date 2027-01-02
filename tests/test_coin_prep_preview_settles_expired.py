"""A fee preview must not stay blocked by offers that expired while stopped.

Live 2027-01-01: 100 offers expired while the bot was stopped. Coin Prep only
settled them after a fee was approved, but the preview counted their coins as
locked and refused with FEE_PREP_PRINCIPAL_UNFUNDED, so no fee could be
approved and Coin Prep could never start.
"""

from types import SimpleNamespace

import pytest

import api_server
import blueprints.coin_prep as coin_prep
import coin_prep_fee_approval

UNFUNDED = {
    "available": False,
    "reason": "FEE_PREP_PRINCIPAL_UNFUNDED",
    "dispatch_authorized": False,
}
READY = {"available": True, "preview_id": "a" * 64, "dispatch_authorized": False}
LIVE = {"trade_id": "live", "side": "buy"}
EXPIRED = {"trade_id": "expired", "side": "sell"}


class _Bot:
    def __init__(self, stopped=True):
        self.stopped = stopped

    def is_running(self):
        return not self.stopped

    def is_stopped(self):
        return self.stopped


@pytest.fixture
def stage(monkeypatch):
    state = SimpleNamespace(
        previews=[dict(UNFUNDED), dict(READY)],
        calls=0,
        settled=[],
        applied=1,
        open=[dict(LIVE), dict(EXPIRED)],
        events=[],
    )

    def preview(_options):
        result = state.previews[min(state.calls, len(state.previews) - 1)]
        state.calls += 1
        if isinstance(result, Exception):
            raise result
        return dict(result)

    def open_offers(*_args, include_elapsed=True, **_kwargs):
        return [
            row for row in state.open if include_elapsed or row["trade_id"] == "live"
        ]

    def settle(rows=None):
        state.settled.append([row["trade_id"] for row in rows])
        return {
            "examined": len(rows),
            "terminal_applied": state.applied,
            "pending": 0,
            "errors": 0,
        }

    monkeypatch.setattr(coin_prep_fee_approval, "preview_coin_prep_fees", preview)
    monkeypatch.setattr(coin_prep, "get_open_offers", open_offers)
    monkeypatch.setattr(
        coin_prep, "_reconcile_authoritative_open_offers_before_prep", settle
    )
    monkeypatch.setattr(coin_prep, "_coin_prep_is_active", lambda _bot: False)
    monkeypatch.setattr(
        coin_prep, "log_event", lambda *args, **_kwargs: state.events.append(args)
    )
    monkeypatch.setattr(api_server, "bot", _Bot())
    monkeypatch.setattr(api_server, "_ensure_mutation_runtime", lambda: None)
    monkeypatch.setattr(api_server, "_is_rate_limited", lambda _path: False)
    monkeypatch.setattr(api_server.mutation_gate, "enter_mutation", lambda _op: "p")
    monkeypatch.setattr(api_server.mutation_gate, "exit_mutation", lambda _p: True)

    def request():
        return (
            api_server.app.test_client()
            .post(
                "/api/coin-prep/fee-preview",
                json={},
                headers={"X-Bot-Local-Token": api_server._LOCAL_API_TOKEN},
            )
            .get_json()
        )

    state.request = request
    return state


def test_unfunded_preview_settles_expired_offers_then_prices_again(stage):
    result = stage.request()
    assert result["success"] is True
    assert stage.settled == [["expired"]]
    assert stage.calls == 2


def test_funded_preview_settles_nothing(stage):
    stage.previews = [dict(READY)]
    assert stage.request()["success"] is True
    assert stage.settled == []
    assert stage.calls == 1


def test_running_bot_keeps_settling_its_own_offers(stage, monkeypatch):
    monkeypatch.setattr(api_server, "bot", _Bot(stopped=False))
    assert stage.request()["reason"] == "FEE_PREP_PRINCIPAL_UNFUNDED"
    assert stage.settled == []


def test_active_coin_prep_is_left_alone(stage, monkeypatch):
    monkeypatch.setattr(coin_prep, "_coin_prep_is_active", lambda _bot: True)
    assert stage.request()["reason"] == "FEE_PREP_PRINCIPAL_UNFUNDED"
    assert stage.settled == []


def test_live_offers_alone_are_not_examined(stage):
    stage.open = [dict(LIVE)]
    assert stage.request()["reason"] == "FEE_PREP_PRINCIPAL_UNFUNDED"
    assert stage.settled == []
    assert stage.calls == 1


def test_nothing_proven_keeps_the_refusal_without_pricing_again(stage):
    stage.applied = 0
    assert stage.request()["reason"] == "FEE_PREP_PRINCIPAL_UNFUNDED"
    assert stage.calls == 1


def test_refusal_reason_is_logged(stage):
    stage.open = []
    stage.request()
    assert any(
        event[1] == "coin_prep_fee_preview_refused"
        and "FEE_PREP_PRINCIPAL_UNFUNDED" in event[2]
        for event in stage.events
    )


def test_settlement_examines_only_the_offers_it_is_given(monkeypatch):
    seen = []
    monkeypatch.setattr(
        coin_prep,
        "get_open_offers",
        lambda **_k: pytest.fail("must use the given rows"),
    )
    monkeypatch.setattr(
        coin_prep, "get_offer_intent_by_trade_id", lambda tid: seen.append(tid)
    )
    monkeypatch.setattr(coin_prep, "log_event", lambda *_a, **_k: None)
    summary = coin_prep._reconcile_authoritative_open_offers_before_prep([EXPIRED])
    assert seen == ["expired"]
    assert summary["examined"] == 1 and summary["pending"] == 1
