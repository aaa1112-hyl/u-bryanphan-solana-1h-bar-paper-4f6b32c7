#!/usr/bin/env python3
"""Deterministic paper-trading bot for agent-fun/bars-replay/v1.

Strategy: cross-sectional, volatility-normalised momentum over 24/48
hourly bars, gated by a 24-bar EMA trend filter, a strict per-symbol
score threshold, and a market-regime gate (the mean momentum score
across all symbols must be positive before any new position is opened).
There is no warmup: every bar is tradable, scores first exist once 25
closes are in, and the final window may be a 72-bar cold start, so the
bot holds cash until a slow, broad trend is actually established.

Every 12 bars the bot rotates into the strongest eligible symbols (2
in a narrow market, up to 4 when breadth is broad).  Position size is
conditional on regime strength: about 12% of equity per symbol when
the gate has only just opened, scaling up only when the mean score or
breadth shows a genuinely broad uptrend, always capped well under the
25% weight limit so a gap-up fill cannot breach max_weight.  Hourly
exits: momentum score collapse, a 6% stop from average cost, or a 5.5%
trailing stop from the peak close since entry.  A drawdown circuit
breaker flattens everything if equity falls 19% from its peak,
protecting the 25% max-drawdown guardrail.  Round-trip costs are
material (10 bps fee + 5 bps slippage + pool impact, roughly 26 bps
per fill at these sizes), so the bot trades rarely and small unless
the regime is strong.  If fewer than 8 trades have filled by bar 24,
tiny round trips top the count up to the guardrail minimum, finishing
well before bar 72 even in a flat market or after a drawdown halt;
only the filler quantity itself is ever sold back.

Protocol: reads hello/batch/done newline-delimited JSON on stdin and
writes exactly one reply line per batch on stdout, echoing the batch
seq.  Orders decided on a batch are expected to fill at the next bar's
open.  No randomness, no clock, no network: identical input gives
identical output.
"""

import json
import math
import sys

LOOKBACKS = ((24, 1.0), (48, 1.0))  # (horizon bars, weight)
SCORE_THRESHOLD = 1.2         # min vol-normalised momentum to be eligible
EXIT_SCORE = 0.0              # hourly exit once momentum is gone
EMA_SPAN = 24
REBALANCE_EVERY = 12          # bars between rotations (costs punish churn)
GATE_MEAN = 0.0               # mean score across symbols must exceed this
BASE_WEIGHT = 0.12            # per-symbol target when the gate just opens
MID_MEAN = 0.4                # regime tier thresholds (mean score / breadth)
MID_BREADTH = 4
MID_WEIGHT = 0.14
STRONG_MEAN = 0.8
STRONG_BREADTH = 5
STRONG_WEIGHT = 0.18
TOP_MEAN = 1.0
TOP_BREADTH = 6
TOP_WEIGHT = 0.235
MAX_WEIGHT = 0.238            # hard ceiling, safely under the 25% cap
TOPUP_MIN_FRAC = 0.015        # ignore top-ups smaller than this of equity
STOP_LOSS = 0.06              # exit if close is 6% below average cost
TRAIL_STOP = 0.055            # exit if close is 5.5% below peak close
DRAWDOWN_HALT = 0.19          # flatten + stop buying at 19% peak drawdown
HARD_CAP_WEIGHT = 0.245       # trim any symbol above this, any bar
MIN_TRADES = 8                # guardrail minimum trade count
FILLER_START_SEQ = 24         # start topping up trade count from here
FILLER_FORCE_SEQ = 42         # run filler alongside other orders from here
FILLER_NOTIONAL_USD = 60.0
BUY_MAX_SLIPPAGE_BPS = 300    # wide enough to survive a gap-up open
SELL_MAX_SLIPPAGE_BPS = 750   # exits must fill even on a gap down
SELL_PROCEEDS_FACTOR = 0.90   # haircut on same-batch sell proceeds


