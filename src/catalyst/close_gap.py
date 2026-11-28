"""Close the Gap: state, progress and target maths.

A per-asset operator-started campaign that walks the inner thin-market quotes
from the outside book edges towards the trusted mid over a chosen duration.
This module is pure apart from persisting its state as a JSON setting through
``database``; pricing, the bot loop and the API build on it.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Optional, Tuple

import database
from super_log import slog

STATES = ("off", "running", "paused", "holding")
MIN_DURATION_SECONDS = 900
MAX_DURATION_SECONDS = 30 * 86400
# Longest gap one tick may credit (bot restarts and machine sleep are not progress).
MAX_TICK_GAP_SECONDS = 120

# Held around every read-compare-write of the persisted state (bot loop and
# API), so an operator's start/stop/resume is never overwritten by the loop.
STATE_LOCK = threading.Lock()

_HELD_REASONS = ("holding_last_trusted_price", "using_manual_reference_price")


@dataclass(frozen=True)
class CloseGapState:
    asset_id: str
    state: str = "off"
    duration_seconds: float = 0.0
    active_seconds: float = 0.0
    last_tick_at: Optional[float] = None
    last_fill: Optional[dict] = None
    last_priced: Optional[dict] = None  # {"buy": str|None, "sell": str|None}
    last_requote_at: Optional[dict] = None  # {"buy": float, "sell": float}
    rails: Optional[dict] = None  # {"buy": bool, "sell": bool}
    updated_at: float = 0.0
    # Highest recorded fill id already checked for inner-tier fills, so fills
    # recorded outside the cycle's fill detection still pause the campaign.
    fill_watermark: Optional[int] = None
    # Wall-clock time the campaign was last started or resumed. A fill that
    # happened on chain before this does not pause it.
    armed_at: Optional[float] = None

    def __post_init__(self):
        # Frozen dataclass: fill mutable defaults without sharing instances.
        if self.last_priced is None:
            object.__setattr__(self, "last_priced", {"buy": None, "sell": None})
        if self.last_requote_at is None:
            object.__setattr__(self, "last_requote_at", {"buy": 0.0, "sell": 0.0})
        if self.rails is None:
            object.__setattr__(self, "rails", {"buy": False, "sell": False})


def _key(asset_id: str) -> str:
    return f"close_gap_state:{asset_id}"


def _off(asset_id: str) -> CloseGapState:
    return CloseGapState(asset_id=asset_id)


def load_state(asset_id: str) -> CloseGapState:
    """Load persisted state; missing or unreadable means off.

    A persisted tick time is never trusted across a process start, so the
    loaded state always has ``last_tick_at=None`` and downtime is not counted.
    """
    try:
        raw = database.get_setting(_key(asset_id), None)
        if not raw:
            return _off(asset_id)
        data = json.loads(raw)
        state = data.get("state", "off")
        if state not in STATES:
            return _off(asset_id)
        last_priced = data.get("last_priced") or {}
        last_requote = data.get("last_requote_at") or {}
        rails = data.get("rails") or {}
        last_fill = data.get("last_fill")
        watermark = data.get("fill_watermark")
        armed = data.get("armed_at")
        return CloseGapState(
            asset_id=asset_id,
            state=state,
            duration_seconds=float(data.get("duration_seconds", 0.0)),
            active_seconds=float(data.get("active_seconds", 0.0)),
            last_tick_at=None,
            last_fill=last_fill if isinstance(last_fill, dict) else None,
            last_priced={
                "buy": last_priced.get("buy"),
                "sell": last_priced.get("sell"),
            },
            last_requote_at={
                "buy": float(last_requote.get("buy", 0.0)),
                "sell": float(last_requote.get("sell", 0.0)),
            },
            rails={"buy": bool(rails.get("buy")), "sell": bool(rails.get("sell"))},
            updated_at=float(data.get("updated_at", 0.0)),
            fill_watermark=(
                int(watermark)
                if isinstance(watermark, int) and not isinstance(watermark, bool)
                else None
            ),
            armed_at=(
                float(armed)
                if isinstance(armed, (int, float)) and not isinstance(armed, bool)
                else None
            ),
        )
    except Exception as exc:
        slog(
            "CLOSE_GAP",
            f"Could not read the Close the Gap state; treating it as off: {exc}",
            {"asset_id": asset_id},
            level="warning",
        )
        return _off(asset_id)


def save_state(state: CloseGapState) -> bool:
    try:
        payload = {
            "state": state.state,
            "duration_seconds": state.duration_seconds,
            "active_seconds": state.active_seconds,
            "last_fill": state.last_fill,
            "last_priced": state.last_priced,
            "last_requote_at": state.last_requote_at,
            "rails": state.rails,
            "updated_at": state.updated_at,
            "fill_watermark": state.fill_watermark,
            "armed_at": state.armed_at,
        }
        saved = bool(database.set_setting(_key(state.asset_id), json.dumps(payload)))
        if not saved:
            slog(
                "CLOSE_GAP",
                "Could not save the Close the Gap state",
                {"asset_id": state.asset_id, "state": state.state},
                level="warning",
            )
        return saved
    except Exception as exc:
        slog(
            "CLOSE_GAP",
            f"Could not save the Close the Gap state: {exc}",
            {"asset_id": state.asset_id, "state": state.state},
            level="warning",
        )
        return False


def start(
    asset_id: str,
    duration_seconds: float,
    *,
    now: float,
    previous: Optional[CloseGapState] = None,
    fill_watermark: Optional[int] = None,
) -> CloseGapState:
    """Start (or restart) from p=0.

    The prices the inner tier was last quoted at are carried over from
    ``previous`` so a restart at p=0 moves tightened offers back to the edge.
    """
    if not (MIN_DURATION_SECONDS <= duration_seconds <= MAX_DURATION_SECONDS):
        raise ValueError(
            f"duration_seconds must be >= {MIN_DURATION_SECONDS} "
            f"and <= {MAX_DURATION_SECONDS}"
        )
    carried = previous if previous is not None else _off(asset_id)
    return CloseGapState(
        asset_id=asset_id,
        state="running",
        duration_seconds=float(duration_seconds),
        active_seconds=0.0,
        last_tick_at=now,
        last_priced=dict(carried.last_priced),
        last_requote_at=dict(carried.last_requote_at),
        updated_at=now,
        fill_watermark=fill_watermark,
        armed_at=now,
    )


def resume(
    state: CloseGapState, *, now: float, fill_watermark: Optional[int] = None
) -> CloseGapState:
    """Paused to running. Fills seen while paused do not pause it again.

    ``fill_watermark`` is the highest fill id now recorded; None makes the
    bot loop take the current highest on its next refresh.
    """
    if state.state != "paused":
        return state
    return replace(
        state,
        state="running",
        last_tick_at=now,
        updated_at=now,
        fill_watermark=fill_watermark,
        armed_at=now,
    )


def stop(state: CloseGapState, *, now: float) -> CloseGapState:
    """Any state to off.

    ``last_priced`` is kept: while it differs from the normal edge the bot
    owes one inner-only requote back to the edge (see ``return_pending``).
    """
    return CloseGapState(
        asset_id=state.asset_id,
        last_priced=dict(state.last_priced),
        last_requote_at=dict(state.last_requote_at),
        updated_at=now,
    )


def return_pending(state: CloseGapState) -> bool:
    """Off, but an inner tier may still sit at a Close the Gap price."""
    return state.state == "off" and any(
        state.last_priced.get(side) is not None for side in ("buy", "sell")
    )


def with_cleared_priced(state: CloseGapState, side: str, at: float) -> CloseGapState:
    """This side's inner tier is back at the normal edge."""
    priced = dict(state.last_priced)
    priced[side] = None
    requoted = dict(state.last_requote_at)
    requoted[side] = at
    return replace(state, last_priced=priced, last_requote_at=requoted)


