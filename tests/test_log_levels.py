"""Warnings are for real problems an operator can act on (live 2026-11-20:
routine waits filled the log with warnings and errors)."""

from __future__ import annotations

import bot_loop
import super_log


def _capture(monkeypatch, module):
    seen = []
    monkeypatch.setattr(
        module, "log_event", lambda level, event, *a, **k: seen.append((level, event))
    )
    return seen


def test_one_stalled_requote_is_info_but_a_long_run_warns(monkeypatch):
    seen = _capture(monkeypatch, bot_loop)
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop._requote_failure_backoff_until = {}
    loop._force_requote = {}
    clock = [1000.0]
    monkeypatch.setattr(bot_loop.time, "time", lambda: clock[0])

    for _ in range(9):
        loop._set_requote_failure_backoff("sell", "forced_requote_no_progress")
        clock[0] += 112
    assert ("warning", "requote_stalled") not in seen
    assert all(level == "info" for level, _ in seen)

    loop._set_requote_failure_backoff("sell", "forced_requote_no_progress")
    assert seen.count(("warning", "requote_stalled")) == 1


def test_a_gap_between_stalls_starts_a_new_run(monkeypatch):
    seen = _capture(monkeypatch, bot_loop)
    loop = bot_loop.BotLoop.__new__(bot_loop.BotLoop)
    loop._requote_failure_backoff_until = {}
    loop._force_requote = {}
    clock = [1000.0]
    monkeypatch.setattr(bot_loop.time, "time", lambda: clock[0])

    for _ in range(12):
        loop._set_requote_failure_backoff("buy", "x")
        clock[0] += 3600  # requotes succeeded in between
    assert ("warning", "requote_stalled") not in seen


def test_safety_gate_refusal_is_not_logged_as_an_error(monkeypatch):
    import mutation_gate

    levels = []
    monkeypatch.setattr(
        super_log,
        "slog",
        lambda cat, msg, data=None, level="info": levels.append(level),
    )

    @super_log.timed("OFFER")
    def cancel():
        raise mutation_gate.MutationBlocked(
            "UNRESOLVED_OPERATIONS", "wallet:cancel_offer"
        )

    try:
        cancel()
    except mutation_gate.MutationBlocked:
        pass
    assert "error" not in levels

    @super_log.timed("OFFER")
    def broken():
        raise RuntimeError("boom")

    try:
        broken()
    except RuntimeError:
        pass
    assert levels[-1] == "error"


def test_hooked_methods_log_gate_refusals_and_slow_calls_as_info(monkeypatch):
    import mutation_gate
    import super_log_hooks

    levels = []
    monkeypatch.setattr(
        super_log_hooks,
        "slog",
        lambda cat, msg, data=None, level="info": levels.append((level, msg)),
    )

    class Target:
        def cancel(self):
            raise mutation_gate.MutationBlocked("UNRESOLVED_OPERATIONS", "wallet:x")

        def slow(self):
            return 1

    super_log_hooks._wrap_method(Target, "cancel", "OFFER")
    super_log_hooks._wrap_method(Target, "slow", "OFFER", slow_ms=-1)
    try:
        Target().cancel()
    except mutation_gate.MutationBlocked:
        pass
    Target().slow()
    assert not any(level in ("error", "warn", "warning") for level, _ in levels)


def test_gate_refusal_reaching_the_loop_is_not_a_loop_error():
    import inspect

    source = inspect.getsource(bot_loop.BotLoop._run_loop)
    gate = source.index("except mutation_gate.MutationBlocked")
    assert gate < source.index('"loop_error"')
    assert '"cycle_deferred_by_safety_gate"' in source[gate : gate + 400]


def test_gate_refused_offer_creation_is_not_an_error():
    import inspect

    import offer_manager

    source = inspect.getsource(offer_manager)
    start = source.index('"offer_create_failed", fail_msg')
    block = source[start - 900 : start]
    assert 'if error_msg == "Offer creation authority denied"' in block
    assert '"info"' in block


def _requote_warnings(requote, spread):
    from decimal import Decimal

    from config import cfg

    old = (cfg.REQUOTE_BPS, cfg.SPREAD_BPS)
    try:
        cfg.REQUOTE_BPS, cfg.SPREAD_BPS = Decimal(requote), Decimal(spread)
        return [w for w in cfg.validate()["warnings"] if w.startswith("REQUOTE_BPS")]
    finally:
        cfg.REQUOTE_BPS, cfg.SPREAD_BPS = old


def test_wide_requote_inside_a_wider_spread_does_not_warn():
    # Smart Settings derives ~4920 from an ~8940 bps thin-market spread.
    assert _requote_warnings("4920", "8940") == []


def test_requote_wider_than_the_spread_still_warns():
    assert _requote_warnings("4920", "800")


def _unproven_bot():
    from bot_loop import BotLoop

    return BotLoop.__new__(BotLoop)


def test_missing_offer_is_noted_once_not_every_cycle(monkeypatch):
    import bot_loop

    events = []
    monkeypatch.setattr(
        bot_loop, "log_event", lambda lvl, ev, msg, **k: events.append((lvl, ev))
    )
    bot = _unproven_bot()
    for age in (120, 150, 180, 210):
        bot._note_db_only_offer_unproven("buy", "aa" * 32, age, 90.0)
    assert events == [("info", "db_only_offer_unproven")]


def test_missing_offer_warns_once_after_thirty_minutes(monkeypatch):
    import bot_loop

    events = []
    monkeypatch.setattr(
        bot_loop, "log_event", lambda lvl, ev, msg, **k: events.append(lvl)
    )
    bot = _unproven_bot()
    for age in (120, 1900, 1930, 5000):
        bot._note_db_only_offer_unproven("buy", "bb" * 32, age, 90.0)
    assert events == ["info", "warning"]


def test_old_offer_does_not_warn_just_because_it_is_old(monkeypatch):
    # Live 30 Dec: every trade on an offer over 30 minutes old warned at once.
    import bot_loop

    events = []
    monkeypatch.setattr(
        bot_loop, "log_event", lambda lvl, ev, msg, **k: events.append((lvl, msg))
    )
    bot = _unproven_bot()
    bot._note_db_only_offer_unproven("buy", "dd" * 32, 5627, 90.0)
    bot._note_db_only_offer_unproven("buy", "dd" * 32, 5627 + 1700, 90.0)
    assert [lvl for lvl, _ in events] == ["info"]

    bot._note_db_only_offer_unproven("buy", "dd" * 32, 5627 + 1800, 90.0)
    assert [lvl for lvl, _ in events] == ["info", "warning"]
    assert "missing for 1800s" in events[1][1]


def test_missing_offer_with_cancel_in_flight_never_warns(monkeypatch):
    import bot_loop

    events = []
    monkeypatch.setattr(
        bot_loop, "log_event", lambda lvl, ev, msg, **k: events.append(lvl)
    )
    bot = _unproven_bot()
    for age in (120, 4000):
        bot._note_db_only_offer_unproven(
            "buy", "cc" * 32, age, 90.0, cancel_in_flight=True
        )
    assert events == ["info"]
