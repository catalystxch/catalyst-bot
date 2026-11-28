"""Close the Gap routes: start, resume, stop and read the campaign state.

The campaign itself lives in ``close_gap`` (persisted per asset) and is driven
by the bot loop; these routes only change the operator-facing state. Every
read-modify-write holds ``close_gap.STATE_LOCK`` so an API call is never lost
to a concurrent bot-loop save.
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Optional

from flask import Blueprint, jsonify, request

import api_server
import close_gap
import database
import ladder_sizing
from config import cfg
from super_log import slog

bp = Blueprint("close_gap", __name__)


def _asset_id() -> str:
    return str(cfg.CAT_ASSET_ID or "").strip().lower()


def _state_dict(state) -> dict:
    return {
        "state": state.state,
        "duration_seconds": state.duration_seconds,
        "active_seconds": state.active_seconds,
        "last_fill": state.last_fill,
        "last_priced": dict(state.last_priced),
        "rails": dict(state.rails),
        "updated_at": state.updated_at,
    }


def _refuse(reason: str, status: int = 200):
    return jsonify({"success": False, "reason": reason}), status


def _internal_error(exc: Exception):
    """Log the failure locally; never send exception text to the client."""
    slog(
        "CLOSE_GAP",
        f"Close the Gap request failed: {type(exc).__name__}",
        {"error": str(exc)},
        level="error",
    )
    return jsonify({"success": False, "reason": "ERROR"}), 500


def _audit(action: str, state) -> None:
    slog(
        "CLOSE_GAP",
        f"Close the Gap {action}: state={state.state}, "
        f"duration_seconds={state.duration_seconds}",
        {
            "action": action,
            "state": state.state,
            "duration_seconds": state.duration_seconds,
            "active_seconds": state.active_seconds,
        },
    )


def _max_fill_id() -> Optional[int]:
    """Highest recorded fill id now, or None (the bot loop then reads it)."""
    try:
        return int(database.get_max_fill_id(_asset_id()))
    except Exception as exc:
        slog(
            "CLOSE_GAP",
            f"Could not read the latest fill id: {exc}",
            level="warning",
        )
        return None


def _live_inner_prices():
    """Best open inner-tier offer per side: highest buy, lowest sell."""
    best = {"buy": None, "sell": None}
    try:
        rows = database.get_open_offers(cat_asset_id=cfg.CAT_ASSET_ID) or []
    except Exception as exc:
        slog(
            "CLOSE_GAP",
            f"Could not read open offers for the Close the Gap state: {exc}",
            level="warning",
        )
        return best
    for row in rows:
        if str(row.get("tier") or "").lower() != "inner":
            continue
        side = str(row.get("side") or "").lower()
        if side not in best:
            continue
        try:
            price = Decimal(str(row.get("price_xch")))
        except Exception:
            continue
        if not price.is_finite() or price <= 0:
            continue
        current = best[side]
        if (
            current is None
            or (side == "buy" and price > current)
            or (side == "sell" and price < current)
        ):
            best[side] = price
    return best


def _price_str(value) -> Optional[str]:
    if value is None:
        return None
    try:
        return format(Decimal(str(value)).normalize(), "f")
    except Exception:
        return None


@bp.route("/api/close-gap/start", methods=["POST"])
def api_close_gap_start():
    try:
        bot = api_server.bot
        if bot is None or not getattr(bot, "_running", False):
            return _refuse("BOT_NOT_RUNNING")
        if not _asset_id():
            return _refuse("NO_ASSET")
        if not cfg.THIN_MARKET_MODE:
            return _refuse("THIN_MARKET_MODE_OFF")
        if not cfg.AUTO_REQUOTE:
            return _refuse("AUTO_REQUOTE_OFF")
        if not close_gap.market_usable(getattr(bot, "_market_confidence_result", None)):
            return _refuse("MARKET_NOT_USABLE")

        body = request.get_json(silent=True)
        raw = body.get("duration_seconds") if isinstance(body, dict) else None
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            return _refuse("INVALID_DURATION")
        asset = _asset_id()
        try:
            duration = float(raw)
        except ValueError:
            return _refuse("INVALID_DURATION")
        if not (
            close_gap.MIN_DURATION_SECONDS <= duration <= close_gap.MAX_DURATION_SECONDS
        ):
            return _refuse("INVALID_DURATION")
        watermark = _max_fill_id()
        with close_gap.STATE_LOCK:
            # A restart keeps where the inner tier was last quoted, so the bot
            # moves tightened offers back to the edge at p=0.
            new_state = close_gap.start(
                asset,
                duration,
                now=time.time(),
                previous=close_gap.load_state(asset),
                fill_watermark=watermark,
            )
            if not close_gap.save_state(new_state):
                return _refuse("SAVE_FAILED", 500)
        state = new_state
        _audit("start", state)
        return jsonify({"success": True, "state": _state_dict(state)})
    except Exception as exc:
        return _internal_error(exc)


@bp.route("/api/close-gap/resume", methods=["POST"])
def api_close_gap_resume():
    try:
        watermark = _max_fill_id()
        with close_gap.STATE_LOCK:
            state = close_gap.load_state(_asset_id())
            if state.state != "paused":
                return _refuse("NOT_PAUSED")
            # Fills already recorded while paused do not pause it again.
            state = close_gap.resume(state, now=time.time(), fill_watermark=watermark)
            if not close_gap.save_state(state):
                return _refuse("SAVE_FAILED", 500)
        _audit("resume", state)
        return jsonify({"success": True, "state": _state_dict(state)})
    except Exception as exc:
        return _internal_error(exc)


@bp.route("/api/close-gap/stop", methods=["POST"])
def api_close_gap_stop():
    try:
        with close_gap.STATE_LOCK:
            state = close_gap.stop(close_gap.load_state(_asset_id()), now=time.time())
            if not close_gap.save_state(state):
                return _refuse("SAVE_FAILED", 500)
        _audit("stop", state)
        return jsonify({"success": True, "state": _state_dict(state)})
    except Exception as exc:
        return _internal_error(exc)


@bp.route("/api/close-gap/state")
def api_close_gap_state():
    try:
        bot = api_server.bot
        state = close_gap.load_state(_asset_id())

        edges = {}
        if bot is not None:
            om = getattr(bot, "offer_manager", None)
            edges = getattr(om, "_close_gap_inner_edges", None) or {}
        # inner_buy/inner_sell are the live book; target_* what Close the Gap
        # is steering the inner tier to.
        live = _live_inner_prices()
        inner_buy = live["buy"]
        inner_sell = live["sell"]

        meet_point = None
        conf = getattr(bot, "_market_confidence_result", None) if bot else None
        bid = getattr(conf, "trusted_bid", None)
        ask = getattr(conf, "trusted_ask", None)
        if bid is not None and ask is not None:
            meet_point = (Decimal(str(bid)) + Decimal(str(ask))) / 2

        spread_pct = None
        if (
            inner_buy is not None
            and inner_sell is not None
            and meet_point is not None
            and meet_point > 0
        ):
            spread_pct = (
                (Decimal(str(inner_sell)) - Decimal(str(inner_buy))) / meet_point * 100
            )

        start_spread = None
        if bid is not None and ask is not None and meet_point and meet_point > 0:
            edges_now = ladder_sizing.thin_market_edges(
                trusted_bid=bid,
                trusted_ask=ask,
                step_bps=cfg.THIN_MARKET_EDGE_STEP_BPS,
            )
            if edges_now is not None:
                start_spread = (edges_now[1] - edges_now[0]) / meet_point * 100

        reason = None
        if bot is None or not getattr(bot, "_running", False):
            reason = "BOT_NOT_RUNNING"
        elif not cfg.THIN_MARKET_MODE:
            reason = "THIN_MARKET_MODE_OFF"
        available = reason is None

        def _rail(value):
            return str(value) if value is not None and Decimal(str(value)) > 0 else None

        return jsonify(
            {
                "success": True,
                "state": _state_dict(state),
                "progress": str(close_gap.progress(state)),
                "seconds_left": max(0, state.duration_seconds - state.active_seconds),
                "inner_buy": _price_str(inner_buy),
                "inner_sell": _price_str(inner_sell),
                "target_buy": _price_str(edges.get("buy")),
                "target_sell": _price_str(edges.get("sell")),
                "inner_spread_pct": _price_str(spread_pct),
                "meet_point": _price_str(meet_point),
                "rails": dict(state.rails),
                "last_fill": state.last_fill,
                "available": available,
                "reason": reason,
                "start_spread_pct": _price_str(start_spread),
                "target_spread_pct": str(
                    Decimal(str(cfg.CLOSE_GAP_MIN_SPREAD_BPS)) / 100
                ),
                "rail_prices": {
                    "buy": _rail(cfg.HARD_MAX_PRICE_XCH),
                    "sell": _rail(cfg.HARD_MIN_PRICE_XCH),
                },
            }
        )
    except Exception as exc:
        return _internal_error(exc)
