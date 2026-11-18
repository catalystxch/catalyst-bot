# Close the Gap for the Dexie-only bot — design

Date: 2026-11-18
Status: draft for approval
Base: `main` at 9956bb0 (v1.4.2 thin-market mode plus #275)

## Why

Dexie's XCH markets page (https://dexie.space/markets) ranks tokens by
**Market Health (Liquidity, Spread)**, measured at a price depth of 1 XCH, and
shows a **5% Liquidity** figure: the XCH offered within 5% of the price on each
side. On 2026-11-18 MZ was ranked #27 with a spread of about 118% at 1 XCH
depth and **0 XCH** of 5% buy liquidity (81 XCH sell). The top tokens have
spreads under 1% and hundreds of XCH within 5% on both sides.

The operator wants a deliberate, user-started tool that narrows that gap
**slowly over a chosen time period**, using only the Dexie order book, so the
token climbs Dexie's ranking. The retired v1.3 Close the Gap cannot be revived:
it tightened a tiny probe pair down to a floor derived from the Dexie/TibetSwap
price gap, and TibetSwap no longer exists.

## Goals

- The user chooses a **total duration**; the bot spreads the narrowing evenly
  across it.
- Only the **inner tier** of the ladder moves. Mid, outer and extreme tiers stay
  anchored at the outside book edges exactly as thin-market mode does today.
- The two sides move towards the **middle of the outside book**: halfway
  between the best outside bid and best outside ask (the engine's
  `trusted_bid` / `trusted_ask`, which exclude the bot's own offers).
- The inner tier carries enough size to count at Dexie's 1 XCH depth (it does
  today: about 8.6 XCH per side on the buy side and 22.6 XCH-equivalent on the
  sell side with the current MZ settings).
- **A fill pauses it.** When any inner-tier offer is filled while Close the Gap
  is running, tightening stops and quotes are held where they are. The user can
  resume or stop.
- **At the end it holds.** Once fully closed (or stopped by a price rail), the
  inner tier keeps quoting at that position until the user stops it or a fill
  pauses it.
- **It survives a restart**, resuming from the same progress.
- Controlled from the **existing hidden Close the Gap panel** on Live Controls,
  brought back with a duration picker, Start/Stop/Resume, and a progress line.

## Non-goals

- No separate probe pair or new coin pool. It reuses the inner tier's existing
  coins.
- No TibetSwap or any second price source.
- No automatic starting. It only runs when the user starts it.
- No change to ladder sizing or Smart Settings.
- Not available outside thin-market mode (`THIN_MARKET_MODE=false`): the panel
  shows it as unavailable.

## Anti-goals (would be a failure even if it technically works)

- Quoting a buy at or above a sell, on the bot's own book.
- Selling below the user's minimum price rail, or buying above the maximum.
- Repricing all 48 offers on every step.
- Silently carrying on tightening after a fill.
- Losing its place on a restart and either jumping back to the edges or jumping
  straight to fully closed.

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | Move the whole ladder: each side's anchor slides inward and all offers follow | Simplest change, but every step reprices all 48 offers (most churn and cancel fees) and nothing stays at the edges |
| B | Separate closing pair: one buy and one sell of at least 1 XCH walk inward on their own coins | Ladder untouched, but needs its own coin pool and lifecycle; mostly new code, like the old feature |
| **C** | **Move only the inner tier** | **Chosen.** Moves the two numbers Dexie ranks on, reprices 14 offers per step not 48, reuses the requote path just proven live, keeps depth at the edges |

## How it works

### Prices

Let, for the current cycle:

- `bid_edge`, `ask_edge` = the thin-market inner prices today
  (`thin_market_edges`: best outside bid × (1 + step), best outside ask ×
  (1 − step)).
- `mid = (trusted_bid + trusted_ask) / 2`.
- `p` = progress from 0 to 1 (below).
- `floor` = the closest the two inner prices may get, as a fraction:
  `CLOSE_GAP_MIN_SPREAD_BPS / 10000` (new setting, default 100 = 1%).

Target inner-edge prices:

```
buy_target  = bid_edge + (mid * (1 - floor/2) - bid_edge) * p
sell_target = ask_edge - (ask_edge - mid * (1 + floor/2)) * p
```

So at `p = 0` the inner tier is exactly where it is today, and at `p = 1` the
best buy is `floor/2` below the middle and the best sell `floor/2` above it.

Price rails then clamp each side: `sell_target ≥ HARD_MIN_PRICE_XCH` (when set)
and `buy_target ≤ HARD_MAX_PRICE_XCH` (when set). If a rail stops a side from
moving further, that side holds at the rail and the panel says so.

The inner tier's own slots keep their current spacing relative to their new
starting price: inner slot 0 sits at the target, the other inner slots step
away from it by the same fraction of `THIN_MARKET_LADDER_DEPTH_BPS` they use
today. Mid, outer and extreme slots are priced exactly as now, from the
outside edges.

The middle is recomputed every cycle, so if the outside book moves, the meet
point moves with it.

### Progress and pacing

- Starting records `started_at` and `duration_seconds`.
- `p = min(1, active_elapsed / duration_seconds)`, where `active_elapsed`
  excludes time spent paused.
- To limit churn, the inner tier is only requoted when the target for a side has
  moved by at least `CLOSE_GAP_REQUOTE_STEP_BPS` (new setting, default 50 =
  0.5%) since that side's inner tier was last priced, and never more often than
  the existing `REQUOTE_COOLDOWN_SECS`.
- Requoting uses the existing create-child-then-cancel-parent requote path,
  restricted to inner-tier slots on that side.

### States

```
off ──start──▶ running ──p reaches 1──▶ holding
                 │  ▲                      │
            fill │  │ resume          fill │
                 ▼  │                      ▼
               paused ◀────────────────────┘
any state ──stop──▶ off   (inner tier returns to the normal edge position)
```

- **running**: progress advances and the inner tier follows the target.
- **paused**: progress is frozen; the inner tier is held at its current prices
  and is not requoted by Close the Gap. Normal thin-market behaviour for the
  other tiers continues.
- **holding**: fully closed (or blocked by rails on both sides); held until
  stopped or a fill pauses it.
- **off**: inner tier priced exactly as thin-market mode does today.

A **fill** means a confirmed fill of an inner-tier offer on either side while
running or holding. It moves the state to paused and records which side and
the fill price.

### Persistence

One durable record per CAT asset, written only through `database.py`:
`asset_id`, `state`, `started_at`, `duration_seconds`, `paused_elapsed`,
`paused_at`, `last_fill` (side, price, time), `updated_at`. On restart the bot
reads it and continues: running resumes using wall-clock time minus paused time;
paused and holding stay as they were.

### Safety checks kept in force

- Never let `buy_target ≥ sell_target` (the floor guarantees a gap; additionally
  refuse any step that would cross, and hold instead).
- Never move a side past its price rail.
- If the market is unusable (no trusted bid/ask and nothing held), do not
  advance progress; hold.
- Everything that already blocks creation (reserves, position limits, wallet
  state) still applies to the inner-tier requotes.

### API

Replace the retired boost routes for this feature with:

- `POST /api/close-gap/start` `{duration_seconds}` → starts or restarts from
  `p = 0`.
- `POST /api/close-gap/resume` → paused to running.
- `POST /api/close-gap/stop` → to off.
- `GET /api/close-gap/state` → state, progress, time left, current inner buy and
  sell, current inner spread, the meet point, rail status, last fill.

All return the usual `{"success": True/False, ...}` shape. Start is refused
when the bot is not running, thin-market mode is off, or there is no trusted
price.

### Panel (Live Controls)

Bring back the hidden "Close the Gap" panel:

```
Close the Gap                                   [running]
Narrows your inner offers towards the middle of the Dexie book.
Duration  [ 6 hours ▾ ]        [ Start ]  [ Stop ]
Progress  ████████░░░░░░░░  42%   3h 29m left
Inner spread  48.6%  (started 118.2%, target 1.0%)
Best buy 0.00007312   Best sell 0.00015120   Meet point 0.00011272
```

Paused shows the fill that caused it and a Resume button. Rails show as
"Sell side held at your minimum price 0.00009000". Duration choices: 1 hour,
6 hours, 1 day, 3 days, 7 days, or custom in hours.

### Settings added

- `CLOSE_GAP_MIN_SPREAD_BPS` (default 100): closest the inner buy and sell may get.
- `CLOSE_GAP_REQUOTE_STEP_BPS` (default 50): minimum target move before the
  inner tier is repriced.

Both are added to the GUI-updatable settings list.

## Decisions from the builder check

Calls made by the designer (marked so the operator can check them):

- **Paused and holding freeze progress, not prices** (designer's call). The
  inner targets are recomputed every cycle from the current outside book at the
  frozen `p`, so a moving market never leaves a frozen inner buy above a new
  outside ask, and the tier never snaps back to the edges. Close the Gap owns
  inner-tier pricing in every state except off; the normal thin-market
  drift/requote path keeps owning mid, outer and extreme.
- **Only active time counts** (designer's call). Persist accumulated
  `active_seconds` instead of deriving progress from wall-clock time. It
  advances only while the bot loop is running, the state is running, and the
  market is usable. App downtime, a stopped bot and paused time never count, so
  a restart can never jump to fully closed. Stopping the bot leaves Close the
  Gap's state as it was; it continues when the bot starts again.
- **Usable market means a fresh two-sided outside book** (designer's call).
  Progress advances, and Start is accepted, only when confidence `data_valid` is
  true and the reason codes include neither `holding_last_trusted_price` nor
  `using_manual_reference_price`. While held or on the manual fallback price,
  progress is frozen and the inner tier stays at its last Close the Gap prices
  (or the normal edges if those are unavailable).
- **A fill while the app was closed pauses it** (designer's call). On startup,
  after the normal fill detection has run, any confirmed inner-tier fill newer
  than the record's `updated_at` moves a running or holding state to paused
  before Close the Gap acts.
- **Old boost machinery is left in place** (designer's call). Only the panel and
  new `/api/close-gap/*` routes are added; `/api/boost/*` stays retired and
  `boost_manager.py` and its tables are untouched. Removing them is a separate
  clean-up. The new state uses its own record, not the boost tables.

Decided by the operator:

- **Refill after a fill: normal edge price.** While paused, an inner slot that
  was filled is refilled at the normal thin-market edge position, not at the
  tightened Close the Gap price, so a taker cannot immediately trade again at
  the price that just filled. The remaining unfilled inner offers stay at their
  Close the Gap prices. On resume, the refilled slot rejoins the tightening at
  the current progress.

## Left to the builder

- Exact code layout (a small `close_gap.py` module for state and target maths is
  suggested, with `offer_manager`/`bot_loop` calling it).
- How inner-tier-only requotes are selected in the existing requote code.
- Wording of log events and the panel's empty/unavailable states.
- Test structure, following the existing `tests/test_<module>.py` convention.
