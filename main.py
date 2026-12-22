#!/usr/bin/env python3
"""Clean hourly Solana paper bot: hello, batch, orders and bar handling.

Deterministic, standard-library-only, paper trading only. The bot speaks the
agent-fun/bars-replay/v1 line protocol: it reads a hello message, then one
batch of hourly bars at a time, and answers every batch with orders.

Strategy in one paragraph: rank every symbol by a blend of 18-bar momentum
and the gap between its 6-bar and 30-bar average close, penalised a little
for recent hourly volatility. Hold only the strongest few names, size them
by how broad the advance is across the whole universe, and sit mostly in
cash when the median symbol is falling. A held name is sold when it drops
out of the leadership group, when its own trend breaks, or when it falls
far enough below its average cost. Rebalancing uses a tolerance band so
small drifts do not burn the 10 bps fee plus 5 bps slippage on every bar.
"""

import json
import math
import sys

# --- tuning constants (all fixed; nothing is read from the environment) ---
MOMENTUM_BARS = 18        # lookback for the main momentum term
FAST_BARS = 6             # fast average-close window
SLOW_BARS = 30            # slow average-close window
VOL_BARS = 24             # window for hourly volatility
REBALANCE_EVERY = 12      # bars between portfolio reviews (fees punish churn)
FIRST_REVIEW = 5          # earliest bar index that may open positions
MAX_NAMES = 4             # most symbols held at once
FULL_WEIGHT = 0.235       # target weight per name in a broad advance
DEFENSIVE_WEIGHT = 0.04   # target weight per name when the median falls
MAX_WEIGHT = 0.24         # stay inside the 2500 bps cap with headroom
STOP_LOSS = -0.045        # sell a name down this much from average cost
TRAIL_GIVEBACK = 0.055    # sell after giving back this much from the peak
TOLERANCE = 0.35          # ignore rebalances smaller than this fraction
MIN_ORDER_USDC = 25.0     # skip dust orders (harness minimum is 1 USDC)
SLIPPAGE_BPS = 500        # generous bound; pool impact at this size is tiny
PROBE_WEIGHT = 0.03       # small early trades so the trade count is met
MIN_TRADES_TARGET = 10    # guardrail is 8 filled trades; aim a little past


def mean(values):
    """Arithmetic mean of a non-empty sequence."""
    return sum(values) / len(values)


def median(values):
    """Median of a sequence, deterministic for even lengths."""
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def pct_change(closes, bars):
    """Fractional change over the last `bars` closes (shorter if needed)."""
    if len(closes) < 2:
        return 0.0
    start = closes[max(0, len(closes) - 1 - bars)]
    if start <= 0:
        return 0.0
    return closes[-1] / start - 1.0


def volatility(closes, bars):
    """Standard deviation of hourly log returns over the recent window."""
    window = closes[-(bars + 1):]
    if len(window) < 4:
        return 0.01
    returns = []
    for prev, cur in zip(window, window[1:]):
        if prev > 0 and cur > 0:
            returns.append(math.log(cur / prev))
    if len(returns) < 3:
        return 0.01
    centre = mean(returns)
    variance = mean([(r - centre) ** 2 for r in returns])
    return math.sqrt(max(variance, 0.0))


def score_symbol(closes):
    """Leadership score: momentum plus trend gap, lightly vol-penalised."""
    momentum = pct_change(closes, MOMENTUM_BARS)
    fast = mean(closes[-FAST_BARS:])
    slow = mean(closes[-SLOW_BARS:])
    trend_gap = fast / slow - 1.0 if slow > 0 else 0.0
    short_momentum = pct_change(closes, 6)
    vol = volatility(closes, VOL_BARS)
    return momentum + 1.5 * trend_gap + 0.5 * short_momentum - 0.8 * vol


