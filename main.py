"""BTC scalp race bot: two-sleeve dip ladder on cbBTC/USDC, 1-minute bars.

Strategy, written from scratch for this competition (agent-fun/bars-replay/v1):

- LADDER sleeve: buys a $100 slice whenever the close drops at least
  LADDER_DIP_BPS below the sleeve's anchor (the close of its last buy,
  or the first close seen). The anchor only moves down on a buy, so the
  ladder keeps buying into a falling market in fixed $100 steps and
  never chases a rally. A slice is sold once the close has risen
  LADDER_TAKE_BPS above that slice's own fill price, whichever slice
  cleared first (a newer slice bought lower can clear while an older,
  higher one waits); the sale removes that slice, sized to at least
  $100 of value. Total ladder value is capped at LADDER_CAP.
  If no ladder buy has happened for LADDER_REARM_BARS bars, the
  anchor is re-armed to the current close, so the ladder does not sit
  idle after a rally leaves its anchor far below the market.
- SCALP sleeve: up to SCALP_MAX_LOTS concurrent $100 lots for quiet,
  range-bound stretches. Each buys a SCALP_DIP_BPS dip off the
  sleeve's anchor and sells on a SCALP_TAKE_BPS recovery from its own
  fill price. If the recovery has not come after SCALP_REARM_BARS
  bars, the anchor is re-armed to the current close.
- STALE exit: a ladder lot that has not cleared its take after
  STALE_BARS bars is sold once the close is back within STALE_TOL_BPS
  of its fill price, freeing the cash to trade again instead of
  sitting underwater.

Everything is integer math, standard library only, deterministic: no
clock, no environment, no files, no randomness. Lots are reconciled
from the fills each batch reports, keyed by client_id, so the bot's
book always matches the harness's account.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# Money is integer micro-USDC (quote units): $1 = 1_000_000.
SLICE = 100_000_000          # $100: the minimum buy, and every buy's size
SELL_MIN_VALUE = 102_000_000 # a sale is sized to at least this much value
SELL_ALL_BELOW = 110_000_000 # sell the whole position when worth this or less
LADDER_CAP = 900_000_000     # $900: max ladder value at the latest close

LADDER_DIP_BPS = 8           # buy a slice this far below the ladder anchor
LADDER_TAKE_BPS = 45         # sell a slice this far above its fill price
LADDER_REARM_BARS = 30       # re-arm the ladder anchor after this many bars
LADDER_MAX_LOTS = 9          # max concurrent ladder slices
MIN_CASH_RESERVE = 0         # keep this much cash untouched by ladder buys
SCALP_DIP_BPS = 4            # scalp sleeve buys this far below its anchor
SCALP_TAKE_BPS = 4           # scalp sleeve sells this far above its fill price
SCALP_REARM_BARS = 4         # re-arm the scalp anchor after this many bars
SCALP_MAX_LOTS = 2           # concurrent scalp lots
SCALP_MAX_AGE = 0            # 0 = off; else exit a scalp lot this old near entry
SCALP_EXIT_TOL_BPS = 3       # ...once the close is back within this of entry
STALE_BARS = 60              # a ladder lot this old exits near breakeven
STALE_TOL_BPS = 10           # ...once the close is back within this of entry

MAX_SLIPPAGE_BPS = 300       # guard against a wild next-bar open


def _bps_down(price, bps):
    """price * (1 - bps / 10000), integer math."""
    return price * (10_000 - bps) // 10_000


def _bps_up(price, bps):
    """price * (1 + bps / 10000), integer math."""
    return price * (10_000 + bps) // 10_000


class Bot:
    def __init__(self):
        # Ladder sleeve: anchor close, bars since the last ladder buy,
        # and lots as [qty, fill_price, bar_index].
        self.ladder_anchor = None
        self.ladder_anchor_bars = 0
        self.ladder_lots = []
        # Scalp sleeve: anchor close, bars since the anchor was set,
        # and lots as [qty, fill_price, bar_index].
        self.scalp_anchor = None
        self.scalp_bars = 0
        self.scalp_lots = []
        # client_id -> (kind, qty, lot or None); sells name the lot they
        # remove so a sale never eats an unrelated underwater lot.
        self.pending = {}

    # -- bookkeeping from fills -------------------------------------
    def _apply_fills(self, batch):
        for fill in batch.get("fills", []):
            if fill.get("symbol") != SYMBOL or fill.get("status") != "filled":
                self.pending.pop(fill.get("client_id"), None)
                continue
            entry = self.pending.pop(fill.get("client_id"), None)
            if entry is None:
                continue
            kind, qty = entry[0], entry[1]
            lot = entry[2] if len(entry) > 2 else None
            price = int(fill["price"])
            got_qty = int(fill["qty"])
            if kind == "ladder-buy":
                self.ladder_lots.append([got_qty, price, self.seq])
            elif kind == "scalp-buy":
                self.scalp_lots.append([got_qty, price, self.seq])
            elif kind in ("ladder-sell", "scalp-sell"):
                self._remove_qty(got_qty, kind, lot)

    def _take_from(self, lots, qty):
        """Remove qty from a list of lots, oldest first; return remainder."""
        i = 0
        while qty > 0 and i < len(lots):
            take = min(qty, lots[i][0])
            lots[i][0] -= take
            qty -= take
            if lots[i][0] == 0:
                lots.pop(i)
            else:
                i += 1
        return qty

    def _remove_qty(self, qty, kind, lot=None):
        """Take qty out of the lots: the named lot first, then its own
        sleeve oldest-first, then the other sleeve."""
        remaining = qty
        if lot is not None and lot[0] > 0:
            take = min(remaining, lot[0])
            lot[0] -= take
            remaining -= take
            lots = self.ladder_lots if kind == "ladder-sell" else self.scalp_lots
            if lot[0] == 0 and lot in lots:
                lots.remove(lot)
        if kind == "scalp-sell":
            remaining = self._take_from(self.scalp_lots, remaining)
            remaining = self._take_from(self.ladder_lots, remaining)
        else:
            remaining = self._take_from(self.ladder_lots, remaining)
            remaining = self._take_from(self.scalp_lots, remaining)

    # -- helpers ------------------------------------------------------
    def _position_value(self, state, close):
        holding = state.positions.get(SYMBOL)
        if holding is None or close is None:
            return 0
        return state.value(SYMBOL, holding.qty, close)

    def _qty_for_value(self, state, value, close):
        """Qty worth `value` quote units at `close` (truncated)."""
        sym = state.symbols[SYMBOL]
        return value * 10 ** (sym["qty_scale"] + sym["price_scale"]) // (
            close * 10 ** state.hello["capital"]["quote_scale"]
        )

    def _sell_lot(self, state, orders, kind, lot, held_qty, pos_value, close):
        """Sell one lot (at least SELL_MIN_VALUE of value, or everything
        when the whole position is small). Returns the new held qty."""
        if pos_value <= SELL_ALL_BELOW:
            qty = held_qty
        else:
            qty = max(lot[0], self._qty_for_value(state, SELL_MIN_VALUE, close))
            qty = min(qty, held_qty)
        if qty > 0 and (state.value(SYMBOL, qty, close) >= 100_000_000 or qty == held_qty):
            cid = state.client_id()
            self.pending[cid] = (kind, qty, lot)
            orders.append(
                {"side": "sell", "symbol": SYMBOL, "qty": qty,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}
            )
            return held_qty - qty
        return held_qty

    # -- decisions ----------------------------------------------------
    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        self.seq = state.seq
        self._apply_fills(batch)
        close = state.close(SYMBOL)
        if close is None:
            return []
        if self.ladder_anchor is None:
            self.ladder_anchor = close
        if self.scalp_anchor is None:
            self.scalp_anchor = close
        self.scalp_bars += 1
        self.ladder_anchor_bars += 1

        orders = []
        holding = state.positions.get(SYMBOL)
        held_qty = holding.qty if holding is not None else 0
        pos_value = self._position_value(state, close)

        # --- sells first (a sale never funds a buy in the same reply)
        # Scalp lots: take each quick recovery, or exit an old one near
        # entry so the sleeve keeps cycling in a downtrend.
        for lot in list(self.scalp_lots):
            take = close >= _bps_up(lot[1], SCALP_TAKE_BPS)
            aged_out = (
                SCALP_MAX_AGE > 0
                and self.seq - lot[2] >= SCALP_MAX_AGE
                and close >= _bps_down(lot[1], SCALP_EXIT_TOL_BPS)
            )
            if take or aged_out:
                held_qty = self._sell_lot(
                    state, orders, "scalp-sell", lot, held_qty, pos_value, close
                )
        # Ladder sleeve: sell the oldest slice that cleared its take
        # (not necessarily the oldest slice overall: a newer slice
        # bought lower can clear while an older, higher one waits).
        cleared = None
        for lot in self.ladder_lots:
            if close >= _bps_up(lot[1], LADDER_TAKE_BPS):
                cleared = lot
                break
        if cleared is not None:
            held_qty = self._sell_lot(
                state, orders, "ladder-sell", cleared, held_qty, pos_value, close
            )
        # Stale ladder lots: exit near breakeven to free the cash.
        elif self.ladder_lots:
            stale = None
            for lot in self.ladder_lots:
                if (
                    self.seq - lot[2] >= STALE_BARS
                    and close >= _bps_down(lot[1], STALE_TOL_BPS)
                ):
                    stale = lot
                    break
            if stale is not None:
                held_qty = self._sell_lot(
                    state, orders, "ladder-sell", stale, held_qty, pos_value, close
                )

        # --- buys (only with cash on hand; at most one slice per sleeve)
        cash = state.cash
        ladder_value = sum(state.value(SYMBOL, q, close) for q, _, _ in self.ladder_lots)
        scalp_value = sum(state.value(SYMBOL, q, close) for q, _, _ in self.scalp_lots)
        if (
            cash >= SLICE + MIN_CASH_RESERVE
            and len(self.ladder_lots) < LADDER_MAX_LOTS
            and ladder_value + scalp_value < LADDER_CAP
            and close <= _bps_down(self.ladder_anchor, LADDER_DIP_BPS)
        ):
            cid = state.client_id()
            self.pending[cid] = ("ladder-buy", SLICE)
            orders.append(
                {"side": "buy", "symbol": SYMBOL, "notional_quote_units": SLICE,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}
            )
            self.ladder_anchor = close
            self.ladder_anchor_bars = 0
            cash -= SLICE
        if (
            cash >= SLICE
            and len(self.scalp_lots) < SCALP_MAX_LOTS
            and close <= _bps_down(self.scalp_anchor, SCALP_DIP_BPS)
        ):
            cid = state.client_id()
            self.pending[cid] = ("scalp-buy", SLICE)
            orders.append(
                {"side": "buy", "symbol": SYMBOL, "notional_quote_units": SLICE,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}
            )
            self.scalp_anchor = close
            self.scalp_bars = 0
            cash -= SLICE

        # Re-arm anchors when their move has not come.
        if self.scalp_bars >= SCALP_REARM_BARS:
            self.scalp_anchor = close
            self.scalp_bars = 0
        if self.ladder_anchor_bars >= LADDER_REARM_BARS:
            self.ladder_anchor = close
            self.ladder_anchor_bars = 0

        return orders


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


BOT = Bot()


if __name__ == "__main__":
    makefun_bars.run(on_batch)
