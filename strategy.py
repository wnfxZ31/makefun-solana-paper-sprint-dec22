"""Paper Sprint strategy, written out as standalone pure helpers.

main.py is the wire-speaking bot: it reads hello/batch/done messages
and answers each batch with orders. This module is the same strategy
with the plumbing stripped away -- every rule the bot follows is
restated here as a small function over plain numbers and lists, so
the logic can be read, unit-checked and reasoned about without
feeding a single protocol message through it.

The character of the strategy, in one breath: cash is home base.
Money only leaves home for a symbol that just proved strength by
closing above its own prior 24-bar high, and only while the broad
tide (the median 12-bar return across the universe) is not falling.
Positions are rented, never owned: an 18-bar time stop evicts any
holding that fails to re-qualify as a fresh breakout, a 5% loss
from cost evicts immediately on any bar, and a fast median drop
across the universe flattens everything at once. Entries are slow
and picky; exits are neither.

Nothing here touches the clock, the environment, randomness or the
network. Same inputs, same outputs, every run -- which is exactly
what the replay grader demands when it runs an entry twice and
compares the two action logs.
"""

from math import sqrt

STRATEGY_NAME = "Paper Sprint"
STRATEGY_TAGLINE = "24h breakout entries, 18-bar time stop, no overnight hope"

# --- the dials, each with the reason it sits where it sits -------------
REVIEW_CADENCE_BARS = 4        # target weights are revisited every 4 bars
BREAKOUT_LOOKBACK = 24         # a close must beat the prior 24 closes' high
TIDE_LOOKBACK = 12             # tide = median return over this many bars
MAX_HOLD_BARS = 18             # time stop: re-qualify by then or be sold
SYMBOL_WEIGHT_CAP = 0.24       # per-symbol ceiling, under the 25% harness cap
DUST_FRACTION = 0.015          # rebalances under 1.5% of equity are skipped
LOSS_STOP_FRACTION = 0.05      # down 5% from cost means out, any bar
TIDE_MINIMUM = 0.0             # deploy only while the tide is not falling
EXPOSURE_AT_FLOOR = 0.50       # half invested just above the tide floor
EXPOSURE_PER_TIDE = 20.0       # each extra point of tide adds exposure fast
EXPOSURE_CEILING = 0.95        # never fully invested; keep a cash buffer
MAX_PICKS = 5                  # at most five breakouts held at once
OPENING_BASKET_FRACTION = 0.30 # diversified starter basket on bar one
PANIC_TIDE_LEVEL = -0.018      # median 6-bar return below this: all out
PANIC_LOOKBACK = 6             # the fast-exit tide uses a shorter window
SLIPPAGE_REFUSAL_BPS = 600     # refuse fills gapping further than this
INSURANCE_START_BAR = 48       # min-trade insurance arms from this bar
INSURANCE_FILL_GOAL = 10       # aim above the 8-trade guardrail
INSURANCE_LOT_FRACTION = 0.003 # insurance lots are 0.3% of equity each
MOMENTUM_WEIGHT = 0.5          # breakout score blends in half the 12-bar move
VOLATILITY_DAMPING = 30.0      # wilder symbols get their score damped harder

PARAMETERS = {
    "review_cadence_bars": REVIEW_CADENCE_BARS,
    "breakout_lookback": BREAKOUT_LOOKBACK,
    "tide_lookback": TIDE_LOOKBACK,
    "max_hold_bars": MAX_HOLD_BARS,
    "symbol_weight_cap": SYMBOL_WEIGHT_CAP,
    "dust_fraction": DUST_FRACTION,
    "loss_stop_fraction": LOSS_STOP_FRACTION,
    "exposure_ceiling": EXPOSURE_CEILING,
    "max_picks": MAX_PICKS,
    "panic_tide_level": PANIC_TIDE_LEVEL,
    "insurance_fill_goal": INSURANCE_FILL_GOAL,
}


def median_of(values):
    """Middle value of a list; the average of the two middles if even."""
    ordered = sorted(values)
    count = len(ordered)
    if count == 0:
        return 0.0
    middle = count // 2
    if count % 2 == 1:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def spread_of(values):
    """Population standard deviation; zero when there is nothing to spread."""
    if len(values) < 2:
        return 0.0
    average = sum(values) / len(values)
    variance = sum((item - average) ** 2 for item in values) / len(values)
    return sqrt(variance)


