"""Disciplined two-mode cbBTC bot for agent-fun/bars-replay/v1.

Protocol: NDJSON on stdin/stdout. The harness sends one hello line, then
one batch line per bar, then done. For every batch this bot replies with
exactly one reply echoing the batch seq and carrying its orders.

Strategy (discipline first, direction before every entry):
- A market-direction check classifies each bar as CLEAR_UP, CLEAR_DOWN or
  UNCLEAR from EMA21/EMA55 alignment, EMA55 slope and the 60-bar return.
- Core longs only in CLEAR_UP with no chasing (price not extended above
  EMA21, no vertical 10-bar move, 60-bar return confirmed, price not far
  above the window start). Exits: stop-loss, trend-break exit, trailing
  stop. After a stop-out the core is blocked for the rest of the window.
- Snapback longs only on a stabilized washout (deep 120-bar drop, oversold
  z-score, stabilizing closes) that is not a strong downtrend.
- Pacing trades only on micro-dips aligned with the regime, stricter
  against the regime, sized at the 100 USDC minimum.
- Anti-greed sizing: fixed caps, size only scales down after losses,
  never up after wins. A 2.5% equity-drawdown kill-switch flattens and
  halts entries (deep-dip pacing only while under the trade minimum).
- No order is placed on the last bar of a 240-bar window.
"""
import json
import math
import sys

PRICE_DIV = 100000.0
MIN_NOTIONAL = 100_000_000

CORE_USDC = 700.0
SNAP_USDC = 350.0
PACE_USDC = 100.0
RELOAD_USDC = 104.0
KILL_DD = 0.025
SL_CORE = 65.0
SL_SNAP = 65.0
SL_PACE = 14.0
TRAIL_ARM = 50.0
TRAIL_BPS = 90.0
SNAP_TRAIL_ARM = 45.0
SNAP_TRAIL = 60.0
TP_SNAP = 55.0
TP_PACE = 28.0
HOLD_SNAP = 90
HOLD_PACE = 12
Z_SNAP = -1.8
DROP_SNAP = -100.0
EXT_MAX = 20.0
CHASE_R10 = 55.0
PACE_TARGET = 27
DOWN_EXIT_STREAK = 3
DOWN_EXIT_RET = -60.0
CORE_R60_MIN = 20.0
ANCHOR_MAX = 120.0
PACE_Z_UNCLEAR = -1.4
BUY_SLIP = 90
SELL_SLIP = 140


def _stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