def with_fill_watermark(state: CloseGapState, watermark: int) -> CloseGapState:
    return replace(state, fill_watermark=int(watermark))


def progress(state: CloseGapState) -> Decimal:
    if state.duration_seconds <= 0:
        return Decimal(0)
    value = Decimal(str(state.active_seconds)) / Decimal(str(state.duration_seconds))
    return max(Decimal(0), min(Decimal(1), value))


def tick(
    state: CloseGapState, *, now: float, bot_running: bool, market_usable: bool
) -> CloseGapState:
    active = state.active_seconds
    if (
        state.state == "running"
        and bot_running
        and market_usable
        and state.last_tick_at is not None
    ):
        active += min(float(MAX_TICK_GAP_SECONDS), max(0.0, now - state.last_tick_at))
    new = replace(state, active_seconds=active, last_tick_at=now, updated_at=now)
    if new.state == "running" and progress(new) >= 1:
        new = replace(new, state="holding")
    return new


def _filled_at_epoch(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime, timezone

    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def fill_predates_campaign(state: CloseGapState, filled_at) -> bool:
    """True when a fill happened on chain before the campaign was armed.

    Live 2026-11-20: a sweep from 12 hours earlier, while the bot was
    stopped, was detected 16 s after Start and paused the new campaign.
    Unknown times count as current, so they still pause.
    """
    if state.armed_at is None:
        return False
    occurred = _filled_at_epoch(filled_at)
    return occurred is not None and occurred < state.armed_at


def record_inner_fill(
    state: CloseGapState, *, side: str, price: Decimal, at: float
) -> CloseGapState:
    if state.state not in ("running", "holding"):
        return state
    return replace(
        state,
        state="paused",
        last_fill={"side": side, "price": str(price), "at": at},
        updated_at=at,
    )


def market_usable(confidence) -> bool:
    if confidence is None or not getattr(confidence, "data_valid", False):
        return False
    codes = tuple(getattr(confidence, "reason_codes", ()) or ())
    return not any(code in codes for code in _HELD_REASONS)


def inner_targets(
    *,
    bid_edge: Decimal,
    ask_edge: Decimal,
    trusted_bid: Decimal,
    trusted_ask: Decimal,
    p: Decimal,
    min_spread_bps: Decimal,
    hard_min: Decimal,
    hard_max: Decimal,
    hold_buy: Optional[Decimal] = None,
    hold_sell: Optional[Decimal] = None,
) -> Tuple[Decimal, Decimal, dict]:
    """Inner-tier target prices at progress ``p``.

    A step that would cross (buy >= sell) is refused: the targets hold at
    ``hold_buy``/``hold_sell`` (the prices last quoted) when given and still
    valid, otherwise at the edges.
    """
    floor = min_spread_bps / Decimal(10000)
    mid = (trusted_bid + trusted_ask) / 2
    buy = bid_edge + (mid * (1 - floor / 2) - bid_edge) * p
    sell = ask_edge - (ask_edge - mid * (1 + floor / 2)) * p
    # Never move away from the market: stay inside the outside edges.
    buy = max(buy, bid_edge)
    sell = min(sell, ask_edge)

    def _rail(b: Decimal, a: Decimal):
        rb = ra = False
        if hard_max > 0 and b > hard_max:
            b, rb = hard_max, True
        if hard_min > 0 and a < hard_min:
            a, ra = hard_min, True
        return b, a, rb, ra

    buy, sell, railed_buy, railed_sell = _rail(buy, sell)
    if buy >= sell and hold_buy is not None and hold_sell is not None:
        # Refuse the step; hold where the inner tier was last quoted, still
        # inside the edges and honouring the hard limits.
        buy, sell, railed_buy, railed_sell = _rail(
            max(Decimal(str(hold_buy)), bid_edge),
            min(Decimal(str(hold_sell)), ask_edge),
        )
    if buy >= sell:
        # Nothing valid to hold: hold at the edges, honouring the hard limits.
        buy, sell, railed_buy, railed_sell = _rail(bid_edge, ask_edge)
    return buy, sell, {"buy": railed_buy, "sell": railed_sell}


def limit_risky_step(
    buy: Decimal,
    sell: Decimal,
    *,
    last_buy: Optional[Decimal],
    last_sell: Optional[Decimal],
    max_step_bps: Decimal,
) -> Tuple[Decimal, Decimal, list]:
    """Cap how far one update moves a target toward giving value away.

    Live 2026-11-23 23:13: a bad market reading moved the sell target 30%
    down in one update. A sell may fall, and a buy may rise, at most
    ``max_step_bps`` from where that side was last quoted; moves the other
    way (safer prices) are never limited. Limiting only widens the spread,
    so it cannot make buy cross sell.
    """
    step = Decimal(str(max_step_bps)) / Decimal(10000)
    limited = []
    if last_sell is not None and Decimal(str(last_sell)) > 0:
        floor = Decimal(str(last_sell)) * (1 - step)
        if sell < floor:
            sell = floor
            limited.append("sell")
    if last_buy is not None and Decimal(str(last_buy)) > 0:
        ceiling = Decimal(str(last_buy)) * (1 + step)
        if buy > ceiling:
            buy = ceiling
            limited.append("buy")
    return buy, sell, limited


def with_rails(state: CloseGapState, rails: dict) -> CloseGapState:
    return replace(
        state, rails={"buy": bool(rails.get("buy")), "sell": bool(rails.get("sell"))}
    )


def with_priced(
    state: CloseGapState, side: str, price: Decimal, at: float
) -> CloseGapState:
    priced = dict(state.last_priced)
    priced[side] = str(price)
    requoted = dict(state.last_requote_at)
    requoted[side] = at
    return replace(state, last_priced=priced, last_requote_at=requoted)
