# Small reserve: put 85-90% of the balance on Dexie

Status: approved 2026-12-28. Part A is pull request 355.

## Why

The operator expects 10-20% of the balance to be held back, not most of it.
Measured live on 2026-12-28 (50 buys + 50 sells, v1.4.36, 1 spare per side):

| | XCH | Tokens |
|---|---|---|
| Total | 118.8 | about 1,482,000 |
| On offer | 76.3 (64%) | 449,500 (30%) |
| Padding inside offer coins | 11.4 | about 291,000 |
| Idle | about 31 | about 742,000 |

## Goals

- Hold back about 12% of each side in total: spares, padding, fees and
  top-up fuel together.
- Repricing never stops because spares have run out.
- Renewal, top-ups, Coin Prep and Close the Gap keep working as they do now.

## Not goals

- No change to spreads, price source or bidding against other bots.
- No partial offers.
- No "exactly zero spares" setting. All-zero still means "choose for me".
- Saved settings are not changed by updating. New sizes apply only when the
  operator runs Smart Settings and saves.

## Approaches considered

1. Fewer spares, still post-then-cancel. About 80% on offer. Repricing stops
   when spares run out.
2. **Small reserve (chosen by the operator).** Use a spare when one fits,
   otherwise cancel first and repost. About 85-90%.
3. No reserve, always cancel first. About 95%. A gap on every reprice and
   nothing left for fees or refills.

## Design

Depends on PR 354 (coins returned by closed offers can be used again).

### Part A: cancel first when no spare fits

Today `requote_side` returns `requote_no_spares` and leaves old prices up.

- Match spares to offers by coin size, not one total per side. Offers with a
  matching spare are repriced as now: post the new one, then cancel the old.
- The rest are cancelled first, through the cancel path that renewal before
  expiry already uses. The normal refill reposts them once the coin is back.
- At most 5 offers per side are down at once for this reason. The next batch
  waits until those slots are filled again.
- Worst-priced offers go first.
- The replacement takes the current grid price. The rule that keeps a refill
  between its neighbours must not apply to these slots, because those
  neighbours are still at the old price.
- It does not run while the bot is stopping, while the price is missing or
  stale, while another cancel is unproven, or when new offers on that side are
  blocked (position limit, circuit breaker, pause). An offer is not taken down
  if its replacement would not be allowed.
- Close the Gap slots already at their target price are left alone, as now.
- One setting, `REPRICE_CANCEL_FIRST`, on by default. Off restores today's
  behaviour.

Cost: each repriced offer is cancelled once today as well, so the number of
cancels does not rise. The gap is one cancel confirmation: 1-3 minutes per
batch in the 23 December renewals.

### Part B: stop over-filling coins

- Buy offers spend a fixed amount of XCH, so their coins need almost no
  padding: 2% instead of 15%.
- Sell coins are sized at the middle price, but sell offers are posted well
  above it and need fewer tokens. That is why they hold about 65% more than
  they use. Size each sell tier at the lowest price that tier will post at,
  plus the market-based padding (7-15%), which still covers price moves.
- Coin Prep, top-up, the coin classifier and the size-drift check must all use
  the same per-side target, or they will relabel or rebuild good coins.

Amendment, approved 2026-12-28: the posted sell price can fall about 30% in a
day when rivals undercut, which is more than the padding covers. When a coin is
then too small for its offer, the sell is posted smaller, using what the coin
holds, down to half its normal size. Coins are not rebuilt for it. The price
used for sizing is recorded when Coin Prep finishes, so targets do not move with
every rival offer.

### Part C: Smart Settings fills the balance

- New "Keep in reserve" setting, default 12%, allowed 5-50%.
- It replaces the separate 15-25% top-up buffer when sizes are solved. Spares
  (1 per tier per side), padding, fees and top-up fuel all come out of it.
- Each side is sized from its own balance for the chosen number of offers.
- The position limit caps sizes. If the limit, not the balance, is what stops
  the ladder growing, the page says so. The limit is never raised silently.
- The page shows the expected share on offer for each side before saving.

## Expected result on this PC

About 100 XCH of buys (roughly 85%). Tokens could reach a similar share, but
that would be about 200 XCH worth of sells at the prices they are posted at,
so the position limit will decide it.

The limit is 77.3 XCH now. It is the operator's choice and is agreed
separately, before the live trial.

## If something goes wrong

- Cancel fails or stays unproven: existing cancel recovery handles it, and no
  further batch starts.
- Coins come back merged: top-up splits them, and the slot waits.
- Sage is unreachable: nothing new is cancelled.
- Restart part-way: empty slots are refilled by the normal start-up path.

## Testing

- Test-first for each part, with the mock wallet: no spares, a spare of the
  wrong size, some matching spares, blocked side, unproven cancel, merged
  coins, stop during a batch, stale neighbours, restart part-way.
- A check that all four coin-size users agree on every tier target.
- Full suite and browser tests for each pull request.
- Live trial on this PC before release: 50/50, watched through a reprice, a
  renewal and a top-up.

## Delivery

Three pull requests in order: A, B, C. A goes first because small reserves are
only safe once repricing no longer depends on spares.