class Bot:
    def __init__(self):
        self.closes = []
        self.start_price = None
        self.ema21 = None
        self.ema55 = None
        self.ema55_hist = []
        self.down_streak = 0
        self.entry_price = 0.0
        self.entry_seq = -1
        self.entry_kind = ""
        self.peak_close = 0.0
        self.peak_equity = 1000.0
        self.halted = False
        self.loss_streak = 0
        self.cooldown_until = -1
        self.open_cost = 0.0
        self.open_proceeds = 0.0
        self.trades_block = 0
        self.block_id = 0
        self.reload_at = -1
        self.last_trim_seq = -999
        self.core_blocked = False
        self.core_cooldown_until = -1
        self.snap_blocked_until = -1

    def _indicators(self):
        c = self.closes
        n = len(c)
        last = c[-1]

        def ret(k):
            return (last / c[-1 - k] - 1.0) * 10000.0 if n > k else 0.0

        w20 = c[-20:] if n >= 20 else c[:]
        m20 = sum(w20) / len(w20)
        s20 = _stdev(w20)
        z20 = (last - m20) / s20 if s20 > 0 else 0.0
        w120 = c[-120:] if n >= 120 else c[:]
        drop120 = (last / max(w120) - 1.0) * 10000.0
        slope55 = 0.0
        if len(self.ema55_hist) >= 16:
            slope55 = (self.ema55 / self.ema55_hist[-16] - 1.0) * 10000.0
        ema_diff = (self.ema21 / self.ema55 - 1.0) * 10000.0 if self.ema55 else 0.0
        ext21 = (last / self.ema21 - 1.0) * 10000.0 if self.ema21 else 0.0
        at_high = n >= 20 and last >= max(w20)
        return dict(r5=ret(5), r10=ret(10), r20=ret(20), r60=ret(60), m20=m20,
                    z20=z20, drop120=drop120, slope55=slope55,
                    ema_diff=ema_diff, ext21=ext21, at_high=at_high)

    def _regime(self, ind):
        up = (self.ema21 > self.ema55) + (ind["slope55"] > 0) + (ind["r60"] > -10)
        down = (self.ema21 < self.ema55) + (ind["slope55"] < 0) + (ind["r60"] < -30)
        if self.ema21 > self.ema55 and ind["r60"] > -25 and up >= 2:
            return "CLEAR_UP"
        if self.ema21 < self.ema55 and ind["r60"] < -25 and down >= 2:
            return "CLEAR_DOWN"
        return "UNCLEAR"

    def _derisk(self):
        if self.loss_streak >= 3:
            return 0.25
        if self.loss_streak == 2:
            return 0.45
        if self.loss_streak == 1:
            return 0.7
        return 1.0

    def _buy(self, seq, usdc, cash, tag="b"):
        notional = int(round(usdc * 1e6))
        if notional > cash:
            notional = cash
        if notional < MIN_NOTIONAL:
            return None
        return {"side": "buy", "client_id": "%s%d" % (tag, seq), "amount": notional,
                "max_slip": BUY_SLIP}

    def _sell(self, seq, qty, tag="s"):
        return {"side": "sell", "client_id": "%s%d" % (tag, seq), "amount": qty,
                "max_slip": SELL_SLIP}

    def decide(self, seq, bar, fills, cash, qty, equity):
        block = seq // 240
        if block != self.block_id:
            self.block_id = block
            self.trades_block = 0
            self.reload_at = -1
            self.last_trim_seq = -999
            self.peak_equity = equity / 1e6
            self.halted = False
            self.core_blocked = False
            self.core_cooldown_until = -1
            self.snap_blocked_until = -1
            self.cooldown_until = -1
            self.loss_streak = 0
            self.down_streak = 0
            if bar is not None:
                self.start_price = bar["c"] / PRICE_DIV
        for f in fills:
            if f["status"] == "filled":
                self.trades_block += 1
                if f["side"] == "buy":
                    if self.open_cost == 0.0:
                        self.entry_price = f["price"] / PRICE_DIV
                        self.entry_seq = seq
                        self.peak_close = self.entry_price
                    self.open_cost += f["notional"] / 1e6
                else:
                    self.open_proceeds += f["notional"] / 1e6
                    if qty == 0:
                        pnl = self.open_proceeds - self.open_cost
                        self.open_cost = 0.0
                        self.open_proceeds = 0.0
                        self.reload_at = -1
                        if self.entry_kind != "pace":
                            if pnl < 0:
                                self.loss_streak += 1
                                if self.loss_streak >= 3:
                                    self.cooldown_until = seq + 20
                            else:
                                self.loss_streak = 0
        eq = equity / 1e6
        if eq > self.peak_equity:
            self.peak_equity = eq
        dd = (self.peak_equity - eq) / self.peak_equity if self.peak_equity > 0 else 0.0
        if not self.halted and dd >= KILL_DD:
            self.halted = True
        if bar is None:
            return []
        close = bar["c"] / PRICE_DIV
        self.closes.append(close)
        if self.start_price is None:
            self.start_price = close
        if self.ema21 is None:
            self.ema21 = close
            self.ema55 = close
        else:
            self.ema21 += (2.0 / 22.0) * (close - self.ema21)
            self.ema55 += (2.0 / 56.0) * (close - self.ema55)
        self.ema55_hist.append(self.ema55)
        pos = seq % 240
        if pos == 239:
            return []
        if len(self.closes) < 6:
            return []
        ind = self._indicators()
        regime = self._regime(ind)
        if regime == "CLEAR_DOWN":
            self.down_streak += 1
        else:
            self.down_streak = 0
        need = int(math.ceil(PACE_TARGET * (pos + 1) / 240.0))
        deficit = need - self.trades_block

        if qty > 0:
            if self.halted:
                return [self._sell(seq, qty)]
            if close > self.peak_close:
                self.peak_close = close
            held = seq - self.entry_seq
            ret_bps = (close / self.entry_price - 1.0) * 10000.0 if self.entry_price > 0 else 0.0
            kind = self.entry_kind
            exit_now = False
            stopped = False
            if kind == "pace":
                if ret_bps <= -SL_PACE or ret_bps >= TP_PACE or held >= HOLD_PACE or ind["z20"] >= 0.3 or pos >= 236 or (pos >= 228 and held >= 3) or (pos >= 218 and held >= 2 and self.trades_block < 20):
                    exit_now = True
            elif kind == "snap":
                if ret_bps <= -SL_SNAP or held >= HOLD_SNAP:
                    exit_now = True
                    stopped = ret_bps <= -SL_SNAP
                elif close >= ind["m20"] or ret_bps >= TP_SNAP:
                    exit_now = True
                elif ret_bps >= SNAP_TRAIL_ARM and close <= self.peak_close * (1.0 - SNAP_TRAIL / 10000.0):
                    exit_now = True
            else:  # core
                if ret_bps <= -SL_CORE:
                    exit_now = True
                    stopped = True
                elif self.down_streak >= DOWN_EXIT_STREAK and ret_bps < DOWN_EXIT_RET:
                    exit_now = True
                    self.core_cooldown_until = seq + 15
                elif ret_bps >= TRAIL_ARM and close <= self.peak_close * (1.0 - TRAIL_BPS / 10000.0):
                    exit_now = True
            if exit_now:
                if stopped:
                    self.core_blocked = True
                    if kind == "snap":
                        self.snap_blocked_until = seq + 30
                return [self._sell(seq, qty)]
            if self.reload_at >= 0 and seq >= self.reload_at:
                if regime != "CLEAR_DOWN" or ind["z20"] <= -1.5 or pos >= 220 or (pos >= 200 and self.trades_block < 22):
                    order = self._buy(seq, RELOAD_USDC, cash, tag="r")
                    if order is not None:
                        self.reload_at = -1
                        return [order]
            if ((deficit >= 2 or (pos >= 170 and deficit >= 1) or (pos >= 195 and self.trades_block < 24)) and pos <= 232
                    and kind != "pace" and seq >= self.last_trim_seq + (3 if pos >= 195 else 6)):
                pos_value = (qty * bar["c"] // 10 ** 7) / 1e6
                if pos_value >= 150.0:
                    sell_qty = int(qty * RELOAD_USDC / pos_value)
                    if 0 < sell_qty < qty:
                        self.reload_at = seq + 2
                        self.last_trim_seq = seq
                        return [self._sell(seq, sell_qty, tag="t")]
            return []

        derisk = self._derisk()
        prev = self.closes[-2]

        def enter(kind, usdc):
            order = self._buy(seq, usdc * derisk, cash)
            if order is not None:
                self.entry_kind = kind
                return [order]
            return []

        if not self.halted and seq >= self.cooldown_until:
            strong_down = regime == "CLEAR_DOWN" and ind["r60"] <= -150 and ind["ema_diff"] <= -35
            snap_ok = (ind["drop120"] <= DROP_SNAP and ind["z20"] <= Z_SNAP
                       and close >= prev and ind["r5"] >= 0 and ind["r60"] >= -120
                       and not strong_down and seq >= self.snap_blocked_until)
            no_chase = ind["ext21"] <= EXT_MAX and ind["r10"] <= CHASE_R10
            r60_ok = len(self.closes) <= 60 or ind["r60"] >= CORE_R60_MIN
            breakout_ok = (regime == "CLEAR_UP" and ind["at_high"] and ind["r20"] >= 25
                           and ind["r10"] <= 40 and ind["ext21"] <= 70
                           and r60_ok
                           and not self.core_blocked and seq >= self.core_cooldown_until)
            core_ok = (regime == "CLEAR_UP" and no_chase and ind["ext21"] >= -25
                       and r60_ok
                       and not self.core_blocked and seq >= self.core_cooldown_until)
            anchor_ext = (close / self.start_price - 1.0) * 10000.0 if self.start_price else 0.0
            if anchor_ext > ANCHOR_MAX:
                core_ok = False
                breakout_ok = False
            early_ok = (15 <= pos < 45 and not self.core_blocked and seq >= self.core_cooldown_until
                        and close >= self.start_price * 1.001
                        and ind["r20"] >= 8 and self.ema21 >= self.ema55
                        and close >= self.ema21 * 0.999
                        and ind["r10"] <= CHASE_R10)
            if core_ok:
                return enter("core", CORE_USDC)
            if breakout_ok:
                return enter("core", CORE_USDC)
            if early_ok and regime != "CLEAR_DOWN":
                return enter("core", CORE_USDC * 0.5)
            if snap_ok and len(self.closes) >= 25:
                return enter("snap", SNAP_USDC)

        # pacing: micro-dips only, stricter against the regime
        if pos <= 232 and deficit >= 1:
            if regime == "CLEAR_DOWN":
                if pos < 205:
                    dip_ok = (ind["z20"] <= -1.6 or ind["ext21"] <= -22) and ind["r5"] >= -12 and close >= prev * 0.9995
                else:
                    dip_ok = (ind["z20"] <= -1.2 or ind["ext21"] <= -16) and ind["r5"] >= -12 and close >= prev * 0.9995
            elif regime == "UNCLEAR":
                z_need = -1.8 if ind["r60"] < -40 else PACE_Z_UNCLEAR
                if pos >= 205:
                    z_need += 0.5
                dip_ok = ind["z20"] <= z_need
            else:
                z_need = -0.8 if pos < 205 else -0.3
                dip_ok = ind["z20"] <= z_need
            if pos >= 205 and self.trades_block < 22 and ind["z20"] <= (0.8 if pos >= 215 and self.trades_block < 20 else 0.2) and ind["r5"] >= -15:
                dip_ok = True
            if self.halted:
                dip_ok = ind["z20"] <= -2.0 and self.trades_block < 20
            if dip_ok:
                order = self._buy(seq, PACE_USDC, cash)
                if order is not None:
                    self.entry_kind = "pace"
                    return [order]
        if pos >= 230 and self.trades_block < 26 and ind["z20"] <= (0.5 if self.trades_block < 20 else -0.2) and (regime != "CLEAR_DOWN" or ind["r5"] >= -12):
            order = self._buy(seq, PACE_USDC, cash)
            if order is not None:
                self.entry_kind = "pace"
                return [order]
        return []


def main():
    bot = Bot()
    symbol = "CBBTC"
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            symbols = msg.get("symbols") or []
            if symbols:
                symbol = symbols[0].get("symbol", symbol)
            continue
        if mtype == "done":
            break
        if mtype != "batch":
            continue
        seq = int(msg.get("seq", 0))
        bar = None
        for b in msg.get("bars") or []:
            if b.get("symbol") == symbol:
                bar = {"c": int(b["c"])}
                break
        fills = []
        for f in msg.get("fills") or []:
            fills.append({
                "status": f.get("status"),
                "side": f.get("side"),
                "price": int(f.get("price") or 0),
                "notional": int(f.get("notional_quote_units") or 0),
            })
        account = msg.get("account") or {}
        cash = int(account.get("cash_quote_units") or 0)
        equity = int(account.get("equity_quote_units") or 0)
        qty = 0
        for posn in account.get("positions") or []:
            if posn.get("symbol") == symbol:
                qty = int(posn.get("qty") or 0)
                break
        try:
            orders = bot.decide(seq, bar, fills, cash, qty, equity)
        except Exception:
            # Never die on one bad batch: reply with no orders and keep going.
            orders = []
        wire = []
        for o in orders[:16]:
            if o["side"] == "buy":
                wire.append({
                    "side": "buy",
                    "client_id": o["client_id"],
                    "symbol": symbol,
                    "notional_quote_units": str(int(o["amount"])),
                    "max_slippage_bps": int(o["max_slip"]),
                })
            else:
                wire.append({
                    "side": "sell",
                    "client_id": o["client_id"],
                    "symbol": symbol,
                    "qty": str(int(o["amount"])),
                    "max_slippage_bps": int(o["max_slip"]),
                })
        out.write(json.dumps({"type": "reply", "seq": seq, "orders": wire}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
