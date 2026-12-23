"""Patient Regime Basket: a deterministic paper bot for bars-replay/v1.

Paper only. No wallet, no network, no clock, no randomness: the same bars
always produce the same orders, byte for byte.

Idea, in one breath: start with a modest basket, then let the market's own
breadth set how much risk to carry. Every twelve bars the bot re-reads the
regime (how many symbols sit above their 24-bar average, and how the
average momentum looks), picks the calmest risers, sizes them by inverse
volatility with a hard per-asset cap, and only trades when a position is
far enough from target to be worth the slippage. Crash and drawdown brakes
cut exposure fast; re-risking is always slow. Sells go out one bar before
buys, because a sell's proceeds never fund a buy in the same reply.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- tunables, all plain numbers so a reviewer can argue with them --------
STARTER_EXPOSURE = 0.35      # first basket, before any regime read
MAX_EXPOSURE = 0.96          # never fully invested; keep a cash buffer
MIN_EXPOSURE = 0.0
ASSET_CAP = 0.24             # hard ceiling per symbol, fraction of equity
REBALANCE_EVERY = 12         # bars between regime rebalances
TREND_WINDOW = 24            # bars for trend and volatility reads
HYSTERESIS = 0.025           # ignore target gaps under 2.5% of equity
MAX_TURNOVER = 0.60          # per rebalance, fraction of equity traded
DRAWDOWN_SOFT = 0.05         # halve exposure past 5% drawdown
DRAWDOWN_HARD = 0.09         # quarter exposure past 9% drawdown
CRASH_BAR = -0.04            # basket-average one-bar drop that trips the brake
HISTORY_KEEP = 240           # closes remembered per symbol


class Basket:
    """All bot memory. One instance per run; nothing survives the process."""

    def __init__(self):
        self.closes = {}          # symbol -> [close, ...] oldest first
        self.peak_equity = 0
        self.last_rebalance = -10 ** 9
        self.pending_targets = None   # weights to buy toward next bar
        self.started = False
        self.brake_until = -1     # seq until which re-risking is frozen
        self.last_seen = {}       # symbol -> seq of its freshest bar

    # -- market reads ------------------------------------------------------
    def record(self, batch):
        for bar in batch["bars"]:
            self.last_seen[bar["symbol"]] = batch["seq"]
            hist = self.closes.setdefault(bar["symbol"], [])
            hist.append(int(bar["c"]))
            if len(hist) > HISTORY_KEEP:
                del hist[: len(hist) - HISTORY_KEEP]

    def momentum(self, symbol):
        hist = self.closes.get(symbol, [])
        if len(hist) < 6 or hist[0] <= 0:
            return 0.0
        look = hist[-TREND_WINDOW - 1] if len(hist) > TREND_WINDOW else hist[0]
        return hist[-1] / look - 1.0 if look > 0 else 0.0

    def volatility(self, symbol):
        hist = self.closes.get(symbol, [])
        rets = []
        for prev, cur in zip(hist[-TREND_WINDOW - 1:], hist[-TREND_WINDOW:]):
            if prev > 0 and cur > 0:
                rets.append(math.log(cur / prev))
        if len(rets) < 4:
            return 0.02
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.002)

    def above_trend(self, symbol):
        hist = self.closes.get(symbol, [])
        if len(hist) < 8:
            return None
        window = hist[-TREND_WINDOW:]
        return hist[-1] > sum(window) / len(window)

    def last_bar_return(self, symbol):
        hist = self.closes.get(symbol, [])
        if len(hist) < 2 or hist[-2] <= 0:
            return 0.0
        return hist[-1] / hist[-2] - 1.0

    # -- regime ------------------------------------------------------------
    def regime_exposure(self, symbols):
        reads = [self.above_trend(s) for s in symbols]
        reads = [r for r in reads if r is not None]
        if not reads:
            return STARTER_EXPOSURE
        breadth = sum(reads) / len(reads)
        avg_mom = sum(self.momentum(s) for s in symbols) / max(len(symbols), 1)
        # Breadth is the dial; momentum only nudges it.
        if breadth < 0.30:
            base = 0.20
        elif breadth < 0.50:
            base = 0.45
        elif breadth < 0.70:
            base = 0.70
        else:
            base = MAX_EXPOSURE
        if avg_mom < -0.05:
            base *= 0.7
        elif avg_mom > 0.05:
            base = min(MAX_EXPOSURE, base * 1.1)
        return max(MIN_EXPOSURE, min(MAX_EXPOSURE, base))

    def target_weights(self, state, symbols, exposure):
        """Inverse-volatility weights over the calmest risers, capped."""
        caps = state.hello.get("caps", {})
        max_positions = int(caps.get("max_open_positions", 8) or 8)
        max_weight = int(caps.get("max_weight_bps", 10000) or 10000) / 10000.0
        cap = min(ASSET_CAP, max_weight)
        scored = sorted(
            symbols,
            key=lambda s: (-(self.momentum(s) / self.volatility(s)), s),
        )
        picks = [s for s in scored if self.momentum(s) > -0.02][:max_positions]
        if not picks:
            picks = scored[: min(3, len(scored))]
        raw = {s: 1.0 / self.volatility(s) for s in picks}
        weights = {}
        remaining = exposure
        pool = dict(raw)
        # Water-filling: hand out exposure by inverse vol, cap, redistribute.
        while pool and remaining > 1e-9:
            total = sum(pool.values())
            capped = []
            for s in sorted(pool):
                share = remaining * pool[s] / total
                if share >= cap:
                    weights[s] = cap
                    remaining -= cap
                    capped.append(s)
            if not capped:
                for s in sorted(pool):
                    weights[s] = remaining * pool[s] / total
                remaining = 0.0
            for s in capped:
                del pool[s]
        return {s: w for s, w in weights.items() if w > 0.005}

    # -- order building ------------------------------------------------------
    def slippage_bps(self, state, symbol, amount):
        impact = state.impact_bps(symbol, max(amount, 1))
        if impact is None:
            return 150
        return min(500, max(80, impact + 60))

    def build_orders(self, state, targets, phase):
        """phase 'sell' trims toward targets; phase 'buy' spends cash upward."""
        equity = max(state.equity, 1)
        caps = state.hello.get("caps", {})
        max_orders = int(caps.get("max_orders_per_bar", 10) or 10)
        min_notional = int(caps.get("min_notional_quote_units", 0) or 0)
        floor = max(min_notional, equity // 2000, 1)
        turnover_budget = int(MAX_TURNOVER * equity)
        deltas = []
        held = set(state.positions)
        for symbol in sorted(held | set(targets)):
            holding = state.positions.get(symbol)
            current = state.value(symbol, holding.qty) if holding else 0
            target_value = int(targets.get(symbol, 0.0) * equity)
            deltas.append((abs(target_value - current), symbol, current, target_value))
        deltas.sort(key=lambda d: (-d[0], d[1]))
        orders = []
        spent_cash = 0
        for gap, symbol, current, target_value in deltas:
            if len(orders) >= max_orders or turnover_budget <= 0:
                break
            holding = state.positions.get(symbol)
            if phase == "sell":
                if holding is None or current <= target_value:
                    continue
                excess = current - target_value
                if target_value > 0 and excess < HYSTERESIS * equity:
                    continue
                excess = min(excess, turnover_budget)
                if excess < floor and target_value > 0:
                    continue
                if target_value <= 0 or excess >= current:
                    qty = holding.qty
                else:
                    qty = max(1, holding.qty * excess // max(current, 1))
                qty = min(qty, holding.qty)
                if qty <= 0:
                    continue
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": qty,
                    "max_slippage_bps": self.slippage_bps(state, symbol, excess),
                })
                turnover_budget -= excess
            else:  # buy
                if target_value <= current:
                    continue
                want = target_value - current
                if want < HYSTERESIS * equity and current > 0:
                    continue
                want = min(want, turnover_budget, state.cash - spent_cash,
                           state.weight_room(symbol))
                if want < floor:
                    continue
                impact = state.impact_bps(symbol, int(want))
                if impact is not None and impact > 400:
                    continue  # pool too thin: the fill would eat the edge
                orders.append({
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": int(want),
                    "max_slippage_bps": self.slippage_bps(state, symbol, want),
                })
                spent_cash += int(want)
                turnover_budget -= int(want)
        return orders

    # -- main decision -------------------------------------------------------
    def decide(self, state, batch):
        self.record(batch)
        if state.warming_up:
            return []
        # Fresh symbols only: one silent for over two bars is not tradeable
        # information any more, however good its last print looked.
        symbols = sorted(
            s for s in state.symbols
            if state.close(s) is not None
            and state.seq - self.last_seen.get(s, -10 ** 9) <= 2
        )
        if not symbols or state.equity <= 0:
            return []
        self.peak_equity = max(self.peak_equity, state.equity)
        drawdown = 1.0 - state.equity / self.peak_equity if self.peak_equity else 0.0
        crash = (
            sum(self.last_bar_return(s) for s in symbols) / len(symbols) <= CRASH_BAR
        )

        # Second half of a rebalance: yesterday's sells settled, now buy.
        # A crash bar cancels the queue instead of buying into the drop.
        if self.pending_targets is not None and not crash:
            targets = self.pending_targets
            self.pending_targets = None
            return self.build_orders(state, targets, "buy")
        self.pending_targets = None
        due = state.seq - self.last_rebalance >= REBALANCE_EVERY
        if not self.started:
            exposure = STARTER_EXPOSURE
        elif crash or drawdown >= DRAWDOWN_SOFT:
            exposure = self.regime_exposure(symbols)
            if drawdown >= DRAWDOWN_HARD:
                exposure *= 0.25
            elif drawdown >= DRAWDOWN_SOFT:
                exposure *= 0.5
            if crash:
                exposure *= 0.5
            if crash or drawdown >= DRAWDOWN_HARD:
                self.brake_until = state.seq + 6
            due = True
        elif due:
            exposure = self.regime_exposure(symbols)
        else:
            return []

        if state.seq < self.brake_until and self.started:
            # Cooldown: hold or trim, never add risk back this soon.
            invested = 1.0 - state.cash / max(state.equity, 1)
            exposure = min(exposure, max(invested, 0.0))

        targets = self.target_weights(state, symbols, exposure)
        self.last_rebalance = state.seq
        if self.started and not crash and drawdown < DRAWDOWN_SOFT:
            gap = 0.0
            for symbol in set(targets) | set(state.positions):
                holding = state.positions.get(symbol)
                current = state.value(symbol, holding.qty) if holding else 0
                gap += abs(targets.get(symbol, 0.0) * state.equity - current)
            if gap < 0.08 * state.equity:
                return []  # close enough; fees would eat the difference
        self.started = True
        sells = self.build_orders(state, targets, "sell")
        if sells:
            self.pending_targets = targets
            return sells
        return self.build_orders(state, targets, "buy")


_BASKET = Basket()


def on_batch(state, batch):
    return _BASKET.decide(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
