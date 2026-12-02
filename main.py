"""Tokenized-stock trading bot for make.fun stocks-race-24h-20261202-0400.

Speaks agent-fun/bars-replay/v1 on stdin/stdout: the harness sends a
``hello`` (the universe of tokenized-stock symbols, capital, caps, fees),
one ``batch`` per bar, then ``done``; the bot answers every batch with
exactly one reply carrying its orders. Pure Python standard library, no
dependencies, no clock, no environment, no randomness: fully deterministic.

Strategy (long only, fresh design, momentum + mean-reversion blend):
  * Momentum leg: buy a symbol when its 30-bar EMA is above its 90-bar EMA,
    the close is above the 90-bar EMA, and the close breaks the previous
    25-bar high; size 25% of equity. Exit only on a 2.5% trailing stop:
    winners are held to the end of the window (the harness flattens), never
    cut by a fast-EMA cross or a take-profit, because on a slow real drift
    the noise would otherwise churn every gain away in fees.
  * Dip leg (mean reversion): buy a symbol whose log-price z-score vs its
    60-bar mean is below -2.5 while the fast EMA is not below the slow EMA
    and the bar closed up (the dip is stabilising, not still falling);
    size 12% of equity. Exit when the z-score reverts above +0.5, or on a
    4% stop below the entry price.
  * Risk limits: at most 4 open positions (and never above the harness
    caps), per-symbol weight capped by hello caps, a 180-bar re-entry
    cooldown after any exit, no new entries in the last 120 bars of the
    window, and a max-drawdown guard: if equity falls 5% below its peak,
    flatten everything and block new entries for 180 bars. A sell's
    proceeds never fund a buy in the same reply.
  * Robustness: a symbol missing from a batch, an empty batch, or a bad
    bar is skipped, never fatal; per-symbol work is guarded so one bad
    symbol cannot kill the reply.

The universe is discovered from hello, never hard-coded, so the same code
trades whatever tokenized stocks the harness lists.
"""

import json
import math
import re
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
MAX_HARNESS_LINE_BYTES = 1_048_576
MAX_BOT_LINE_BYTES = 65_536
BPS = 10_000
U64_MAX = 2 ** 64 - 1
USDC_RAW = 1_000_000

_SYMBOL_RE = re.compile(r"[A-Z0-9]{1,20}")
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}")
_U64_RE = re.compile(r"0|[1-9][0-9]{0,19}")

# Strategy parameters (all in bar counts / bps / percent).
FAST_EMA = 30
SLOW_EMA = 90
ZSCORE_BARS = 60
BREAKOUT_BARS = 25
MOMENTUM_ALLOC_BPS = 2500        # 25% of equity per momentum entry
DIP_ALLOC_BPS = 1200             # 12% of equity per dip entry
DIP_Z = -2.5
DIP_EXIT_Z = 0.5
MOMENTUM_SPREAD_MIN_BPS = 0    # no spread filter: a slow real drift clears no bar
TRAIL_STOP_PCT = 2.5             # momentum leg: trailing stop below peak
DIP_STOP_PCT = 4.0               # dip leg: stop below its entry price
TAKE_PROFIT_PCT = 1000000.0  # effectively off: hold winners
REENTRY_COOLDOWN_BARS = 360
MAX_POSITIONS = 4
NO_NEW_ENTRY_AFTER_SEQ = 1320   # ~last 120 bars of a 1440-bar window
DRAWDOWN_GUARD_PCT = 5.0
DRAWDOWN_BLOCK_BARS = 180
MAX_SLIPPAGE_BPS = 150
MAX_IMPACT_BPS = 150


class ProtocolError(Exception):
    """The harness sent something this shim cannot follow."""


class OrderError(Exception):
    """The bot returned something the harness would treat as a violation."""


class Holding:
    __slots__ = ("qty", "cost")

    def __init__(self, qty, cost):
        self.qty = qty
        self.cost = cost


