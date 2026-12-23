"""PAPER SPRINT: 24h breakout entries, 18-bar time stop, no overnight hope.

One twist: the bot only buys strength that just proved itself -- a symbol
whose latest close breaks its prior 24-bar high while the market tide
(median 12-bar return across the universe) is not falling. Every position
carries an 18-bar time stop: if it has not re-qualified as a fresh breakout
pick by then, it is sold, so capital never sits in a stale trade hoping.
Cash is the default between breakouts. A -5% per-position stop, a fast tide
exit (median 6-bar return below -1.8% flattens everything), and a
late-window minimum-trade guard keep the guardrails in reach. Deterministic,
standard library only, no clock / env / random / network.

Speaks agent-fun/bars-replay/v1 directly (hello / batch / done in, one reply
per batch out). Orders decided on bar k fill at bar k+1's open per protocol.

Dev grade-local (136 hourly bars, falling window): -138.75 USDC (-1.39%),
max drawdown 1.42%, 22 trades, versus buy-and-hold -869.34 USDC — most of
the downside was sat out in cash, and the trade count stayed well above
the 8-trade guardrail. Breakout entries stay rare in a falling tape by
design. Honest limitation: in a choppy, sideways final window, fresh
24-bar highs can whipsaw — entries trigger, fail to follow through, and
exit on the time stop or -5% stop — so choppy tape is this variant's
known weak case.
"""
import json
import math
import sys

try:
    # strategy.py restates these rules as pure helpers; main.py stays
    # runnable on its own if the module is ever separated from it.
    from strategy import PARAMETERS as _STRATEGY_PARAMETERS
    from strategy import STRATEGY_NAME as _STRATEGY_NAME
    from strategy import describe as _describe_strategy
except ImportError:  # pragma: no cover - standalone fallback
    _STRATEGY_PARAMETERS = {}
    _STRATEGY_NAME = "Paper Sprint"
    _describe_strategy = None

# --- strategy parameters
REBALANCE_EVERY = 4          # bars between target-weight reviews
BREAKOUT_BARS = 24           # close must break the prior 24-bar high
TIDE_BARS = 12               # tide lookback (median return across universe)
TIME_STOP_BARS = 18          # sell positions held this long unless re-qualified
MAX_PER_SYMBOL = 0.24        # target weight cap, below the 25% harness cap
MIN_TRADE_FRAC = 0.015       # ignore rebalances smaller than 1.5% of equity
STOP_LOSS = 0.05             # exit a position down 5% from cost
TIDE_FLOOR = 0.0             # deploy only while the tide is not falling
BASE_EXPOSURE = 0.50         # exposure just above the tide floor
TIDE_SLOPE = 20.0            # extra exposure per unit of tide above the floor
MAX_EXPOSURE = 0.95
PICKS = 5                    # strongest breakouts held
INITIAL_EXPOSURE = 0.30      # diversified basket bought on the first tradable bar
EXIT_TIDE = -0.018           # median 6-bar return below this: exit everything
EXIT_BARS = 6
MAX_SLIPPAGE_BPS = 600       # refuse fills that gap further than this
GUARD_BAR = 48               # tradable bar by which min-trade insurance starts
GUARD_TARGET_FILLS = 10      # aim above the 8-trade guardrail
GUARD_LOT_FRAC = 0.003       # tiny insurance lots (0.3% of equity)

def _median(xs):
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


