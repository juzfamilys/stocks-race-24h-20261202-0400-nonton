"""Local replay test for the stocks bot: synthetic bars, documented fill model.

Runs main.py as a subprocess over the real bars-replay/v1 wire (hello, one
batch per bar, done) and grades it the way the harness does: orders decided
on bar k fill at bar k+1's open, charged a 4 bps fee and 2 bps slippage plus
constant-product impact against that bar's open depth; positions flatten at
the last close. Scenarios: uptrend, downtrend, choppy, crash, mixed, plus an
edge-case stream (empty batches, missing symbols, a zero-price bar, an
unknown symbol). Deterministic: fixed seeds, and every scenario is run twice
to prove the bot's replies are byte-identical.

Usage: python3 tests/replay_test.py
"""

import json
import math
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
MAIN = os.path.join(REPO, "main.py")

PRICE_SCALE = 4
QTY_SCALE = 6
QUOTE_SCALE = 6
START_CAPITAL = 1_000_000_000  # 1,000 USDC in quote units
FEE_BPS = 4
SLIP_BPS = 2
DEPTH = [500_000_000_000, 500_000_000_000]  # 500k USDC per hop, raw units
WARMUP = 60
N_BARS = 1440

SYMBOLS = [
    ("AAPLX", 280.0),
    ("TSLAX", 450.0),
    ("NVDAX", 190.0),
    ("MSFTX", 520.0),
    ("SPYX", 640.0),
]

MINT = "11111111111111111111111111111111"


def price_int(p):
    return int(round(p * 10 ** PRICE_SCALE))


def gen_series(kind, start, seed):
    """Return 1440 closes (floats) for one symbol under a regime."""
    rng = random.Random(seed)
    closes = []
    p = start
    for i in range(N_BARS):
        if kind == "uptrend":
            drift = 0.00015
            vol = 0.0005
        elif kind == "slowup":
            drift = 0.00002  # ~+2.9%/day: a realistic slow stock/BTC drift
            vol = 0.0005
        elif kind == "downtrend":
            drift = -0.00015
            vol = 0.0005
        elif kind == "choppy":
            drift = (start - p) / p * 0.002  # pull back to start
            vol = 0.0015
        elif kind == "crash":
            if 600 <= i < 690:
                drift = -0.0015  # ~-12% over 90 bars
            else:
                drift = 0.0
            vol = 0.0005
        elif kind == "flashdip":
            if 500 <= i < 515:
                drift = -0.0055  # ~-8% in 15 bars
            elif 515 <= i < 545:
                drift = 0.0027  # recover ~+8% over 30 bars
            else:
                drift = 0.0
            vol = 0.0005
        elif kind == "flat":
            drift = 0.0
            vol = 0.0003
        elif kind == "upcrash":
            if i < 700:
                drift = 0.0002
            elif i < 790:
                drift = -0.0015
            else:
                drift = 0.0
            vol = 0.0006
        else:
            raise ValueError(kind)
        p *= math.exp(drift + rng.gauss(0, vol))
        closes.append(p)
    return closes


def build_bars(regimes, seed):
    """regimes: {symbol: kind}. Returns list of per-bar bar lists."""
    series = {s: gen_series(regimes[s], start, seed + i) for i, (s, start) in enumerate(SYMBOLS)}
    bars_per_bar = []
    for i in range(N_BARS):
        bars = []
        for symbol, _ in SYMBOLS:
            c = series[symbol][i]
            o = series[symbol][i - 1] if i else c
            h = max(o, c) * 1.0002
            l = min(o, c) * 0.9998
            bars.append(
                {
                    "symbol": symbol,
                    "t": 1796000000000 + i * 60000,
                    "o": str(price_int(o)),
                    "h": str(price_int(h)),
                    "l": str(price_int(l)),
                    "c": str(price_int(c)),
                    "v": None,
                    "o_depth": [str(d) for d in DEPTH],
                    "c_depth": [str(d) for d in DEPTH],
                }
            )
        bars_per_bar.append(bars)
    return bars_per_bar