class BarsState:
    """Everything the bot knows, current before each callback."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.t = -1
        units = hello["capital"]["quote_units"]
        self.cash = int(units)
        self.equity = int(units)
        self.positions = {}
        self.latest = {}
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup_bars = hello.get("warmup_bars", 0)
        self._used = set()
        self._next = 1

    @property
    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    def close(self, symbol):
        bar = self.latest.get(symbol)
        return None if bar is None else int(bar["c"])

    def value(self, symbol, qty, price=None):
        s = self.symbols.get(symbol)
        if price is None:
            price = self.close(symbol)
        if s is None or price is None:
            return 0
        return qty * price * 10 ** self.hello["capital"]["quote_scale"] // 10 ** (
            s["qty_scale"] + s["price_scale"]
        )

    def depth_at(self, symbol):
        bar = self.latest.get(symbol)
        return None if bar is None else [int(d) for d in bar["c_depth"]]

    def impact_bps(self, symbol, amount):
        """Price impact in bps of one trade worth ``amount`` quote units."""
        depth = self.depth_at(symbol)
        if depth is None:
            return None
        prod = 1
        for d in depth:
            prod *= d
        total = 0
        for i in range(len(depth)):
            other = 1
            for j, d in enumerate(depth):
                if j != i:
                    other *= d
            total += other
        return (
            amount
            * USDC_RAW
            * BPS
            * total
            // (10 ** self.hello["capital"]["quote_scale"] * prod)
        )

    def max_amount_for_impact(self, symbol, target_bps):
        """Largest trade (quote units) whose impact stays under target_bps."""
        depth = self.depth_at(symbol)
        if depth is None:
            return None
        prod = 1
        for d in depth:
            prod *= d
        total = 0
        for i in range(len(depth)):
            other = 1
            for j, d in enumerate(depth):
                if j != i:
                    other *= d
            total += other
        if total == 0:
            return 0
        return (
            target_bps
            * 10 ** self.hello["capital"]["quote_scale"]
            * prod
            // (USDC_RAW * BPS * total)
        )

    def weight_room(self, symbol):
        held = self.positions.get(symbol)
        room = (
            self.hello["caps"]["max_weight_bps"] * self.equity // BPS
            - self.value(symbol, held.qty if held else 0)
        )
        return room if room > 0 else 0

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.t = batch["t"]
        for bar in batch["bars"]:
            if isinstance(bar, dict) and isinstance(bar.get("symbol"), str):
                self.latest[bar["symbol"]] = bar
        self._set_account(batch["account"])

    def apply_done(self, done):
        self.seq = done["seq"]
        self._set_account(done["account"])

    def _set_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: Holding(int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
            if int(p["qty"]) > 0
        }

    def to_orders(self, result):
        if result is None:
            return []
        if not isinstance(result, (list, tuple)):
            raise OrderError("on_batch must return a list of orders")
        cap = self.hello["caps"]["max_orders_per_bar"]
        if len(result) > cap:
            raise OrderError(
                "batch %d: %d orders, over max_orders_per_bar (%d)"
                % (self.seq, len(result), cap)
            )
        checked = [_check_order(o, self.seq, i) for i, o in enumerate(result)]
        taken = {o["client_id"] for o in checked if o["client_id"] is not None}
        orders = []
        for o in checked:
            cid = o["client_id"]
            if cid is None:
                cid = self._free_id(taken)
            taken.add(cid)
            keys = ("side", "client_id", "symbol", "notional_quote_units", "max_slippage_bps") \
                if o["side"] == "buy" else ("side", "client_id", "symbol", "qty", "max_slippage_bps")
            orders.append(
                {
                    "side": o["side"],
                    "client_id": cid,
                    "symbol": o["symbol"],
                    keys[3]: o["amount"],
                    "max_slippage_bps": o["bps"],
                }
            )
        return orders

    def record_orders(self, orders):
        for o in orders:
            self._used.add(o["client_id"])

    def _free_id(self, taken):
        while True:
            cid = "o%d" % self._next
            self._next += 1
            if cid not in self._used and cid not in taken:
                return cid


def _check_order(value, seq, idx):
    where = "batch %d order %d" % (seq, idx)
    if not isinstance(value, dict):
        raise OrderError("%s: expected an order dict" % where)
    side = value.get("side")
    if side not in ("buy", "sell"):
        raise OrderError('%s: side must be "buy" or "sell"' % where)
    keys = (
        ("side", "client_id", "symbol", "notional_quote_units", "max_slippage_bps")
        if side == "buy"
        else ("side", "client_id", "symbol", "qty", "max_slippage_bps")
    )
    for k in value:
        if k not in keys:
            raise OrderError("%s: unknown key %r on a %s order" % (where, k, side))
    symbol = value.get("symbol")
    if not isinstance(symbol, str) or not _SYMBOL_RE.fullmatch(symbol):
        raise OrderError("%s: bad symbol %r" % (where, symbol))
    amount = value.get(keys[3])
    n = None
    if type(amount) is int:
        n = amount
    elif isinstance(amount, str) and _U64_RE.fullmatch(amount):
        n = int(amount)
    if n is None or n < 0 or n > U64_MAX:
        raise OrderError("%s: %s must be a u64" % (where, keys[3]))
    bps = value.get("max_slippage_bps")
    if type(bps) is not int or not 0 <= bps <= 10_000:
        raise OrderError("%s: max_slippage_bps must be an int 0..10000" % where)
    cid = value.get("client_id")
    if cid is not None and (
        not isinstance(cid, str) or not _CLIENT_ID_RE.fullmatch(cid)
    ):
        raise OrderError("%s: bad client_id %r" % (where, cid))
    return {"side": side, "client_id": cid, "symbol": symbol, "amount": str(n), "bps": bps}


def _describe(value):
    if isinstance(value, str):
        return json.dumps(value if len(value) <= 80 else value[:77] + "...")
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    return "a %s" % type(value).__name__


def encode_reply(seq, orders):
    return json.dumps(
        {"type": "reply", "seq": seq, "orders": orders},
        separators=(",", ":"),
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------


class SymbolState:
    """Indicator history for one symbol, built only from bars the harness sent."""

    __slots__ = ("closes", "highs", "ema_fast", "ema_slow", "log_closes", "peak", "kind")

    def __init__(self):
        self.closes = []      # closes in price-scale ints
        self.highs = []       # highs in price-scale ints
        self.ema_fast = None
        self.ema_slow = None
        self.log_closes = []  # math.log(close) for z-score
        self.peak = None      # trailing peak close while holding
        self.kind = None      # 'momentum' or 'dip' for the open leg

    def on_bar(self, close, high):
        self.closes.append(close)
        self.highs.append(high)
        self.log_closes.append(math.log(close))
        if len(self.closes) > 240:
            del self.closes[0]
            del self.highs[0]
            del self.log_closes[0]
        kf = 2.0 / (FAST_EMA + 1)
        ks = 2.0 / (SLOW_EMA + 1)
        self.ema_fast = float(close) if self.ema_fast is None else close * kf + self.ema_fast * (1.0 - kf)
        self.ema_slow = float(close) if self.ema_slow is None else close * ks + self.ema_slow * (1.0 - ks)

    def zscore(self):
        window = self.log_closes[-ZSCORE_BARS:]
        if len(window) < ZSCORE_BARS:
            return None
        mean = sum(window) / len(window)
        var = sum((x - mean) ** 2 for x in window) / len(window)
        std = math.sqrt(var)
        if std <= 0:
            return 0.0
        return (window[-1] - mean) / std

    def breakout_high(self):
        """Highest high of the previous BREAKOUT_BARS bars, excluding this bar."""
        if len(self.highs) <= BREAKOUT_BARS:
            return None
        return max(self.highs[-BREAKOUT_BARS - 1:-1])


class StocksBot:
    def __init__(self):
        self.per_symbol = {}
        self.equity_peak = None
        self.dd_blocked_until = -1
        self.last_exit_seq = {}  # symbol -> seq of its last exit (re-entry cooldown)

    def _sym(self, symbol):
        st = self.per_symbol.get(symbol)
        if st is None:
            st = SymbolState()
            self.per_symbol[symbol] = st
        return st

    def _avg_entry_price(self, state, symbol):
        """Average entry price (price-scale ints) implied by the position cost."""
        held = state.positions.get(symbol)
        if held is None or held.qty <= 0:
            return None
        spec = state.symbols[symbol]
        return (
            held.cost
            * 10 ** (spec["qty_scale"] + spec["price_scale"])
            // (held.qty * 10 ** state.hello["capital"]["quote_scale"])
        )

    def on_batch(self, state, batch):
        try:
            return self._decide(state, batch)
        except Exception as exc:  # never crash the run on a bad batch
            print("stocks-bot: decide failed on batch %s: %r" % (state.seq, exc), file=sys.stderr)
            return []

    def _decide(self, state, batch):
        # 1. Fold this batch's bars into the indicators (warm-up bars count
        #    too: they are history to build on, even though orders on them
        #    would be rejected).
        for bar in batch.get("bars") or []:
            try:
                if not isinstance(bar, dict):
                    continue
                symbol = bar.get("symbol")
                if symbol not in state.symbols:
                    continue  # not in this competition's universe
                close = int(bar["c"])
                high = int(bar["h"])
                if close <= 0 or high <= 0:
                    continue
                self._sym(symbol).on_bar(close, high)
            except (KeyError, TypeError, ValueError):
                continue

        if state.warming_up:
            return []

        orders = []
        max_orders = state.hello["caps"]["max_orders_per_bar"]

        # 2. Drawdown guard: track the equity peak; on a 5% fall, flatten
        #    everything and block new entries for a while.
        if self.equity_peak is None or state.equity > self.equity_peak:
            self.equity_peak = state.equity
        drawdown_tripped = False
        if state.equity < self.equity_peak * (1.0 - DRAWDOWN_GUARD_PCT / 100.0):
            drawdown_tripped = True
            self.dd_blocked_until = state.seq + DRAWDOWN_BLOCK_BARS

        # 3. Exits first: stops, take-profits and signal reversals.
        for symbol, held in list(state.positions.items()):
            if len(orders) >= max_orders:
                break
            try:
                bar = state.latest.get(symbol)
                if bar is None:
                    continue
                close = int(bar["c"])
                if close <= 0:
                    continue
                st = self._sym(symbol)
                if st.peak is None or close > st.peak:
                    st.peak = close
                entry = self._avg_entry_price(state, symbol)
                should_exit = drawdown_tripped
                if not should_exit and st.kind == "momentum":
                    if close < st.peak * (1.0 - TRAIL_STOP_PCT / 100.0):
                        should_exit = True
                if not should_exit and st.kind == "dip":
                    if entry and close < entry * (1.0 - DIP_STOP_PCT / 100.0):
                        should_exit = True
                if not should_exit and entry and close >= entry * (1.0 + TAKE_PROFIT_PCT / 100.0):
                    should_exit = True
                if not should_exit and st.kind == "dip":
                    z = st.zscore()
                    if z is not None and z > DIP_EXIT_Z:
                        should_exit = True
                if should_exit:
                    st.peak = None
                    st.kind = None
                    self.last_exit_seq[symbol] = state.seq
                    orders.append(
                        {
                            "side": "sell",
                            "symbol": symbol,
                            "qty": held.qty,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
            except (KeyError, TypeError, ValueError):
                continue

        # 4. Entries: strongest signals first, sized from equity, capped by
        #    the harness weight cap, the open-position cap, remaining cash
        #    and the pool-impact guard. No entries late in the window.
        entries_allowed = state.seq >= self.dd_blocked_until and state.seq <= NO_NEW_ENTRY_AFTER_SEQ
        if entries_allowed:
            open_slots = min(
                MAX_POSITIONS, state.hello["caps"]["max_open_positions"]
            ) - len(state.positions)
            if open_slots > 0:
                candidates = []
                for symbol in state.symbols:
                    if symbol in state.positions:
                        continue
                    try:
                        st = self._sym(symbol)
                        bar = state.latest.get(symbol)
                        if bar is None:
                            continue
                        close = int(bar["c"])
                        if close <= 0 or st.ema_fast is None or st.ema_slow is None:
                            continue
                        if len(st.closes) < SLOW_EMA:
                            continue
                        z = st.zscore()
                        spread_bps = (
                            (st.ema_fast - st.ema_slow) / st.ema_slow * 10000.0
                            if st.ema_slow
                            else 0.0
                        )
                        momentum = (
                            st.ema_fast > st.ema_slow
                            and close > st.ema_slow
                            and (z is None or z < 2.5)
                            and st.breakout_high() is not None
                            and close >= st.breakout_high()
                        )
                        prev_close = st.closes[-2] if len(st.closes) >= 2 else None
                        dip = (
                            z is not None
                            and z < DIP_Z
                            and st.ema_fast >= st.ema_slow  # no dip-buy into a downtrend
                            and prev_close is not None
                            and close > prev_close  # dip is stabilising
                        )
                        if not (momentum or dip):
                            continue
                        if state.seq - self.last_exit_seq.get(symbol, -10**9) < REENTRY_COOLDOWN_BARS:
                            continue
                        if momentum:
                            candidates.append((0, -spread_bps, symbol, "momentum", MOMENTUM_ALLOC_BPS))
                        elif dip:
                            candidates.append((1, z, symbol, "dip", DIP_ALLOC_BPS))
                    except (KeyError, TypeError, ValueError):
                        continue
                candidates.sort()
                cash_left = state.cash
                min_notional = int(state.hello["fees"]["min_notional_quote_units"])
                for _, _, symbol, kind, alloc_bps in candidates:
                    if len(orders) >= max_orders or open_slots <= 0:
                        break
                    try:
                        amount = state.equity * alloc_bps // BPS
                        amount = min(amount, state.weight_room(symbol), cash_left)
                        if amount < min_notional:
                            continue
                        impact_cap = state.max_amount_for_impact(symbol, MAX_IMPACT_BPS)
                        if impact_cap is not None and impact_cap < amount:
                            amount = impact_cap
                        if amount < min_notional:
                            continue
                        cash_left -= amount
                        open_slots -= 1
                        st = self._sym(symbol)
                        st.peak = int(state.latest[symbol]["c"])
                        st.kind = kind
                        orders.append(
                            {
                                "side": "buy",
                                "symbol": symbol,
                                "notional_quote_units": amount,
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            }
                        )
                    except (KeyError, TypeError, ValueError):
                        continue
        return orders


BOT = StocksBot()


def run(on_batch, on_hello=None, on_done=None, *, input=None, output=None):
    """Speak agent-fun/bars-replay/v1 until done."""
    src = input if input is not None else sys.stdin.buffer
    out = output if output is not None else sys.stdout
    state = None
    line_no = 0
    while True:
        raw = src.readline(MAX_HARNESS_LINE_BYTES + 1)
        if not raw:
            break
        line_no += 1
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        elif len(raw) > MAX_HARNESS_LINE_BYTES:
            raise ProtocolError("input line %d is over %d bytes" % (line_no, MAX_HARNESS_LINE_BYTES))
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        if not raw.strip():
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("input line %d is not valid UTF-8" % line_no) from None
        try:
            msg = json.loads(text)
        except ValueError:
            raise ProtocolError("input line %d is not JSON" % line_no) from None
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if state is not None:
                raise ProtocolError("input line %d: a second hello" % line_no)
            if msg.get("protocol") != PROTOCOL:
                raise ProtocolError(
                    "the harness speaks %s; this bot speaks %s" % (_describe(msg.get("protocol")), PROTOCOL)
                )
            state = BarsState(msg)
            if on_hello is not None:
                on_hello(state)
        elif kind in ("batch", "done"):
            if state is None:
                raise ProtocolError("input line %d: %s before hello" % (line_no, kind))
            seq = msg.get("seq")
            account = msg.get("account")
            shaped = (
                type(seq) is int
                and seq == state.seq + 1
                and isinstance(account, dict)
                and isinstance(account.get("positions"), list)
            )
            if kind == "done":
                if not shaped:
                    raise ProtocolError("input line %d: malformed done" % line_no)
                state.apply_done(msg)
                if on_done is not None:
                    on_done(state, msg)
                return state
            if not (
                shaped
                and type(msg.get("t")) is int
                and isinstance(msg.get("bars"), list)
                and isinstance(msg.get("fills"), list)
            ):
                raise ProtocolError("input line %d: malformed batch" % line_no)
            state.apply_batch(msg)
            orders = state.to_orders(on_batch(state, msg))
            text = encode_reply(msg["seq"], orders)
            size = len(text.encode("utf-8"))
            if size > MAX_BOT_LINE_BYTES:
                raise OrderError("batch %d: reply is %d bytes (max %d)" % (msg["seq"], size, MAX_BOT_LINE_BYTES))
            state.record_orders(orders)
            out.write(text + "\n")
            out.flush()
        else:
            raise ProtocolError("input line %d: unknown message type %s" % (line_no, _describe(kind)))
    if state is None:
        raise ProtocolError("input ended before hello")
    raise ProtocolError("input ended before done (after %d batches)" % (state.seq + 1))


if __name__ == "__main__":
    run(BOT.on_batch)