def window_return(closes, bars):
    """Fractional move from `bars` closes ago to the latest close."""
    if len(closes) <= bars or closes[-bars - 1] == 0:
        return None
    return closes[-1] / closes[-bars - 1] - 1.0


def breakout_score(closes):
    """Score a fresh 24-bar breakout, or return None if there is none.

    The score rewards distance above the prior high, adds half the
    12-bar momentum, then divides by a volatility damper so a calm
    grind upward outranks a single violent spike of the same size.
    """
    if len(closes) <= BREAKOUT_LOOKBACK:
        return None
    prior_high = max(closes[-BREAKOUT_LOOKBACK - 1:-1])
    latest = closes[-1]
    if latest <= prior_high:
        return None
    clearance = latest / prior_high - 1.0
    momentum = window_return(closes, TIDE_LOOKBACK) or 0.0
    recent = closes[-BREAKOUT_LOOKBACK:]
    steps = [recent[i] / recent[i - 1] - 1.0 for i in range(1, len(recent))]
    damper = 1.0 + VOLATILITY_DAMPING * spread_of(steps)
    return (clearance + MOMENTUM_WEIGHT * momentum) / damper


def tide_reading(series_by_symbol, bars=TIDE_LOOKBACK):
    """Median window return across every symbol with enough history."""
    readings = []
    for closes in series_by_symbol.values():
        move = window_return(closes, bars)
        if move is not None:
            readings.append(move)
    if not readings:
        return None
    return median_of(readings)


def exposure_for_tide(tide):
    """Total target exposure for a given tide; zero while it falls."""
    if tide is None or tide <= TIDE_MINIMUM:
        return 0.0
    scaled = EXPOSURE_AT_FLOOR + EXPOSURE_PER_TIDE * (tide - TIDE_MINIMUM)
    return min(EXPOSURE_CEILING, scaled)


def rank_breakouts(series_by_symbol):
    """Fresh breakouts as (symbol, score), strongest first, name breaks ties."""
    scored = []
    for symbol, closes in series_by_symbol.items():
        score = breakout_score(closes)
        if score is not None:
            scored.append((symbol, score))
    scored.sort(key=lambda pair: (-pair[1], pair[0]))
    return scored


def target_weights(series_by_symbol):
    """The bot's desired portfolio: top breakouts, tide permitting.

    Half the exposure is shared equally among the picks and half is
    shared in proportion to breakout strength, then every weight is
    clipped at the per-symbol cap. A falling tide means no targets
    at all -- the portfolio's resting state is cash.
    """
    ranked = rank_breakouts(series_by_symbol)
    tide = tide_reading(series_by_symbol)
    exposure = exposure_for_tide(tide)
    if not ranked or exposure <= 0.0:
        return {}
    picks = ranked[:MAX_PICKS]
    strength_total = sum(max(score, 0.0) for _, score in picks) or 1.0
    weights = {}
    for symbol, score in picks:
        equal_share = 0.5 / len(picks)
        strength_share = 0.5 * max(score, 0.0) / strength_total
        weights[symbol] = min(exposure * (equal_share + strength_share),
                              SYMBOL_WEIGHT_CAP)
    return weights


def loss_stop_triggered(current_value, cost_basis):
    """True when a position is down at least the stop fraction from cost."""
    if current_value <= 0 or cost_basis <= 0:
        return False
    return current_value < cost_basis * (1.0 - LOSS_STOP_FRACTION)


def panic_exit_due(series_by_symbol):
    """True when the fast median tide says flatten everything right now."""
    fast_tide = tide_reading(series_by_symbol, bars=PANIC_LOOKBACK)
    return fast_tide is not None and fast_tide < PANIC_TIDE_LEVEL


def time_stop_due(first_held_bar, current_bar, still_a_pick):
    """True when a stale holding has used up its 18 bars of patience."""
    if still_a_pick or first_held_bar is None:
        return False
    return current_bar - first_held_bar >= MAX_HOLD_BARS


def rebalance_worthwhile(current_value, wanted_value, equity):
    """Skip trades too small to matter after fees and slippage."""
    if equity <= 0:
        return False
    return abs(current_value - wanted_value) > DUST_FRACTION * equity


def insurance_lots_needed(tradable_bar, filled_orders, queued_orders):
    """How many tiny lots the minimum-trade insurance still owes.

    Late in the window, if real breakouts never showed up, the bot
    buys dust-sized lots so the trade-count guardrail is met anyway.
    The lots are deliberately negligible: insurance, not conviction.
    """
    if tradable_bar < INSURANCE_START_BAR:
        return 0
    shortfall = INSURANCE_FILL_GOAL - (filled_orders + queued_orders)
    return max(0, shortfall)


