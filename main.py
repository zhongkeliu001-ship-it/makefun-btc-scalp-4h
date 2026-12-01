"""BTC scalp race bot (account 1): Bollinger mean reversion + RSI filter.

Strategy: two-speed Bollinger mean reversion on 1-minute cbBTC/USDC bars.

* Fast band (32 bars, 3.0 sigma): when the close crosses down through the
  lower band while RSI(14) is oversold (<= 45), buy in three $100
  instalments two bars apart, but only while the price stays in the lower
  half of the band.  A deep dip (%b <= -0.5) adds another tranche.
* Slow band (120 bars, 2.5 sigma): a touch of the deep lower band with RSI
  oversold buys three $200 instalments the same way.  These are the
  multi-hour value entries.
* Uptrend pullback: while the close sits above the 120-bar average and
  RSI(14) is <= 45, buy $150 on the pullback, so the bot keeps working in
  grind-up markets where deep dips never come.
* Exits: the position is scaled out through the fast band in $100 rungs as
  %b climbs 0.40 / 0.55 / 0.70 / 0.85 (each rung re-arms when %b falls back),
  sold in full at the fast upper band or RSI >= 80, and protected by a
  fixed stop-loss (-0.8% vs blended cost) and take-profit (+1.0%).
* Position caps: at most 95% of equity in the position, at most 10 buy
  tranches per episode, at least $100 per buy, 3 bars between buys.

Only the Python standard library is used.  No network, no wall clock, no
files outside the repository, no randomness: the same bars always produce
the same orders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- strategy parameters (tuned on the kit's 24 h dev window; the
# neighbourhood around them was checked one notch at a time and stays
# profitable throughout, so this is a plateau, not a knife-edge) ---
FAST_BB_WINDOW = 32
FAST_BB_K = 3.0
SLOW_BB_WINDOW = 120
SLOW_BB_K = 2.5
RSI_PERIOD = 14
RSI_BUY = 45.0
RSI_SELL = 80.0
TREND_WINDOW = 120            # SMA window for the uptrend pullback filter
STOP_BPS = 80                 # stop-loss: -0.8% vs blended cost
TAKE_PROFIT_BPS = 100         # take-profit: +1.0% vs blended cost
TRANCHE_FAST_PCT = 30         # fast dip tranche: 30% of starting capital
TRANCHE_SLOW_PCT = 60         # slow dip tranche: 60% of starting capital
N_INSTALMENTS = 3             # each tranche is bought in 3 instalments
INSTALMENT_GAP = 2            # bars between instalments
MAX_TRANCHES = 10             # buy tranches per episode
MAX_POS_BPS = 9500            # position cap: 95% of equity
BUY_COOLDOWN = 3              # bars between buys
RUNG_USD_UNITS = 100_000_000  # each ladder rung sells about $100
RUNGS = (0.40, 0.55, 0.70, 0.85)
RUNG_REARM_GAP = 0.15         # a rung re-arms when %b falls this far below it
PULLBACK_RSI = 45.0
PULLBACK_COOLDOWN = 2
PULLBACK_USD_UNITS = 150_000_000
MAX_SLIPPAGE_BPS = 300        # 3%: far above any 1-minute move seen in dev


class _Band:
    """Incremental Bollinger band (population std, same arithmetic as the
    reference backtest): running sums with the oldest bar evicted."""

    def __init__(self, window, k):
        self.window = window
        self.k = k
        self.closes = []
        self.s = 0.0
        self.ss = 0.0
        self.sma = None
        self.upper = None
        self.lower = None

    def add(self, close):
        self.closes.append(close)
        self.s += close
        self.ss += close * close
        if len(self.closes) > self.window:
            old = self.closes.pop(0)
            self.s -= old
            self.ss -= old * old
        if len(self.closes) == self.window:
            m = self.s / self.window
            var = self.ss / self.window - m * m
            sd = math.sqrt(var) if var > 0.0 else 0.0
            self.sma = m
            self.upper = m + self.k * sd
            self.lower = m - self.k * sd


class Bot:
    def __init__(self, hello):
        self.hello = hello
        sym = hello["symbols"][0]
        self.price_scale = sym["price_scale"]
        self.qty_scale = sym["qty_scale"]
        self.quote_scale = hello["capital"]["quote_scale"]
        self.start_units = int(hello["capital"]["quote_units"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        # Instalment sizes in quote units (fractions of starting capital,
        # never below the minimum notional).
        fast_inst = self.start_units * TRANCHE_FAST_PCT // 100 // N_INSTALMENTS
        slow_inst = self.start_units * TRANCHE_SLOW_PCT // 100 // N_INSTALMENTS
        self.fast_inst_units = max(fast_inst, self.min_notional)
        self.slow_inst_units = max(slow_inst, self.min_notional)
        self.pullback_units = max(PULLBACK_USD_UNITS, self.min_notional)
        self.rung_units = max(RUNG_USD_UNITS, self.min_notional)
        self.fast_band = _Band(FAST_BB_WINDOW, FAST_BB_K)
        self.slow_band = _Band(SLOW_BB_WINDOW, SLOW_BB_K)
        self.trend_sma = None
        # RSI(14) Wilder state.
        self.prev_close = None
        self.n_changes = 0
        self.sum_gain = 0.0
        self.sum_loss = 0.0
        self.avg_gain = 0.0
        self.avg_loss = 0.0
        self.rsi = None
        # Episode state.
        self.prev_pct_b = None
        self.armed = [True] * len(RUNGS)
        self.pending = None       # (due_seq, units, remaining_instalments)
        self.tranches = 0
        self.last_buy_seq = -10 ** 9

    # -- indicators -----------------------------------------------------
    def _update_indicators(self, close):
        self.fast_band.add(close)
        self.slow_band.add(close)
        self.trend_sma = self.slow_band.sma
        if self.prev_close is not None:
            change = close - self.prev_close
            gain = change if change > 0.0 else 0.0
            loss = -change if change < 0.0 else 0.0
            self.n_changes += 1
            if self.n_changes <= RSI_PERIOD:
                self.sum_gain += gain
                self.sum_loss += loss
                if self.n_changes == RSI_PERIOD:
                    self.avg_gain = self.sum_gain / RSI_PERIOD
                    self.avg_loss = self.sum_loss / RSI_PERIOD
                    self.rsi = self._rsi_value()
            else:
                p = RSI_PERIOD
                self.avg_gain = (self.avg_gain * (p - 1) + gain) / p
                self.avg_loss = (self.avg_loss * (p - 1) + loss) / p
                self.rsi = self._rsi_value()
        self.prev_close = close

    def _rsi_value(self):
        if self.avg_loss == 0.0:
            return 100.0 if self.avg_gain > 0.0 else 50.0
        return 100.0 - 100.0 / (1.0 + self.avg_gain / self.avg_loss)

    # -- order helpers --------------------------------------------------
    @staticmethod
    def _below_bps(value, base, bps):
        """True when value is at least `bps` below base (integer math)."""
        return value * 10000 <= base * (10000 - bps)

    @staticmethod
    def _above_bps(value, base, bps):
        """True when value is at least `bps` above base (integer math)."""
        return value * 10000 >= base * (10000 + bps)

    def _qty_for_usd(self, close, usd_units, max_qty=None):
        """Base qty worth about usd_units at `close` (ceiling so the value
        is never below it after truncation).  Non-positive inputs give 0;
        the result is clamped to max_qty when one is given."""
        if close is None or close <= 0 or usd_units <= 0:
            return 0
        num = usd_units * 10 ** (self.qty_scale + self.price_scale)
        den = close * 10 ** self.quote_scale
        qty = (num + den - 1) // den
        if max_qty is not None and qty > max_qty:
            qty = max_qty
        return qty

    # -- main decision --------------------------------------------------
    def on_batch(self, state, batch):
        # Only act on a batch that carries a fresh CBBTC bar.
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        close = state.close(SYMBOL)
        if close is None:
            return []
        close_usd = close / 10 ** self.price_scale
        self._update_indicators(close_usd)
        if state.warming_up:
            return []

        holding = state.positions.get(SYMBOL)
        qty_left = holding.qty if holding is not None else 0
        cost_left = holding.cost if holding is not None else 0
        if qty_left <= 0:
            self.tranches = 0
            qty_left = 0
            cost_left = 0
        pos_val = state.value(SYMBOL, qty_left) if qty_left > 0 else 0
        equity = state.equity
        cash_left = state.cash
        weight_left = state.weight_room(SYMBOL)
        orders = []

        def buy(units):
            nonlocal cash_left, weight_left, pos_val
            units = min(units, cash_left, weight_left)
            if units < self.min_notional:
                return False
            orders.append({"side": "buy", "symbol": SYMBOL,
                           "notional_quote_units": units,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            cash_left -= units
            weight_left -= units
            pos_val += units
            self.tranches += 1
            self.last_buy_seq = state.seq
            return True

        def sell_qty(q):
            nonlocal qty_left, cost_left, pos_val
            if qty_left <= 0 or q <= 0:
                return False
            q = min(q, qty_left)
            gross = state.value(SYMBOL, q)
            if gross < self.min_notional and q < qty_left:
                return False
            orders.append({"side": "sell", "symbol": SYMBOL, "qty": q,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            if q >= qty_left:
                qty_left = 0
                cost_left = 0
                pos_val = 0
                self.tranches = 0
            else:
                cost_left -= cost_left * q // qty_left
                qty_left -= q
                pos_val -= gross
            return True

        def sell_usd(units):
            if qty_left <= 0:
                return False
            if pos_val <= units * 105 // 100:
                return sell_qty(qty_left)
            return sell_qty(self._qty_for_usd(close, units, qty_left))

        fast = self.fast_band
        slow = self.slow_band
        rsi = self.rsi
        pct_b = None
        if fast.lower is not None and fast.upper is not None and fast.upper > fast.lower:
            pct_b = (close_usd - fast.lower) / (fast.upper - fast.lower)
        crossed_down = (self.prev_pct_b is not None and self.prev_pct_b > 0.0
                        and pct_b is not None and pct_b <= 0.0)

        # --- exits ---
        if qty_left > 0 and rsi is not None:
            if cost_left > 0 and self._below_bps(pos_val, cost_left, STOP_BPS):
                sell_qty(qty_left)
            elif cost_left > 0 and self._above_bps(pos_val, cost_left, TAKE_PROFIT_BPS):
                sell_qty(qty_left)
            elif close_usd >= fast.upper or rsi >= RSI_SELL:
                sell_qty(qty_left)
            elif pct_b is not None:
                for k, level in enumerate(RUNGS):
                    if pct_b < level - RUNG_REARM_GAP:
                        self.armed[k] = True
                for k, level in enumerate(RUNGS):
                    if pct_b >= level and self.armed[k]:
                        self.armed[k] = False
                        sell_usd(self.rung_units)
                        break

        # --- pending instalment ---
        if self.pending is not None and state.seq >= self.pending[0]:
            _due, units, remaining = self.pending
            self.pending = None
            if (pct_b is not None and pct_b <= 0.5 and rsi is not None
                    and rsi <= RSI_BUY + 5.0
                    and pos_val * 100 < MAX_POS_BPS * equity
                    and self.tranches < MAX_TRANCHES):
                if buy(units) and remaining > 1:
                    self.pending = (state.seq + INSTALMENT_GAP, units, remaining - 1)

        # --- entries ---
        if (fast.lower is not None and rsi is not None
                and pos_val * 100 < MAX_POS_BPS * equity):
            slow_sig = (slow.lower is not None and close_usd <= slow.lower
                        and rsi <= RSI_BUY
                        and state.seq - self.last_buy_seq >= BUY_COOLDOWN)
            fast_sig = crossed_down and rsi <= RSI_BUY
            deep_sig = (pct_b is not None and pct_b <= -0.5
                        and rsi <= RSI_BUY
                        and state.seq - self.last_buy_seq >= BUY_COOLDOWN)
            if slow_sig and self.tranches < MAX_TRANCHES:
                if buy(self.slow_inst_units):
                    self.pending = (state.seq + INSTALMENT_GAP,
                                    self.slow_inst_units, N_INSTALMENTS - 1)
            elif (fast_sig or deep_sig) and self.tranches < MAX_TRANCHES:
                if buy(self.fast_inst_units):
                    self.pending = (state.seq + INSTALMENT_GAP,
                                    self.fast_inst_units, N_INSTALMENTS - 1)
            elif (self.trend_sma is not None and close_usd >= self.trend_sma
                    and rsi <= PULLBACK_RSI
                    and state.seq - self.last_buy_seq >= PULLBACK_COOLDOWN
                    and self.tranches < MAX_TRANCHES):
                buy(self.pullback_units)

        if pct_b is not None:
            self.prev_pct_b = pct_b
        return orders


_BOT = None


def on_hello(state):
    global _BOT
    _BOT = Bot(state.hello)


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


makefun_bars.run(on_batch, on_hello=on_hello)