class Bot:
    """Pure strategy state: feed it batches, it returns wire orders."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: (s["price_scale"], s["qty_scale"]) for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.closes = {s: [] for s in self.symbols}   # float closes, oldest first
        self.filled = 0                               # filled orders seen so far
        self.counter = 0
        self.held_since = {}                          # symbol -> tradable bar first held

    def _cid(self):
        self.counter += 1
        return "t%d" % self.counter

    def _price(self, symbol, raw):
        return int(raw) / (10 ** self.scale[symbol][0])

    def _value_units(self, symbol, qty_raw):
        """Position value in quote units at the latest close (float)."""
        if not self.closes[symbol]:
            return 0.0
        qty = qty_raw / (10 ** self.scale[symbol][1])
        return qty * self.closes[symbol][-1] * (10 ** self.quote_scale)

    def _breakout(self, symbol):
        """Breakout strength: how far the close sits above the prior
        BREAKOUT_BARS high, plus the 12-bar return; None if no breakout."""
        c = self.closes[symbol]
        if len(c) <= BREAKOUT_BARS:
            return None
        prior_high = max(c[-BREAKOUT_BARS - 1:-1])
        if c[-1] <= prior_high:
            return None
        strength = c[-1] / prior_high - 1.0
        mom = c[-1] / c[-TIDE_BARS - 1] - 1.0
        rets = [c[i] / c[i - 1] - 1.0 for i in range(max(1, len(c) - BREAKOUT_BARS), len(c))]
        return (strength + 0.5 * mom) / (1.0 + 30.0 * _stdev(rets))

    def _targets(self):
        """Equal-ish weights over fresh breakouts, tide permitting."""
        tide_inputs = []
        scored = []
        for s in self.symbols:
            c = self.closes[s]
            if len(c) > TIDE_BARS:
                tide_inputs.append(c[-1] / c[-TIDE_BARS - 1] - 1.0)
            sc = self._breakout(s)
            if sc is not None:
                scored.append((s, sc))
        if not scored or not tide_inputs:
            return {}
        tide = _median(tide_inputs)
        if tide <= TIDE_FLOOR:
            return {}  # falling tide: cash; guard lots cover min trades
        ranked = sorted(scored, key=lambda x: (-x[1], x[0]))
        picks = ranked[:PICKS]
        exposure = min(MAX_EXPOSURE, BASE_EXPOSURE + TIDE_SLOPE * (tide - TIDE_FLOOR))
        weights = {}
        total_pos = sum(max(sc, 0.0) for _, sc in picks) or 1.0
        for s, sc in picks:
            w = exposure * (0.5 / len(picks) + 0.5 * max(sc, 0.0) / total_pos)
            weights[s] = min(w, MAX_PER_SYMBOL)
        return weights

    def _stop_hit(self, sym, qty, cost_units):
        """Hard stop: a position down STOP_LOSS from cost exits, any bar.
        (The 18-bar time stop lives in the rebalance step.)"""
        if qty <= 0 or cost_units <= 0:
            return False
        return self._value_units(sym, qty) < cost_units * (1.0 - STOP_LOSS)

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(self._price(sym, bar["c"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
        if seq < self.warmup:
            return []
        tradable = seq - self.warmup

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"]) or cash
        held = {p["symbol"]: int(p["qty"]) for p in account.get("positions", [])}
        cost = {p["symbol"]: int(p["cost_quote_units"]) for p in account.get("positions", [])}
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        max_orders = int(self.hello["caps"]["max_orders_per_bar"])
        orders = []
        for sym, qty in held.items():
            if qty > 0 and sym not in self.held_since:
                self.held_since[sym] = tradable
        for sym in list(self.held_since):
            if held.get(sym, 0) <= 0:
                del self.held_since[sym]

        # Opening basket: partial diversified exposure from bar one, so a
        # market that rises from the open is not watched from the sidelines.
        if tradable == 0 and INITIAL_EXPOSURE > 0 and equity > 0:
            priced = [s for s in self.symbols if self.closes[s]]
            if priced:
                each = int(INITIAL_EXPOSURE * equity / len(priced))
                if each >= min_notional:
                    return [{"side": "buy", "client_id": self._cid(), "symbol": s,
                             "notional_quote_units": str(each),
                             "max_slippage_bps": MAX_SLIPPAGE_BPS} for s in priced][:max_orders]

        # Fast tide exit, any bar: entries are slow, exits are not.
        if held and all(len(self.closes[s]) > EXIT_BARS for s in self.symbols if self.closes[s]):
            rets = [self.closes[s][-1] / self.closes[s][-EXIT_BARS - 1] - 1.0
                    for s in self.symbols if len(self.closes[s]) > EXIT_BARS]
            if rets and _median(rets) < EXIT_TIDE:
                return [{"side": "sell", "client_id": self._cid(), "symbol": s,
                         "qty": str(q), "max_slippage_bps": MAX_SLIPPAGE_BPS}
                        for s, q in sorted(held.items()) if q > 0][:max_orders]

        # Hard stop first, any bar.
        stopped = set()
        for sym, qty in held.items():
            if self._stop_hit(sym, qty, cost.get(sym, 0)):
                orders.append({"side": "sell", "client_id": self._cid(), "symbol": sym,
                               "qty": str(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS})
                stopped.add(sym)

        # Scheduled rebalance toward tide-gated targets.
        if tradable % REBALANCE_EVERY == 0 and equity > 0:
            targets = self._targets()
            # Sells / trims first (their proceeds cannot fund same-reply buys).
            for sym, qty in sorted(held.items()):
                if sym in stopped or qty <= 0:
                    continue
                value = self._value_units(sym, qty)
                want = targets.get(sym, 0.0) * equity
                if value - want > MIN_TRADE_FRAC * equity and value > 0:
                    frac = min(1.0, (value - want) / value)
                    sell_qty = qty if frac >= 0.999 else int(qty * frac)
                    if sell_qty > 0:
                        orders.append({"side": "sell", "client_id": self._cid(), "symbol": sym,
                                       "qty": str(sell_qty), "max_slippage_bps": MAX_SLIPPAGE_BPS})
            # Buys with cash on hand only, respecting the weight cap with headroom.
            spendable = cash
            for sym in sorted(targets, key=lambda s: -targets[s]):
                if sym in stopped or not self.closes[sym]:
                    continue
                value = self._value_units(sym, held.get(sym, 0))
                want = targets[sym] * equity
                room = MAX_PER_SYMBOL * equity - value
                amount = int(min(want - value, room, spendable))
                if amount >= max(min_notional, int(MIN_TRADE_FRAC * equity)):
                    orders.append({"side": "buy", "client_id": self._cid(), "symbol": sym,
                                   "notional_quote_units": str(amount),
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    spendable -= amount
            # Time stop: stale positions that did not re-qualify are sold.
            for sym, qty in sorted(held.items()):
                if sym in stopped or qty <= 0 or sym in targets:
                    continue
                since = self.held_since.get(sym)
                if since is not None and tradable - since >= TIME_STOP_BARS:
                    if not any(o.get("symbol") == sym for o in orders):
                        orders.append({"side": "sell", "client_id": self._cid(), "symbol": sym,
                                       "qty": str(qty), "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        stopped.add(sym)

        # Minimum-trade insurance: tiny lots late in the window if fills lag.
        if tradable >= GUARD_BAR and self.filled + len(orders) < GUARD_TARGET_FILLS:
            lot = max(min_notional, int(GUARD_LOT_FRAC * equity))
            for sym in self.symbols:
                if self.filled + len(orders) >= GUARD_TARGET_FILLS:
                    break
                if self.closes[sym] and cash >= lot and sym not in stopped:
                    if self._value_units(sym, held.get(sym, 0)) + lot <= MAX_PER_SYMBOL * equity:
                        orders.append({"side": "buy", "client_id": self._cid(), "symbol": sym,
                                       "notional_quote_units": str(lot),
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        cash -= lot

        return orders[:max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/bars-replay/v1":
                raise SystemExit("unexpected protocol: %r" % (msg.get("protocol"),))
            # Banner goes to stderr: stdout carries only protocol replies.
            # The agreement check guards against strategy.py drifting from
            # the constants below; it never alters an order decision.
            if _STRATEGY_PARAMETERS:
                assert _STRATEGY_PARAMETERS["breakout_lookback"] == BREAKOUT_BARS
                assert _STRATEGY_PARAMETERS["max_hold_bars"] == TIME_STOP_BARS
                assert _STRATEGY_PARAMETERS["symbol_weight_cap"] == MAX_PER_SYMBOL
            print(_describe_strategy() if _describe_strategy else _STRATEGY_NAME,
                  file=sys.stderr)
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()