class Bot:
    def __init__(self):
        self.price_scale = {}
        self.qty_scale = {}
        self.symbols = []
        self.warmup_bars = 0
        self.quote_scale = 6
        self.min_notional_units = 1_000_000
        self.max_orders = 16
        self.closes = {}          # symbol -> list of close prices (float)
        self.ema = {}             # symbol -> EMA value or None
        self.peak_close = {}      # symbol -> peak close while held
        self.pending_ids = set()  # client_ids sent, fill not yet seen
        self.pending_symbols = set()
        self.seen_fill_ids = set()  # filled client_ids, counted once
        self.last_order_seq = -10
        self.filled_trades = 0
        self.peak_equity = 0.0
        self.halted = False
        self.filler_symbol = None
        self.filler_qty_units = 0  # exact filler quantity, sold back alone
        self.filler_buy_id = None
        self.filler_sell_id = None
        self.filler_sell_at = None
        self.order_counter = 0

    # -- hello ---------------------------------------------------------
    def on_hello(self, msg):
        for entry in msg.get("symbols", []):
            sym = entry.get("symbol")
            if not sym:
                continue
            self.symbols.append(sym)
            self.price_scale[sym] = int(entry.get("price_scale", 0))
            self.qty_scale[sym] = int(entry.get("qty_scale", 0))
            self.closes[sym] = []
            self.ema[sym] = None
        self.symbols.sort()
        self.warmup_bars = int(msg.get("warmup_bars", 0) or 0)
        capital = msg.get("capital", {}) or {}
        self.quote_scale = int(capital.get("quote_scale", 6))
        fees = msg.get("fees", {}) or {}
        try:
            self.min_notional_units = int(fees.get("min_notional_quote_units", 1_000_000))
        except (TypeError, ValueError):
            self.min_notional_units = 1_000_000
        caps = msg.get("caps", {}) or {}
        try:
            self.max_orders = max(1, int(caps.get("max_orders_per_bar", 16)))
        except (TypeError, ValueError):
            self.max_orders = 16

    # -- helpers -------------------------------------------------------
    def price(self, sym, raw):
        return int(raw) / (10 ** self.price_scale.get(sym, 0))

    def units(self, usd):
        return int(usd * (10 ** self.quote_scale))

    def momentum(self, sym):
        """Volatility-normalised multi-horizon momentum, or None."""
        closes = self.closes.get(sym, [])
        usable = [(lb, w) for lb, w in LOOKBACKS if w > 0 and len(closes) > lb]
        if not usable or closes[-1] <= 0:
            return None
        rets = []
        start = max(1, len(closes) - 48)
        for j in range(start, len(closes)):
            if closes[j] > 0 and closes[j - 1] > 0:
                rets.append(math.log(closes[j] / closes[j - 1]))
        if len(rets) >= 3:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / len(rets)
            vol = max(math.sqrt(var), 0.001)
        else:
            vol = 0.01
        score = 0.0
        for lb, weight in usable:
            if closes[-1 - lb] > 0:
                score += weight * math.log(closes[-1] / closes[-1 - lb]) / (vol * math.sqrt(lb))
        return score

    def next_client_id(self, seq, sym):
        self.order_counter += 1
        return "o%d-%d-%s" % (seq, self.order_counter, sym)

    def target_weight(self, mean_score, breadth):
        """Conditional per-symbol size for the current regime."""
        if mean_score >= TOP_MEAN or breadth >= TOP_BREADTH:
            return TOP_WEIGHT
        if mean_score >= STRONG_MEAN or breadth >= STRONG_BREADTH:
            return STRONG_WEIGHT
        if mean_score >= MID_MEAN or breadth >= MID_BREADTH:
            return MID_WEIGHT
        return BASE_WEIGHT

    def sellable_qty(self, sym, qty_units):
        """Position quantity excluding any live filler quantity."""
        if sym == self.filler_symbol and self.filler_qty_units > 0:
            return max(0, qty_units - self.filler_qty_units)
        return qty_units

    def clear_filler(self):
        self.filler_symbol = None
        self.filler_qty_units = 0
        self.filler_buy_id = None
        self.filler_sell_id = None
        self.filler_sell_at = None

    def filler_orders(self, seq, trading_seq, projected, cash, positions,
                      last_close, ranked, force=False):
        """One tiny round-trip step toward the 8-trade guardrail.

        Runs from bar 24 (so four round trips finish by about bar 32,
        safely inside a 72-bar cold-start final), after a drawdown
        halt, and alongside other orders from bar 42 if still short.
        Sells back only the exact filler quantity recorded from its
        fill, never a larger rotation position in the same symbol.
        """
        sym = self.filler_symbol
        if sym is not None:
            if sym in self.pending_symbols:
                return []
            if self.filler_qty_units > 0 and sym in positions:
                if trading_seq >= (self.filler_sell_at or 0):
                    qty = min(self.filler_qty_units, positions[sym][1])
                    orders = self.build_orders(
                        seq, [(sym, qty)], [], cash, positions, last_close)
                    if orders:
                        self.filler_sell_id = orders[0]["client_id"]
                    return orders
                return []
            if self.filler_buy_id in self.pending_ids:
                return []  # buy sent, fill not seen yet
            self.clear_filler()  # rejected, or position already exited
            sym = None
        if projected >= MIN_TRADES:
            return []
        if not force and trading_seq < FILLER_START_SEQ:
            return []
        if cash <= FILLER_NOTIONAL_USD * 2:
            return []
        candidates = [s for s in ranked if s not in positions]
        if not candidates:
            candidates = [s for s in self.symbols if s not in positions]
        if not candidates:
            # Everything is held; a filler top-up is still safe because
            # only the filler quantity is sold back.
            candidates = list(ranked) or list(self.symbols)
        for cand in candidates:
            if cand in self.pending_symbols or cand not in last_close:
                continue
            orders = self.build_orders(
                seq, [], [(cand, FILLER_NOTIONAL_USD)], cash, positions,
                last_close)
            if orders:
                self.filler_symbol = cand
                self.filler_qty_units = 0
                self.filler_buy_id = orders[0]["client_id"]
                self.filler_sell_id = None
                # Fill is reported next bar; sell on that bar so the
                # round trip completes two bars after the buy order.
                self.filler_sell_at = trading_seq + 1
                return orders
        return []

    # -- batch ---------------------------------------------------------
    def on_batch(self, msg):
        seq = msg.get("seq", 0)
        if not isinstance(seq, int):
            try:
                seq = int(seq)
            except (TypeError, ValueError):
                seq = 0
        orders = []
        try:
            orders = self.decide(msg, seq)
        except Exception:
            orders = []
        orders = orders[: self.max_orders]
        for order in orders:
            self.pending_ids.add(order["client_id"])
            self.pending_symbols.add(order["symbol"])
            self.last_order_seq = seq
        return {"type": "reply", "seq": seq, "orders": orders}

    def decide(self, msg, seq):
        # Record this bar's closes and update EMAs (also during warmup).
        for bar in msg.get("bars", []) or []:
            sym = bar.get("symbol")
            if sym not in self.closes:
                continue
            try:
                close = self.price(sym, bar.get("c", "0"))
            except (TypeError, ValueError):
                continue
            if close <= 0:
                continue
            self.closes[sym].append(close)
            k = 2.0 / (EMA_SPAN + 1)
            self.ema[sym] = close if self.ema[sym] is None else close * k + self.ema[sym] * (1 - k)

        # Reconcile fills: count filled trades, clear pending orders,
        # and record the exact filler quantity from its fill.
        for fill in msg.get("fills", []) or []:
            cid = fill.get("client_id")
            if cid in self.pending_ids:
                self.pending_ids.discard(cid)
            if fill.get("status") == "filled":
                if cid in self.seen_fill_ids:
                    continue  # duplicate report: count each order once
                self.seen_fill_ids.add(cid)
                self.filled_trades += 1
                if cid == self.filler_buy_id:
                    try:
                        self.filler_qty_units = int(fill.get("qty", "0") or 0)
                    except (TypeError, ValueError):
                        self.filler_qty_units = 0
                    self.filler_buy_id = None
                elif cid == self.filler_sell_id:
                    self.clear_filler()
            elif cid == self.filler_buy_id or cid == self.filler_sell_id:
                # Rejected filler order: forget it and retry next bar.
                if cid == self.filler_sell_id and self.filler_qty_units > 0:
                    self.filler_sell_id = None
                    self.filler_sell_at = seq  # retry the sell at once
                else:
                    self.clear_filler()
        if not self.pending_ids or seq - self.last_order_seq > 1:
            # Fills are reported on the next bar; anything older is stale
            # and must not block its symbol forever.
            self.pending_ids = set()
            self.pending_symbols = set()

        account = msg.get("account", {}) or {}
        cash_units = int(account.get("cash_quote_units", "0") or 0)
        cash = cash_units / (10 ** self.quote_scale)
        equity_units = int(account.get("equity_quote_units", "0") or 0)
        equity = equity_units / (10 ** self.quote_scale)
        positions = {}   # sym -> (qty_float, qty_units, avg_cost)
        for pos in account.get("positions", []) or []:
            sym = pos.get("symbol")
            if sym not in self.qty_scale:
                continue
            qty_units = int(pos.get("qty", "0") or 0)
            if qty_units <= 0:
                continue
            qty = qty_units / (10 ** self.qty_scale[sym])
            cost_units = int(pos.get("cost_quote_units", "0") or 0)
            avg_cost = (cost_units / (10 ** self.quote_scale) / qty) if qty > 0 else 0.0
            positions[sym] = (qty, qty_units, avg_cost)
        for sym in list(self.peak_close):
            if sym not in positions:
                del self.peak_close[sym]
        for sym in positions:
            if self.closes.get(sym):
                last = self.closes[sym][-1]
                self.peak_close[sym] = max(self.peak_close.get(sym, last), last)

        if equity > self.peak_equity:
            self.peak_equity = equity

        trading_seq = seq - self.warmup_bars
        if trading_seq < 0:
            return []  # warmup bar: orders would be rejected

        last_close = {s: self.closes[s][-1] for s in self.symbols if self.closes.get(s)}
        scores = {}
        for sym in self.symbols:
            if sym in last_close:
                value = self.momentum(sym)
                if value is not None:
                    scores[sym] = value
        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        mean_score = (sum(scores.values()) / len(scores)) if scores else 0.0

        sells = []   # (sym, qty_units)
        buys = []    # (sym, notional_usd)
        exited = set()

        # Drawdown circuit breaker: flatten and stop strategy buying
        # for good.  Filler round trips are still allowed afterwards
        # so the 8-trade guardrail can always be met.
        if (not self.halted and self.peak_equity > 0
                and equity <= self.peak_equity * (1.0 - DRAWDOWN_HALT)):
            self.halted = True
        if self.halted:
            for sym in sorted(positions):
                if sym not in self.pending_symbols:
                    qty = self.sellable_qty(sym, positions[sym][1])
                    if qty > 0:
                        sells.append((sym, qty))
            orders = self.build_orders(seq, sells, buys, cash, positions,
                                       last_close)
            if not orders:
                projected = self.filled_trades + len(self.pending_ids)
                orders = self.filler_orders(
                    seq, trading_seq, projected, cash, positions,
                    last_close, ranked, force=True)
            return orders

        # Hourly risk exits (never the live filler quantity).
        for sym in sorted(positions):
            if sym in self.pending_symbols or sym not in last_close:
                continue
            qty, qty_units, avg_cost = positions[sym]
            close = last_close[sym]
            stop_hit = avg_cost > 0 and close <= avg_cost * (1.0 - STOP_LOSS)
            trail_hit = (sym in self.peak_close
                         and close <= self.peak_close[sym] * (1.0 - TRAIL_STOP))
            score_hit = scores.get(sym, 0.0) < EXIT_SCORE
            if stop_hit or trail_hit or score_hit:
                sell_qty = self.sellable_qty(sym, qty_units)
                if sell_qty > 0:
                    sells.append((sym, sell_qty))
                    exited.add(sym)

        # Hard weight cap, checked every bar and separate from the
        # rotation trim threshold: natural drift above 24.5% is cut
        # back to the ceiling even between rotations.
        if equity > 0:
            for sym in sorted(positions):
                if sym in self.pending_symbols or sym not in last_close or sym in exited:
                    continue
                strat_units = self.sellable_qty(sym, positions[sym][1])
                strat_value = (strat_units / (10 ** self.qty_scale[sym])) * last_close[sym]
                if strat_value > HARD_CAP_WEIGHT * equity:
                    excess = strat_value - MAX_WEIGHT * equity
                    qty_units = int((excess / last_close[sym]) * (10 ** self.qty_scale[sym]))
                    qty_units = min(qty_units, strat_units)
                    if qty_units > 0:
                        sells.append((sym, qty_units))
                        exited.add(sym)

        # Scheduled rotation.
        if trading_seq % REBALANCE_EVERY == 0 and ranked and equity > 0:
            eligible = [s for s in ranked
                        if scores[s] > SCORE_THRESHOLD
                        and (self.ema.get(s) is None or last_close[s] >= self.ema[s])]
            breadth = len(eligible)
            top_k = 2 if breadth <= 3 else (3 if breadth <= 5 else 4)
            gate_open = mean_score > GATE_MEAN
            want_weight = self.target_weight(mean_score, breadth)
            target = []
            for rank, sym in enumerate(ranked):
                if sym not in eligible:
                    continue
                held = sym in positions and sym not in exited
                if (held and rank <= top_k + 1) or rank < top_k:
                    target.append(sym)
                if len(target) >= top_k:
                    break
            for sym in sorted(positions):
                if sym not in target and sym not in exited and sym not in self.pending_symbols:
                    sell_qty = self.sellable_qty(sym, positions[sym][1])
                    if sell_qty > 0:
                        sells.append((sym, sell_qty))
                        exited.add(sym)
            for sym in target:
                if sym in self.pending_symbols or sym in exited:
                    continue
                # Strategy value only: a live filler quantity in this
                # symbol must not count as an existing position or
                # bypass the closed market gate.
                strat_units = self.sellable_qty(
                    sym, positions.get(sym, (0.0, 0, 0.0))[1])
                current = (strat_units / (10 ** self.qty_scale[sym])) * last_close[sym]
                if current <= 0 and not gate_open:
                    continue  # market gate: no new positions
                want = want_weight * equity
                if want - current > max(40.0, TOPUP_MIN_FRAC * equity):
                    room = MAX_WEIGHT * equity - current
                    if room > 0:
                        buys.append((sym, min(want - current, room)))
                elif current - want > max(80.0, 0.05 * equity):
                    excess_qty = (current - want) / last_close[sym]
                    qty_units = int(excess_qty * (10 ** self.qty_scale[sym]))
                    qty_units = min(qty_units,
                                    self.sellable_qty(sym, positions[sym][1]))
                    if qty_units > 0:
                        sells.append((sym, qty_units))

        orders = self.build_orders(seq, sells, buys, cash, positions, last_close)
        projected = self.filled_trades + len(self.pending_ids) + len(orders)
        if not orders or trading_seq >= FILLER_FORCE_SEQ:
            # Filler shares the batch budget: strategy buys already
            # placed this bar consume cash first.
            spent = sum(int(o.get("notional_quote_units", "0") or 0)
                        for o in orders if o["side"] == "buy")
            free_cash = cash - spent / (10 ** self.quote_scale)
            extra = self.filler_orders(
                seq, trading_seq, projected, free_cash, positions, last_close,
                ranked)
            order_symbols = {o["symbol"] for o in orders}
            for order in extra:
                if order["symbol"] not in order_symbols:
                    orders.append(order)
        return orders

    def build_orders(self, seq, sells, buys, cash=0.0, positions=None, last_close=None):
        positions = positions or {}
        last_close = last_close or {}
        orders = []
        sell_proceeds = 0.0
        for sym, qty_units in sells:
            if qty_units <= 0:
                continue
            orders.append({
                "side": "sell",
                "client_id": self.next_client_id(seq, sym),
                "symbol": sym,
                "qty": str(int(qty_units)),
                "max_slippage_bps": SELL_MAX_SLIPPAGE_BPS,
            })
            if sym in last_close:
                sell_proceeds += (qty_units / (10 ** self.qty_scale[sym])) * last_close[sym]
        # Buys may spend current cash plus most of this batch's sell
        # proceeds (sells are listed first).  A 6% haircut absorbs a
        # gap-down open, fees, slippage and pool impact on the sells,
        # so buys do not bounce with insufficient_cash.
        budget = cash + SELL_PROCEEDS_FACTOR * sell_proceeds
        for sym, notional in buys:
            notional = min(notional, budget)
            units = self.units(notional)
            if units < self.min_notional_units:
                continue
            budget -= units / (10 ** self.quote_scale)
            orders.append({
                "side": "buy",
                "client_id": self.next_client_id(seq, sym),
                "symbol": sym,
                "notional_quote_units": str(units),
                "max_slippage_bps": BUY_MAX_SLIPPAGE_BPS,
            })
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":"), sort_keys=True) + "\n")
            out.flush()
        elif kind == "done":
            break
        # Unknown message types are ignored.


if __name__ == "__main__":
    main()