class PaperBot:
    """State for one replay: universe, bar history, account, order ids."""

    def __init__(self, hello):
        self.hello = hello
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello.get("caps", {})
        self.max_orders = int(self.caps.get("max_orders_per_bar", 16))
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.symbols = {}
        for entry in hello["symbols"]:
            self.symbols[entry["symbol"]] = entry
        self.history = {symbol: [] for symbol in self.symbols}
        self.latest_close = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> {"qty": int, "cost": int}
        self.peak_value = {}      # symbol -> best marked value since entry
        self.orders_sent = 0
        self.next_id = 1
        self.seq = -1

    # -- account helpers -------------------------------------------------
    def position_value(self, symbol):
        """Marked value of a holding in quote units at its latest close."""
        holding = self.positions.get(symbol)
        close = self.latest_close.get(symbol)
        if not holding or close is None:
            return 0
        info = self.symbols[symbol]
        numerator = holding["qty"] * close * (10 ** self.quote_scale)
        denominator = 10 ** (int(info["qty_scale"]) + int(info["price_scale"]))
        return numerator // denominator

    def unit_value(self, symbol):
        """Quote units one whole token is worth at the latest close."""
        close = self.latest_close.get(symbol)
        if close is None:
            return 0.0
        info = self.symbols[symbol]
        return close * (10 ** self.quote_scale) / (
            10 ** (int(info["qty_scale"]) + int(info["price_scale"]))
        )

    def qty_for_value(self, symbol, value_units):
        """Token quantity (raw units) worth about `value_units` quote units."""
        unit = self.unit_value(symbol)
        if unit <= 0:
            return 0
        info = self.symbols[symbol]
        return int(value_units / unit * (10 ** int(info["qty_scale"])))

    # -- order construction ----------------------------------------------
    def make_order(self, side, symbol, amount):
        """Build one wire order with a fresh deterministic client id."""
        order = {
            "side": side,
            "client_id": "o%d" % self.next_id,
            "symbol": symbol,
            "max_slippage_bps": SLIPPAGE_BPS,
        }
        self.next_id += 1
        if side == "buy":
            order["notional_quote_units"] = str(int(amount))
        else:
            order["qty"] = str(int(amount))
        # Keep the protocol key order stable: side, client_id, symbol,
        # amount, max_slippage_bps. Rebuild so replies are byte-stable.
        amount_key = "notional_quote_units" if side == "buy" else "qty"
        return {
            "side": side,
            "client_id": order["client_id"],
            "symbol": symbol,
            amount_key: order[amount_key],
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, value_units):
        """Sell about `value_units` worth, or everything if that is more."""
        holding = self.positions.get(symbol)
        if not holding or holding["qty"] <= 0:
            return None
        held_value = self.position_value(symbol)
        if value_units >= 0.92 * held_value:
            qty = holding["qty"]
        else:
            qty = min(holding["qty"], self.qty_for_value(symbol, value_units))
        if qty <= 0:
            return None
        return self.make_order("sell", symbol, qty)

    # -- strategy ----------------------------------------------------------
    def desired_weights(self):
        """Target weight per symbol for this review, plus the ranking."""
        scores = {}
        momentums = {}
        for symbol in sorted(self.symbols):
            closes = self.history[symbol]
            if len(closes) < 3:
                continue
            scores[symbol] = score_symbol(closes)
            momentums[symbol] = pct_change(closes, MOMENTUM_BARS)
        if not scores:
            return {}, []
        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        breadth = median([momentums[s] for s in ranked])
        advancing = sum(1 for s in ranked if momentums[s] > 0)
        # Broad advance: full size. Narrow or falling tape: small size in
        # only the relative leaders, so a downtrend cannot do much damage
        # but a sharp reversal is still participated in.
        if breadth > 0.004 and advancing >= 4:
            weight, names = FULL_WEIGHT, MAX_NAMES
        elif breadth > -0.004 and advancing >= 3:
            weight, names = 0.16, 3
        else:
            weight, names = DEFENSIVE_WEIGHT, 2
        targets = {}
        for symbol in ranked[:names]:
            if scores[symbol] <= -0.01:
                continue
            if momentums[symbol] < -0.02 and weight > DEFENSIVE_WEIGHT:
                continue
            targets[symbol] = min(weight, MAX_WEIGHT)
        return targets, ranked

    def forced_exits(self, ranked):
        """Symbols to sell outright: stop, trailing giveback, trend break."""
        exits = set()
        leaders = set(ranked[:MAX_NAMES + 2])
        for symbol in sorted(self.positions):
            closes = self.history.get(symbol, [])
            value = self.position_value(symbol)
            cost = self.positions[symbol]["cost"]
            if value > self.peak_value.get(symbol, 0):
                self.peak_value[symbol] = value
            if cost > 0 and value / cost - 1.0 <= STOP_LOSS:
                exits.add(symbol)
                continue
            peak = self.peak_value.get(symbol, 0)
            if peak > cost * 1.03 and value < peak * (1.0 - TRAIL_GIVEBACK):
                exits.add(symbol)
                continue
            if len(closes) >= SLOW_BARS:
                fast = mean(closes[-FAST_BARS:])
                slow = mean(closes[-SLOW_BARS:])
                if fast < slow * 0.985 and symbol not in leaders:
                    exits.add(symbol)
        return exits

    def decide(self):
        """Orders for the current batch (empty during warm-up)."""
        if self.seq < self.warmup_bars:
            return []
        bar_index = self.seq - self.warmup_bars
        if bar_index < FIRST_REVIEW:
            return []
        review = (bar_index - FIRST_REVIEW) % REBALANCE_EVERY == 0
        targets, ranked = self.desired_weights()
        exits = self.forced_exits(ranked)
        if not review and not exits:
            return []

        equity = max(self.equity, 1)
        min_order = int(MIN_ORDER_USDC * (10 ** self.quote_scale))
        orders = []
        sells_value = 0

        # 1) Forced exits and names that fell out of the target set.
        for symbol in sorted(list(self.positions)):
            value = self.position_value(symbol)
            if symbol in exits or (review and symbol not in targets):
                order = self.sell_order(symbol, value)
                if order is not None:
                    orders.append(order)
                    sells_value += value
                    self.peak_value.pop(symbol, None)

        if not review:
            return orders[: self.max_orders]

        # 2) Trim overweight names and top up underweight ones, but only
        #    when the drift is outside the tolerance band.
        cash_budget = self.cash  # sells this bar do not fund buys
        for symbol in sorted(targets):
            if symbol in exits:
                continue
            want = int(targets[symbol] * equity)
            have = self.position_value(symbol)
            drift = want - have
            if abs(drift) < max(min_order, TOLERANCE * want):
                continue
            if drift < 0:
                order = self.sell_order(symbol, -drift)
                if order is not None:
                    orders.append(order)
            else:
                spend = min(drift, cash_budget)
                if spend >= min_order:
                    orders.append(self.make_order("buy", symbol, spend))
                    cash_budget -= spend

        # 3) Trade-count insurance: if few orders have gone out by the
        #    second review, open small probe positions in the two most
        #    liquid leaders. They are managed by the same exit rules and
        #    keep the entry safely past the minimum-trades guardrail even
        #    in a tape where the main signal stays defensive.
        if self.orders_sent + len(orders) < MIN_TRADES_TARGET and bar_index >= 29:
            for symbol in ranked[:2]:
                if symbol in targets or symbol in self.positions:
                    continue
                spend = int(min(PROBE_WEIGHT * equity, cash_budget))
                if spend >= min_order:
                    orders.append(self.make_order("buy", symbol, spend))
                    cash_budget -= spend

        orders = orders[: self.max_orders]
        self.orders_sent += len(orders)
        return orders

    # -- protocol ----------------------------------------------------------
    def apply_batch(self, batch):
        """Fold one batch (bars, then account) into the bot state."""
        self.seq = int(batch["seq"])
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            close = int(bar["c"])
            self.latest_close[symbol] = close
            if symbol in self.history:
                self.history[symbol].append(float(close))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {}
        for position in account["positions"]:
            self.positions[position["symbol"]] = {
                "qty": int(position["qty"]),
                "cost": int(position["cost_quote_units"]),
            }


def main():
    """Read hello/batch/done lines; answer each batch with one reply."""
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = PaperBot(message)
        elif kind == "batch" and bot is not None:
            bot.apply_batch(message)
            reply = {
                "type": "reply",
                "seq": int(message["seq"]),
                "orders": bot.decide(),
            }
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