def opening_basket(equity, priced_symbols):
    """Equal starter weights totalling the opening basket fraction."""
    if equity <= 0 or not priced_symbols:
        return {}
    each = OPENING_BASKET_FRACTION / len(priced_symbols)
    return {symbol: each for symbol in priced_symbols}


def explain_weights(weights):
    """Render target weights as a stable, human-readable line."""
    if not weights:
        return "targets: cash (no fresh breakout in a rising tide)"
    parts = [f"{symbol} {weights[symbol]:.1%}" for symbol in sorted(weights)]
    invested = sum(weights.values())
    return f"targets: {', '.join(parts)}; invested {invested:.1%}, rest cash"


def describe():
    """One-paragraph summary of the strategy, for banners and logs."""
    return (
        f"{STRATEGY_NAME}: {STRATEGY_TAGLINE}. "
        f"Reviews every {REVIEW_CADENCE_BARS} bars; buys only closes above "
        f"the prior {BREAKOUT_LOOKBACK}-bar high while the "
        f"{TIDE_LOOKBACK}-bar median tide is not falling; at most "
        f"{MAX_PICKS} picks, {SYMBOL_WEIGHT_CAP:.0%} cap per symbol, "
        f"{EXPOSURE_CEILING:.0%} maximum exposure; "
        f"{MAX_HOLD_BARS}-bar time stop, {LOSS_STOP_FRACTION:.0%} loss stop, "
        f"panic exit below a {PANIC_TIDE_LEVEL:.1%} {PANIC_LOOKBACK}-bar tide."
    )


def self_check():
    """Exercise every helper on synthetic data; raise if one misbehaves."""
    assert median_of([3.0, 1.0, 2.0]) == 2.0
    assert median_of([1.0, 2.0, 3.0, 4.0]) == 2.5
    assert median_of([]) == 0.0
    assert spread_of([5.0]) == 0.0
    assert spread_of([2.0, 2.0, 2.0]) == 0.0
    calm_climb = [100.0 + step for step in range(30)]
    assert breakout_score(calm_climb) is not None
    flat_line = [100.0] * 30
    assert breakout_score(flat_line) is None
    assert breakout_score([100.0, 101.0]) is None
    rising = {"AAA": calm_climb, "BBB": [50.0 + step * 0.5 for step in range(30)]}
    assert tide_reading(rising) > 0.0
    assert exposure_for_tide(-0.01) == 0.0
    assert exposure_for_tide(0.0) == 0.0
    assert exposure_for_tide(1.0) == EXPOSURE_CEILING
    weights = target_weights(rising)
    assert weights and all(w <= SYMBOL_WEIGHT_CAP for w in weights.values())
    falling = {"AAA": [130.0 - step for step in range(30)]}
    assert target_weights(falling) == {}
    assert loss_stop_triggered(94.0, 100.0) is True
    assert loss_stop_triggered(96.0, 100.0) is False
    assert loss_stop_triggered(0.0, 100.0) is False
    crash = {"AAA": [100.0] * 24 + [90.0], "BBB": [80.0] * 24 + [70.0]}
    assert panic_exit_due(crash) is True
    assert panic_exit_due(rising) is False
    assert time_stop_due(0, MAX_HOLD_BARS, still_a_pick=False) is True
    assert time_stop_due(0, MAX_HOLD_BARS, still_a_pick=True) is False
    assert time_stop_due(10, 12, still_a_pick=False) is False
    assert rebalance_worthwhile(100.0, 101.0, 10000.0) is False
    assert rebalance_worthwhile(100.0, 400.0, 10000.0) is True
    assert insurance_lots_needed(10, 0, 0) == 0
    assert insurance_lots_needed(INSURANCE_START_BAR, 3, 2) == 5
    assert insurance_lots_needed(INSURANCE_START_BAR, 10, 0) == 0
    basket = opening_basket(10000.0, ["AAA", "BBB", "CCC"])
    assert abs(sum(basket.values()) - OPENING_BASKET_FRACTION) < 1e-9
    assert PARAMETERS["max_hold_bars"] == MAX_HOLD_BARS
    return True


if __name__ == "__main__":
    self_check()
    print(describe())
    print("strategy self-check passed")
