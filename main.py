#!/usr/bin/env python3
"""Solana 1H paper-trading bot for the agent-fun/bars-replay/v1 protocol.

Hello / batch / orders, one JSON line at a time: each batch carries the
latest hourly bar per symbol and the paper account; we reply with orders
that fill at the next bar's open.  Paper money only.

Strategy (deterministic, stdlib only):
  * Keep the close history of every symbol.
  * Every REBALANCE_EVERY bars (once a short history exists) score each
    symbol by volatility-adjusted momentum: a blend of 6h and 18h log
    returns divided by recent hourly volatility, requiring the fast
    momentum and the price-vs-EMA12 trend to both be positive.
  * Hold the top few scorers at near-equal target weights, capped safely
    below the 25% max-weight cap; scale gross exposure down when the
    median symbol's 12h momentum is negative (cash beats buy-and-hold in
    a falling tape), keep a cash buffer always.
  * Between rebalances, walk toward the target weights each bar: sells
    first (their proceeds cannot fund buys in the same reply, so rotated
    buys land next bar), buys only from cash on hand, and only when the
    gap exceeds a band so fees/slippage are not churned away.
  * Risk exits: cut a position down 8% from cost, or down 9% from its
    peak close while fast momentum is negative.
"""
import json
import math
import sys

REBALANCE_EVERY = 6       # bars between target recomputations
MIN_HISTORY = 8           # bars of history before first entry
TOP_N = 4                  # max names held from the ranking
MAX_WEIGHT = 0.235         # per-name target cap (cap is 0.25)
CASH_BUFFER = 0.04         # fraction of equity always left in cash
BAND = 0.035               # min |target-current| (of equity) to trade
STOP_LOSS = 0.08           # exit if value < cost * (1 - STOP_LOSS)
TRAIL_STOP = 0.09          # exit if close < peak * (1 - TRAIL_STOP) & mom6 < 0
MAX_SLIPPAGE_BPS = 300     # generous vs 5bps model + tiny impact at our size


def ema(values, span):
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def log_return(closes, hours):
    if len(closes) <= hours:
        hours = len(closes) - 1
    if hours < 1 or closes[-1 - hours] <= 0:
        return 0.0
    return math.log(closes[-1] / closes[-1 - hours])


def hourly_vol(closes, window=18):
    rets = []
    tail = closes[-(window + 1):]
    for a, b in zip(tail, tail[1:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {sym: [] for sym in self.symbols}
        self.latest = {}
        self.targets = {}          # symbol -> target weight of equity
        self.peaks = {}            # symbol -> peak close since held
        self.order_seq = 0
        self.filled = 0

    # -- account helpers -------------------------------------------------
    def position_value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty <= 0:
            return 0
        s = self.symbols[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            s["qty_scale"] + s["price_scale"])

    def qty_for_value(self, symbol, value):
        bar = self.latest.get(symbol)
        if bar is None or value <= 0:
            return 0
        s = self.symbols[symbol]
        return value * 10 ** (s["qty_scale"] + s["price_scale"]) // (
            int(bar["c"]) * 10 ** self.quote_scale)

    # -- ranking ----------------------------------------------------------
    def recompute_targets(self):
        scored = []
        mom12_all = []
        for sym in sorted(self.closes):
            closes = self.closes[sym]
            if len(closes) < MIN_HISTORY:
                continue
            mom6 = log_return(closes, 6)
            mom12 = log_return(closes, 12)
            mom18 = log_return(closes, 18)
            mom12_all.append(mom12)
            vol = hourly_vol(closes)
            trend = closes[-1] / ema(closes[-24:], 12) - 1.0
            # Volatility-adjusted momentum; penalise wild names so a meme
            # spike does not crowd out steadier trends.
            score = (0.55 * mom6 + 0.45 * mom18) / (vol * 3.0 + 0.01)
            # Require agreement across horizons: a lone 6h pop inside a
            # falling 12h tape is a bounce to fade, not a trend to ride.
            if mom6 > 0.001 and trend > 0 and score > 0.05:
                scored.append((score, sym))
        scored.sort(reverse=True)
        picks = [sym for _, sym in scored[:TOP_N]]
        # Hysteresis: a name already targeted that still qualifies keeps
        # its slot over a marginally higher scorer, cutting rotation fees.
        qualified = {sym for _, sym in scored}
        for sym in sorted(self.targets):
            if sym in qualified and sym not in picks and len(picks) < TOP_N:
                picks.append(sym)

        if mom12_all:
            ordered = sorted(mom12_all)
            median12 = ordered[len(ordered) // 2]
        else:
            median12 = 0.0
        if median12 > 0.005:
            gross = 1.0 - CASH_BUFFER
        elif median12 > -0.01:
            gross = 0.62
        else:
            gross = 0.34
        self.targets = {}
        if picks:
            each = min(gross / len(picks), MAX_WEIGHT)
            for sym in picks:
                self.targets[sym] = each

    # -- per-batch decision ----------------------------------------------
    def on_batch(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                self.closes[sym].append(float(int(bar["c"])))
                self.latest[sym] = bar
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
        seq = batch["seq"]
        if seq < self.warmup:
            return []
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        if equity <= 0:
            return []
        positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                     for p in account["positions"]}

        for sym in positions:
            if sym in self.closes and self.closes[sym]:
                peak = self.peaks.get(sym, 0.0)
                self.peaks[sym] = max(peak, self.closes[sym][-1])
        for sym in list(self.peaks):
            if sym not in positions:
                del self.peaks[sym]

        if seq % REBALANCE_EVERY == 0 or (not self.targets and not positions):
            self.recompute_targets()

        orders = []

        def add(order):
            if len(orders) < self.max_orders:
                self.order_seq += 1
                order["client_id"] = "o%d" % self.order_seq
                order["max_slippage_bps"] = MAX_SLIPPAGE_BPS
                orders.append(order)

        # 1) Risk exits and sells toward target (incl. names dropped).
        sold = set()
        for sym in sorted(positions):
            qty, cost = positions[sym]
            value = self.position_value(sym, qty)
            closes = self.closes.get(sym, [])
            stop = cost > 0 and value < cost * (1.0 - STOP_LOSS)
            trail = (closes and sym in self.peaks
                     and closes[-1] < self.peaks[sym] * (1.0 - TRAIL_STOP)
                     and log_return(closes, 6) < 0)
            target_value = self.targets.get(sym, 0.0) * equity
            if stop or trail:
                add({"side": "sell", "symbol": sym, "qty": str(qty)})
                sold.add(sym)
            elif value - target_value > BAND * equity:
                excess = value - target_value
                sell_qty = min(qty, self.qty_for_value(sym, int(excess)))
                if sell_qty > 0 and excess >= self.min_notional:
                    add({"side": "sell", "symbol": sym, "qty": str(sell_qty)})
                    sold.add(sym)

        # 2) Buys toward target from cash on hand (sell proceeds land
        #    next bar; the persistent target picks them up then).
        spendable = cash - int(CASH_BUFFER * equity)
        for sym in sorted(self.targets, key=lambda s: -self.targets[s]):
            if sym in sold or spendable < self.min_notional:
                continue
            qty = positions.get(sym, (0, 0))[0]
            value = self.position_value(sym, qty)
            gap = self.targets[sym] * equity - value
            if gap <= BAND * equity:
                continue
            spend = int(min(gap, spendable,
                            MAX_WEIGHT * equity - value))
            if spend >= self.min_notional:
                add({"side": "buy", "symbol": sym,
                     "notional_quote_units": str(spend)})
                spendable -= spend
        return orders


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
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot else []
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
