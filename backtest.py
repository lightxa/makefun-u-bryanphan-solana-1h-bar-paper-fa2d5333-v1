"""Local replay backtest for main.py against a make.fun kit dev dataset.

Usage: python3 backtest.py <kit-dataset-dir> [start_bar] [bars]

Feeds hello/batch/done lines to main.py exactly as the harness does and
simulates fills at the next bar open with the competition's fee (10 bps),
slippage (5 bps) and a constant-product impact approximation from each
bar's pool depth. Positions are flattened at the final close. This is an
approximation of the house scorer, not a substitute for grade-local.
"""

import gzip
import json
import os
import subprocess
import sys

SYMBOLS = {  # symbol: (price_scale, qty_scale) from the kit manifest
    "FARTCOIN": (10, 6), "JITOSOL": (7, 9), "POPCAT": (11, 9),
    "RAY": (9, 6), "SOL": (7, 9), "WETH": (6, 8), "WIF": (10, 6),
}
CAPITAL = 10_000_000_000  # 10,000 USDC in micro units
FEE_BPS = 10
SLIPPAGE_BPS = 5


def load_bars(dataset_dir):
    bars = {}
    for symbol in SYMBOLS:
        path = os.path.join(dataset_dir, "bars", symbol + ".ndjson.gz")
        with gzip.open(path, "rt") as handle:
            bars[symbol] = [json.loads(line) for line in handle]
    return bars


def impact_factor(bar, amount_micro):
    factor = 1.0
    for depth in bar["o_depth"]:
        factor += amount_micro / int(depth)
    return factor


def run(dataset_dir, start=0, length=None):
    bars = load_bars(dataset_dir)
    total = min(len(v) for v in bars.values())
    length = length or (total - start)
    hello = {
        "type": "hello", "protocol": "agent-fun/bars-replay/v1", "seed": "1",
        "symbols": [{"symbol": s, "mint": "11111111111111111111111111111111",
                     "price_scale": SYMBOLS[s][0], "qty_scale": SYMBOLS[s][1]}
                    for s in sorted(SYMBOLS)],
        "capital": {"quote": "USDC", "quote_scale": 6,
                    "quote_units": str(CAPITAL)},
        "bar_interval": "1h", "first_close_ms": bars["SOL"][start]["t"],
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500, "shorts": False, "leverage": False},
        "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIPPAGE_BPS,
                 "min_notional_quote_units": "1000000"},
        "latency_bars": 1,
    }

    def price(symbol, raw):
        return raw / 10 ** SYMBOLS[symbol][0]

    cash = float(CAPITAL)
    positions = {}   # symbol -> [qty_units_float, cost_micro]
    pending = []
    fills = []
    trades = 0
    peak = float(CAPITAL)
    max_dd = 0.0
    replies = []

    proc = subprocess.Popen(
        [sys.executable, "-P", "-s",
         os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def send(message):
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def equity_at(index):
        value = cash
        for symbol, (qty, _cost) in positions.items():
            close = price(symbol, int(bars[symbol][index]["c"]))
            value += qty / 10 ** SYMBOLS[symbol][1] * close * 1e6
        return value

    send(hello)
    for step in range(length):
        index = start + step
        fills = []
        for order in pending:  # fill at this bar's open
            symbol = order["symbol"]
            bar = bars[symbol][index]
            open_price = price(symbol, int(bar["o"]))
            if order["side"] == "buy":
                spend = float(order["notional_quote_units"])
                if spend > cash or spend < 1e6:
                    fills.append({**order, "status": "rejected"})
                    continue
                net = spend * (1 - FEE_BPS / 10000)
                fill_price = open_price * (1 + SLIPPAGE_BPS / 10000) \
                    * impact_factor(bar, net)
                qty = net / 1e6 / fill_price * 10 ** SYMBOLS[symbol][1]
                cash -= spend
                held = positions.setdefault(symbol, [0.0, 0.0])
                held[0] += qty
                held[1] += spend
                trades += 1
                fills.append({**order, "status": "filled"})
            else:
                held = positions.get(symbol)
                qty = min(float(order["qty"]), held[0]) if held else 0.0
                if qty <= 0:
                    fills.append({**order, "status": "rejected"})
                    continue
                gross = qty / 10 ** SYMBOLS[symbol][1] * open_price * 1e6
                proceeds = gross * (1 - SLIPPAGE_BPS / 10000) \
                    / impact_factor(bar, gross) * (1 - FEE_BPS / 10000)
                cash += proceeds
                held[1] *= max(0.0, 1 - qty / held[0]) if held[0] else 0.0
                held[0] -= qty
                if held[0] <= 1e-9:
                    del positions[symbol]
                trades += 1
                fills.append({**order, "status": "filled"})
        pending = []

        equity = equity_at(index)
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak)
        batch = {
            "type": "batch", "seq": step, "t": bars["SOL"][index]["t"],
            "bars": [{"symbol": s, "t": bars[s][index]["t"],
                      "o": bars[s][index]["o"], "h": bars[s][index]["h"],
                      "l": bars[s][index]["l"], "c": bars[s][index]["c"],
                      "o_depth": bars[s][index]["o_depth"],
                      "c_depth": bars[s][index]["c_depth"]}
                     for s in sorted(SYMBOLS)],
            "fills": fills,
            "account": {
                "cash_quote_units": str(int(cash)),
                "equity_quote_units": str(int(equity)),
                "positions": [
                    {"symbol": s, "qty": str(int(q)),
                     "cost_quote_units": str(int(c))}
                    for s, (q, c) in sorted(positions.items())],
            },
        }
        send(batch)
        line = proc.stdout.readline()
        replies.append(line)
        reply = json.loads(line)
        assert reply["seq"] == step, reply
        pending = reply["orders"] if step < length - 1 else []

    final_index = start + length - 1
    for symbol, (qty, _cost) in list(positions.items()):
        bar = bars[symbol][final_index]
        gross = qty / 10 ** SYMBOLS[symbol][1] \
            * price(symbol, int(bar["c"])) * 1e6
        cash += gross * (1 - SLIPPAGE_BPS / 10000) \
            / impact_factor(bar, gross) * (1 - FEE_BPS / 10000)
        trades += 1
    send({"type": "done", "seq": length,
          "account": {"cash_quote_units": str(int(cash)),
                      "equity_quote_units": str(int(cash)),
                      "positions": []}})
    proc.stdin.close()
    proc.wait(timeout=30)
    return {
        "net_pnl_usdc": (cash - CAPITAL) / 1e6,
        "return_pct": 100 * (cash / CAPITAL - 1),
        "max_drawdown_pct": 100 * max_dd,
        "trades": trades,
        "replies_sha256": __import__("hashlib").sha256(
            "".join(replies).encode()).hexdigest(),
    }


if __name__ == "__main__":
    dataset = sys.argv[1]
    start = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    length = int(sys.argv[3]) if len(sys.argv) > 3 else None
    print(json.dumps(run(dataset, start, length), indent=2))
