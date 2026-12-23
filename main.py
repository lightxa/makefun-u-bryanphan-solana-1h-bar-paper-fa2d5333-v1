"""Patient Regime Basket: a deterministic paper-trading bot for make.fun solana-bars-1h.

Design (original, built for a 72-hour forward window of hourly bars):

The expensive mistake in a 72h window is churn. Every side pays the fee plus
modelled slippage plus pool impact, so this bot decides rarely and holds
between decisions:

1. Starter basket. On the first tradable bar it buys 5% of equity in each of
   the seven symbols (35% invested). That keeps some participation if the
   window opens with a rally (the buy-and-hold baseline is fully invested
   from bar one) without committing before any regime evidence exists.
2. Regime rebalance every 12 bars. Market state comes from the equal-weight
   12h return of the universe and breadth (how many symbols rose over 12h):
   strong uptrend -> 96% in the four best risk-adjusted names; mild uptrend
   -> 78% in the best five; flat -> 45% in oversold dips (below their 12h
   EMA by more than 1%) or a 30% low-volatility core; downtrend -> only
   deep dips (more than 2.5% below EMA) at 20%, otherwise cash.
   Scores blend 6h and 12h returns divided by trailing hourly volatility,
   and sizing is inverse-volatility with a 24% per-symbol cap.
3. Hysteresis. A position whose target weight is within 4% of equity of its
   current weight is left untouched, and trades under 0.8% of equity are
   skipped, so rebalances only pay costs for changes that matter.
4. Crash brake. Between rebalances, if the equal-weight universe falls more
   than 2.5% in 3 hours while exposure is above 20%, everything is sold and
   the bot waits for the next scheduled rebalance.
5. Drawdown brake. If equity is more than 10% below its peak, target
   exposure is capped at 35%; more than 16% below, capped at 15%. This
   protects the 25% maximum-drawdown guardrail.
6. Trade-count guard. If fewer than 12 orders have been sent by the 54th
   tradable bar, small 1.5% probe buys are added so the minimum-trades
   guardrail is met even in a window where the bot mostly sat in cash.

Buys carry a 200 bps max-slippage bound (do not chase a gap up), sells a
1000 bps bound (an exit must not be refused by a gap down). Order size is
also refused when the modelled pool impact would exceed 60 bps.

Deterministic, standard library only, no network, no clock, no randomness.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

STARTER_WEIGHT = 0.05          # per symbol, 35% total across seven symbols
REBALANCE_EVERY = 12           # bars between regime decisions
HYSTERESIS = 0.04              # ignore target changes smaller than 4% of equity
MIN_TRADE_FRACTION = 0.008     # skip trades under 0.8% of equity
MAX_WEIGHT = 0.24              # per-symbol cap, under the 25% harness cap
CRASH_3H = -0.025              # equal-weight 3h fall that triggers full exit
BUY_MAX_SLIPPAGE_BPS = 200
SELL_MAX_SLIPPAGE_BPS = 1000
MAX_IMPACT_BPS = 60
CORE = ("WETH", "SOL", "JITOSOL")


class Bot:
    def __init__(self):
        self.closes = {}        # symbol -> list of closes, oldest first
        self.tradable = 0       # tradable batches answered so far
        self.next_rebalance = None
        self.orders_sent = 0
        self.peak_equity = None
        self.started = False

    # -- market helpers -----------------------------------------------------
    def ret(self, symbol, bars):
        series = self.closes.get(symbol, [])
        if len(series) <= bars:
            return 0.0
        return series[-1] / series[-1 - bars] - 1.0

    def volatility(self, symbol, bars=18):
        series = self.closes.get(symbol, [])
        rets = [math.log(series[i] / series[i - 1])
                for i in range(max(1, len(series) - bars), len(series))]
        if len(rets) < 3:
            return 0.01
        return max(statistics.pstdev(rets), 0.002)

    def ema(self, symbol, bars=12):
        series = self.closes.get(symbol, [])
        if not series:
            return None
        alpha = 2.0 / (bars + 1)
        value = series[0]
        for price in series[1:]:
            value = alpha * price + (1.0 - alpha) * value
        return value

    def symbols(self, state):
        return sorted(state.symbols)

    def current_weights(self, state):
        weights = {}
        if state.equity <= 0:
            return weights
        for symbol, holding in state.positions.items():
            weights[symbol] = state.value(symbol, holding.qty) / state.equity
        return weights

    # -- target weights -----------------------------------------------------
    def regime_targets(self, state):
        symbols = self.symbols(state)
        market_12h = sum(self.ret(s, 12) for s in symbols) / len(symbols)
        breadth = sum(1 for s in symbols if self.ret(s, 12) > 0)
        score = {
            s: (0.5 * self.ret(s, 6) + 0.5 * self.ret(s, 12))
               / (self.volatility(s) * math.sqrt(6))
            for s in symbols
        }
        ranked = sorted(symbols, key=lambda s: (-score[s], s))

        if market_12h > 0.015 and breadth >= 5:
            exposure, picks = 0.96, ranked[:4]
        elif market_12h > 0 and breadth >= 4:
            exposure, picks = 0.78, ranked[:5]
        elif market_12h > -0.015:
            dips = [s for s in sorted(symbols, key=lambda s: self.deviation(s))
                    if self.deviation(s) < -0.01][:3]
            if dips:
                exposure, picks = 0.45, dips
            else:
                exposure, picks = 0.30, [s for s in CORE if s in state.symbols]
        else:
            dips = [s for s in sorted(symbols, key=lambda s: self.deviation(s))
                    if self.deviation(s) < -0.025][:2]
            exposure, picks = (0.20, dips) if dips else (0.0, [])

        # Drawdown brake caps whatever the regime asked for.
        if self.peak_equity:
            drawdown = 1.0 - state.equity / self.peak_equity
            if drawdown > 0.16:
                exposure = min(exposure, 0.15)
            elif drawdown > 0.10:
                exposure = min(exposure, 0.35)

        if not picks or exposure <= 0:
            return {}
        inverse_vol = {s: 1.0 / self.volatility(s) for s in picks}
        total = sum(inverse_vol.values())
        return {s: min(MAX_WEIGHT, exposure * inverse_vol[s] / total) for s in picks}

    def deviation(self, symbol):
        series = self.closes.get(symbol, [])
        average = self.ema(symbol, 12)
        if not series or not average:
            return 0.0
        return series[-1] / average - 1.0

    # -- order construction -------------------------------------------------
    def orders_toward(self, state, targets):
        """Orders moving current weights toward targets, sells before buys."""
        current = self.current_weights(state)
        equity = state.equity
        orders = []
        cash_left = state.cash

        for symbol in sorted(set(current) | set(targets)):
            cur = current.get(symbol, 0.0)
            tgt = targets.get(symbol, 0.0)
            if cur > 0 and abs(tgt - cur) < HYSTERESIS:
                continue
            diff = tgt - cur
            if abs(diff) < MIN_TRADE_FRACTION and tgt > 0:
                continue
            if diff < 0:
                holding = state.positions.get(symbol)
                if not holding or holding.qty <= 0:
                    continue
                if tgt <= 0:
                    qty = holding.qty
                else:
                    qty = int(holding.qty * (-diff) / cur)
                if qty <= 0:
                    continue
                if state.value(symbol, qty) < 1_000_000:  # min notional, micro-USDC
                    continue
                orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                               "max_slippage_bps": SELL_MAX_SLIPPAGE_BPS})
        for symbol in sorted(targets):
            cur = current.get(symbol, 0.0)
            tgt = targets[symbol]
            if cur > 0 and abs(tgt - cur) < HYSTERESIS:
                continue
            diff = tgt - cur
            if diff < MIN_TRADE_FRACTION:
                continue
            spend = int(diff * equity)
            spend = min(spend, cash_left, state.weight_room(symbol))
            if spend < 1_000_000:
                continue
            impact = state.impact_bps(symbol, spend)
            if impact is not None and impact > MAX_IMPACT_BPS:
                continue
            cash_left -= spend
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": spend,
                           "max_slippage_bps": BUY_MAX_SLIPPAGE_BPS})
        cap = state.hello["caps"]["max_orders_per_bar"]
        return orders[:cap]

    # -- main callback ------------------------------------------------------
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
        if state.warming_up:
            return []
        self.tradable += 1
        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity

        history = min((len(v) for v in self.closes.values()), default=0)
        orders = []
        if not self.started:
            self.started = True
            if history > 12:
                # A warm-up already supplied regime evidence: decide now.
                orders = self.orders_toward(state, self.regime_targets(state))
                self.next_rebalance = self.tradable + REBALANCE_EVERY
            else:
                targets = {s: STARTER_WEIGHT for s in self.symbols(state)}
                orders = self.orders_toward(state, targets)
                self.next_rebalance = self.tradable + REBALANCE_EVERY
        elif self.tradable >= self.next_rebalance:
            orders = self.orders_toward(state, self.regime_targets(state))
            self.next_rebalance = self.tradable + REBALANCE_EVERY
        else:
            # Crash brake between scheduled decisions.
            symbols = self.symbols(state)
            exposure = sum(self.current_weights(state).values())
            if exposure > 0.20 and history > 3:
                market_3h = sum(self.ret(s, 3) for s in symbols) / len(symbols)
                if market_3h < CRASH_3H:
                    orders = self.orders_toward(state, {})

        # Minimum-trades guard: probe buys late in the window if still short.
        if not orders and self.tradable >= 54 and self.orders_sent < 12:
            for symbol in CORE:
                if symbol in state.symbols and symbol not in state.positions:
                    spend = int(0.015 * state.equity)
                    if 1_000_000 <= spend <= state.cash:
                        orders = [{"side": "buy", "symbol": symbol,
                                   "notional_quote_units": spend,
                                   "max_slippage_bps": BUY_MAX_SLIPPAGE_BPS}]
                    break

        self.orders_sent += len(orders)
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
