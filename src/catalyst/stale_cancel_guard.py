"""Spot a submitted cancel that the chain confirmed but Sage never recorded.

Live 2026-12-10 14:42-15:13: a 13-offer bulk cancel confirmed on-chain in one
block, but Sage (reporting itself fully synced) kept 8 of the spent offer
coins as unspent.  The bot only settles a cancel on exact wallet proof, so it
paused every cycle for 30 minutes with nothing more than "waiting for an
unfinished wallet action".  A Sage resync fixed it.

This module never proves or settles anything: wallet proof stays the only
authority.  It only answers "has the chain already confirmed every coin these
stuck cancels spend?" so the bot can tell the user Sage is out of sync.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Callable, Optional

# How long a submitted cancel may wait for wallet proof before the chain is
# consulted.  Healthy cancels settle within a few blocks (about 1-5 minutes).
STALE_AFTER_SECONDS = 300
# A cancel still unproven after this long is worth telling the user about.
OVERDUE_AFTER_SECONDS = 1200
# Minimum spacing between full-node checks while the stall persists.
CHECK_INTERVAL_SECONDS = 120
# Bound the full-node lookups per check (a bulk cancel holds up to ~176 coins).
MAX_COINS_PER_CHECK = 200


def _timestamp(value: Any) -> Optional[float]:
    if type(value) is not str or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _coin_id(value: Any) -> Optional[str]:
    if type(value) is not str:
        return None
    text = value.strip().lower().removeprefix("0x")
    if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
        return None
    return "0x" + text


def longest_cancel_wait_seconds(blockers: Any, *, now: float) -> int:
    """How long the oldest submitted cancel has waited for proof (0 if none)."""

    waits = [
        now - submitted
        for row in (blockers if type(blockers) is list else [])
        if type(row) is dict
        and row.get("outcome") == "CANCEL_SUBMITTED_UNCONFIRMED"
        and (submitted := _timestamp(row.get("created_at"))) is not None
    ]
    return int(max(waits, default=0))


def chain_confirmed_stale_cancel(
    blockers: Any,
    *,
    get_intent: Callable[[str], Any],
    coin_lookup: Callable[[str], Any],
    now: float,
) -> Optional[dict]:
    """Return a finding when every stuck cancel's coins are spent on-chain.

    ``None`` means "nothing to report": no blockers, a blocker that is not a
    submitted cancel, a cancel still inside its normal confirmation window,
    any coin the full node cannot answer for, or any coin still unspent.
    """

    if type(blockers) is not list or not blockers:
        return None
    oldest = None
    coin_ids: list[str] = []
    for row in blockers:
        if type(row) is not dict:
            return None
        if row.get("outcome") != "CANCEL_SUBMITTED_UNCONFIRMED":
            return None
        submitted = _timestamp(row.get("created_at"))
        if submitted is None:
            return None
        oldest = submitted if oldest is None else min(oldest, submitted)
        intent = get_intent(row.get("intent_id"))
        if type(intent) is not dict:
            return None
        try:
            selected = json.loads(intent.get("selected_coin_ids_json") or "[]")
        except (TypeError, ValueError):
            return None
        if type(selected) is not list or not selected:
            return None
        for value in selected:
            coin_id = _coin_id(value)
            if coin_id is None:
                return None
            if coin_id not in coin_ids:
                coin_ids.append(coin_id)
    if oldest is None or now - oldest < STALE_AFTER_SECONDS:
        return None
    if len(coin_ids) > MAX_COINS_PER_CHECK:
        return None
    heights = set()
    for coin_id in coin_ids:
        record = coin_lookup(coin_id)
        if type(record) is not dict:
            return None
        try:
            spent_height = int(record.get("spent_block_index") or 0)
        except (TypeError, ValueError):
            return None
        if spent_height <= 0:
            return None
        heights.add(spent_height)
    return {
        "operation_count": len(blockers),
        "coin_count": len(coin_ids),
        "spent_heights": sorted(heights),
        "waiting_seconds": int(now - oldest),
    }