def hello_msg():
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "42",
        "symbols": [
            {"symbol": s, "mint": MINT, "price_scale": PRICE_SCALE, "qty_scale": QTY_SCALE}
            for s, _ in SYMBOLS
        ],
        "capital": {"quote": "USDC", "quote_scale": QUOTE_SCALE, "quote_units": str(START_CAPITAL)},
        "bar_interval": "1m",
        "first_close_ms": 1796000060000,
        "caps": {"max_open_positions": 6, "max_orders_per_bar": 8, "max_weight_bps": 4000,
                 "shorts": False, "leverage": False},
        "fees": {"fee_bps": FEE_BPS, "slippage_bps": SLIP_BPS,
                 "min_notional_quote_units": str(1_000_000)},
        "latency_bars": 1,
        "warmup_bars": WARMUP,
    }


def value_of(qty, price):
    return qty * price * 10 ** QUOTE_SCALE // 10 ** (QTY_SCALE + PRICE_SCALE)


def run_replay(bars_per_bar, label):
    """Feed bars to main.py, apply fills, return (pnl_usdc, trades, max_dd_pct, replies)."""
    proc = subprocess.Popen(
        [sys.executable, MAIN],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    cash = START_CAPITAL
    positions = {}  # symbol -> [qty, cost]
    equity_peak = START_CAPITAL
    max_dd = 0.0
    trades = 0
    pending = []  # orders to fill at next bar's open
    replies = []

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def account():
        equity = cash + sum(
            value_of(qty, latest_close(s)) for s, (qty, _) in positions.items()
        )
        return {
            "cash_quote_units": str(cash),
            "positions": [
                {"symbol": s, "qty": str(q), "cost_quote_units": str(c)}
                for s, (q, c) in positions.items()
            ],
            "equity_quote_units": str(equity),
        }

    def latest_close(symbol):
        idx = sym_idx[symbol]
        if idx < len(bars_per_bar[cur[0]]):
            c = int(bars_per_bar[cur[0]][idx]["c"])
            if c > 0:  # a zero/negative close is a bad bar, not a price
                last_seen[symbol] = c
        return last_seen[symbol]

    sym_idx = {s: i for i, (s, _) in enumerate(SYMBOLS)}
    last_seen = {s: price_int(start) for s, start in SYMBOLS}
    cur = [0]
    send(hello_msg())
    for seq in range(N_BARS):
        cur[0] = seq
        bars = bars_per_bar[seq]
        # Apply pending fills at this bar's open.
        for order in pending:
            symbol = order["symbol"]
            if symbol not in sym_idx or sym_idx[symbol] >= len(bars):
                continue  # no bar this minute: fill waits for the next bar
            bar = bars[sym_idx[symbol]]
            op = int(bar["o"])
            depth = [int(d) for d in bar["o_depth"]]
            if order["side"] == "buy":
                spend = int(order["notional_quote_units"])
                fee = spend * FEE_BPS // 10000
                after_fee = spend - fee
                # impact M = 1 + a/D1 + a/D2, a in raw USDC units
                a = after_fee * 1_000_000 // 10 ** QUOTE_SCALE
                m_num = 1.0 + sum(a / d for d in depth)
                exec_price = int(op * (1 + SLIP_BPS / 10000.0) * m_num)
                qty = after_fee * 10 ** (QTY_SCALE + PRICE_SCALE) // (exec_price * 10 ** QUOTE_SCALE)
                if qty > 0 and spend <= cash:
                    cash -= spend
                    q, c = positions.get(symbol, [0, 0])
                    positions[symbol] = [q + qty, c + spend]
                    trades += 1
            else:
                qty = int(order["qty"])
                held = positions.get(symbol)
                if not held or qty > held[0]:
                    continue
                a = value_of(qty, op) * 1_000_000 // 10 ** QUOTE_SCALE
                m_num = 1.0 + sum(a / d for d in depth)
                exec_price = int(op / ((1 + SLIP_BPS / 10000.0) * m_num))
                proceeds = value_of(qty, exec_price)
                fee = proceeds * FEE_BPS // 10000
                cash += proceeds - fee
                held[0] -= qty
                held[1] = held[1] * held[0] // (held[0] + qty) if held[0] else 0
                if held[0] == 0:
                    del positions[symbol]
                trades += 1
        pending = []
        acc = account()
        eq = int(acc["equity_quote_units"])
        equity_peak = max(equity_peak, eq)
        max_dd = max(max_dd, (equity_peak - eq) / equity_peak * 100)
        send({"type": "batch", "seq": seq, "t": 1796000060000 + seq * 60000,
              "bars": bars, "fills": [], "account": acc})
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("bot died at seq %d, stderr: %s" % (seq, proc.stderr.read()[-2000:]))
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq, reply
        replies.append(line)
        pending = reply["orders"]
    # Final flatten at the last close (fee + slippage, like the harness).
    for symbol, (qty, _) in list(positions.items()):
        bar = bars_per_bar[-1][sym_idx[symbol]]
        close = int(bar["c"])
        proceeds = value_of(qty, close)
        cash += proceeds - proceeds * (FEE_BPS + SLIP_BPS) // 10000
        trades += 1
    positions.clear()
    proc.stdin.write(json.dumps({"type": "done", "seq": N_BARS, "account": account()}) + "\n")
    proc.stdin.flush()
    proc.stdin.close()
    rc = proc.wait(timeout=30)
    err = proc.stderr.read()
    if rc != 0:
        raise RuntimeError("bot exited %d, stderr: %s" % (rc, err[-2000:]))
    if err.strip():
        print("  [bot stderr] %s" % err.strip()[:500])
    pnl = (cash - START_CAPITAL) / 1e6
    return pnl, trades, max_dd, replies


def scenario(name, regimes, seed=7):
    bars = build_bars(regimes, seed)
    pnl, trades, dd, replies = run_replay(bars, name)
    pnl2, _, _, replies2 = run_replay(bars, name)
    deterministic = replies == replies2 and abs(pnl - pnl2) < 1e-9
    print("%-9s PnL %+.2f USDC | trades %3d | max DD %.2f%% | deterministic: %s"
          % (name, pnl, trades, dd, deterministic))
    return pnl, trades


def edge_case_stream():
    """Empty batches, missing symbols, zero-price bar, unknown symbol."""
    bars = build_bars({s: "flat" for s, _ in SYMBOLS}, 99)
    bars[100] = []  # empty batch
    bars[200] = bars[200][:2]  # only two symbols present
    bad = dict(bars[300][0])
    bad["c"] = "0"
    bad["h"] = "0"
    bars[300][0] = bad
    bars[400] = bars[400] + [{
        "symbol": "FAKE", "t": 0, "o": "100", "h": "100", "l": "100", "c": "100",
        "v": None, "o_depth": ["1000000"], "c_depth": ["1000000"],
    }]
    pnl, trades, dd, _ = run_replay(bars, "edge")
    print("%-9s PnL %+.2f USDC | trades %3d | max DD %.2f%% | no crash: True"
          % ("edge", pnl, trades, dd))


def main():
    print("stocks bot local replay — 1440 bars, $1000 start, 4bps fee + 2bps slip")
    scenario("uptrend", {s: "uptrend" for s, _ in SYMBOLS})
    scenario("slowup", {s: "slowup" for s, _ in SYMBOLS})
    scenario("downtrend", {s: "downtrend" for s, _ in SYMBOLS})
    scenario("choppy", {s: "choppy" for s, _ in SYMBOLS})
    scenario("crash", {s: "crash" for s, _ in SYMBOLS})
    scenario("mixed", {"AAPLX": "uptrend", "TSLAX": "downtrend", "NVDAX": "choppy",
                       "MSFTX": "upcrash", "SPYX": "flat"})
    scenario("flashdip", {"AAPLX": "flat", "TSLAX": "flat", "NVDAX": "flashdip",
                          "MSFTX": "flat", "SPYX": "flat"})
    edge_case_stream()
    print("done.")


if __name__ == "__main__":
    main()
