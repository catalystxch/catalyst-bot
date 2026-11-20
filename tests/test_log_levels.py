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
        super_log, "slog", lambda cat, msg, data=None, level="info": levels.append(level)
    )

    @super_log.timed("OFFER")
    def cancel():
        raise mutation_gate.MutationBlocked("UNRESOLVED_OPERATIONS", "wallet:cancel_offer")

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
