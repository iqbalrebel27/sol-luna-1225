#!/usr/bin/env python3
"""LUNA GAUGE — reversion-gauge + trend-confirm paper bot (make.fun).

Template: solana-bars-1h, bars-forward-72h, long-only, $10,000 start,
7 symbols (FARTCOIN/JITOSOL/POPCAT/RAY/SOL/WETH/WIF), 1h bars.

Idea (deliberately unlike a breakout/washout/anchor bot):
  * Score every name by a REVERSION GAUGE: z-score deviation below its
    EMA36 that has started recovering, an RSI band that rewards washed
    but not collapsing momentum, and 12h relative strength vs the basket.
  * TREND-CONFIRM gate: only buy dips inside an intact longer trend
    (price above EMA72 when available, EMA36 not in free-fall).
  * Concentrate in the best 3-4 names only, target up to 24.5% each.
  * Basket-volatility gauge sets total exposure: calm tape = nearly
    fully invested, exploding vol = cut exposure hard (cash-when-weak).
  * Exits are mean-reversion based (z back above +0.8, or +7% gain),
    with a tight -4.5% stop and a 3% trailing stop once +6% is banked.
  * Rebalance only every 3rd bar (stops are checked every bar), a
    min-trades pacer guarantees the >=8 trade guardrail, and no new
    buys after bar 66 so the book can settle into the finish.

Protocol (bars-replay/v1, NDJSON on stdin/stdout):
  in : hello{symbols[{symbol,price_scale,qty_scale}],
             capital{quote_units,quote_scale},
             fees{min_notional_quote_units},warmup_bars}
       batch{seq,bars[{symbol,o,h,l,c}],fills,
             account{cash_quote_units,equity_quote_units,
                     positions[{symbol,qty,cost_quote_units}]}}
       done
  out: {"type":"reply","seq":n,"orders":[...]} for EVERY batch,
       warm-up batches included (empty orders while trading closed).
  Scales are decimal exponents: bar prices are integer units of
  10**-price_scale, position/order qty are integer units of
  10**-qty_scale, cash/notional are integer units of
  10**-quote_scale. Order qty and notional_quote_units are sent as
  STRINGS of those integer units (never JSON numbers, never decimal
  quantities) -- the harness line protocol is schema-strict.
Parsing is defensive: unknown fields are ignored, malformed lines
never crash the loop, account state is synced authoritatively
whenever the harness provides it.
Stdlib only, fully deterministic (sorted symbols, no clocks/random).
"""
import json
import math
import sys

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
START_CASH = 10000.0
MAX_NAME = 0.245          # per-name cap (guardrail 25%)
MAX_POSITIONS = 4         # concentrate 3-4 names (guardrail 10)
MAX_ORDERS = 16           # per bar guardrail
STOP = -0.055             # tight hard stop
TRAIL_ARM = 0.08          # trailing arms at +8%
TRAIL = 0.045             # 4.5% trail from peak
TARGET_GAIN = 0.12        # mean-reversion profit target
TARGET_Z = 1.3            # z-score reversion exit
NO_BUY_AFTER = 66
REBAL_EVERY = 3
FEE_SLIP = 0.0015         # 10bps fee + 5bps slippage, for ledger only
SLIP_BPS = 25
# Exposure-gauge endpoints. CALM_EXPOSURE near 1.0 is the cash-drag
# mitigation: as soon as basket vol normalises the gauge re-invests
# almost fully, so cash is only held while stress is actually present.
CALM_EXPOSURE = 0.98      # basket vol <= 0.8%/bar: nearly fully in
STRESS_EXPOSURE = 0.35    # basket vol > 3%/bar: cash-when-weak floor


def fnum(v, default=None):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return x if math.isfinite(x) else default


def ema(vals, span):
    if not vals:
        return None
    k = 2.0 / (span + 1.0)
    e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1.0 - k)
    return e


def stdev(vals):
    n = len(vals)
    if n < 2:
        return 0.0
    m = sum(vals) / n
    return math.sqrt(sum((v - m) ** 2 for v in vals) / n)


def rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    gains = losses = 0.0
    for i in range(len(closes) - period, len(closes)):
        d = closes[i] - closes[i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def median(vals):
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


class Bot:
    def __init__(self):
        self.closes = {s: [] for s in SYMBOLS}
        self.cash = START_CASH
        self.qty = {s: 0.0 for s in SYMBOLS}
        self.avg = {s: 0.0 for s in SYMBOLS}
        self.peak = {s: 0.0 for s in SYMBOLS}
        self.bar = 0
        self.trades = 0
        self.oid = 0
        self.pending_buy = {}   # symbol -> notional sent last bar
        self.pending_sell = {}  # symbol -> qty sent last bar
        self.cooldown = {}      # symbol -> bar until which rebuy is blocked
        # wire scales (decimal exponents) + harness limits, from hello
        self.price_scale = {s: 6 for s in SYMBOLS}
        self.qty_scale = {s: 6 for s in SYMBOLS}
        self.qty_units = {s: 0 for s in SYMBOLS}  # exact held units
        self.quote_scale = 6
        self.min_notional = 25.0     # quote currency; raised by hello fees
        self.warmup = 0              # batches with seq < warmup: no trading
        self.equity_hint = 0.0       # harness equity when provided

    # ---------- harness state sync (defensive) ----------
    def _ensure_symbol(self, sym):
        if sym not in self.closes:
            self.closes[sym] = []
            self.qty[sym] = 0.0
            self.avg[sym] = 0.0
            self.peak[sym] = 0.0
            self.price_scale.setdefault(sym, 6)
            self.qty_scale.setdefault(sym, 6)
            self.qty_units.setdefault(sym, 0)

    def _price(self, sym, raw):
        """Wire price: integer units of 10**-price_scale (string or
        int). A float with a fraction is already a plain price."""
        if isinstance(raw, float) and raw != int(raw):
            return raw if math.isfinite(raw) else None
        v = fnum(raw)
        if v is None:
            return None
        return v / (10 ** self.price_scale.get(sym, 6))

    def ingest_bar(self, b):
        if not isinstance(b, dict):
            return False
        sym = b.get("symbol") or b.get("s")
        if not isinstance(sym, str) or not sym:
            return False
        raw = b.get("c", b.get("close", b.get("price")))
        self._ensure_symbol(sym)
        px = self._price(sym, raw)
        if px and px > 0:
            self.closes[sym].append(px)
            return True
        return False

    def on_hello(self, msg):
        cap = msg.get("capital")
        if isinstance(cap, dict):
            qs = fnum(cap.get("quote_scale"))
            if qs is not None and 0 <= qs <= 18:
                self.quote_scale = int(qs)
            units = fnum(cap.get("quote_units"))
            if units and units > 0:
                self.cash = units / (10 ** self.quote_scale)
        fees = msg.get("fees")
        if isinstance(fees, dict):
            mn = fnum(fees.get("min_notional_quote_units"))
            if mn and mn > 0:
                self.min_notional = max(
                    25.0, mn / (10 ** self.quote_scale))
        syms = msg.get("symbols")
        if isinstance(syms, list):
            for s in syms:
                if isinstance(s, str):
                    self._ensure_symbol(s)
                elif isinstance(s, dict) and isinstance(
                        s.get("symbol"), str):
                    sym = s["symbol"]
                    self._ensure_symbol(sym)
                    for key, store in (("price_scale", self.price_scale),
                                       ("qty_scale", self.qty_scale)):
                        v = fnum(s.get(key))
                        if v is not None and 0 <= v <= 18:
                            store[sym] = int(v)
        warm = msg.get("warmup_bars")
        if isinstance(warm, (int, float)) and not isinstance(warm, bool):
            self.warmup = max(0, int(warm))   # seq < warmup: no trading
        elif isinstance(warm, list):          # history bars in hello
            for b in warm:
                if isinstance(b, dict) and isinstance(
                        b.get("bars"), list):
                    for sub in b["bars"]:
                        self.ingest_bar(sub)
                else:
                    self.ingest_bar(b)
        hist = msg.get("history")
        if isinstance(hist, list):
            for b in hist:
                self.ingest_bar(b)

    def sync_account(self, msg):
        """Authoritative account sync. Returns True when the harness
        gave an account block (then the local pending ledger must not
        be applied on top of it)."""
        acct = msg.get("account")
        if not isinstance(acct, dict):
            return False
        q = 10 ** self.quote_scale
        cash = fnum(acct.get("cash_quote_units"))
        if cash is not None and cash >= 0:
            self.cash = cash / q
        eq = fnum(acct.get("equity_quote_units"))
        if eq is not None and eq > 0:
            self.equity_hint = eq / q
        pos = acct.get("positions")
        held = {}
        if isinstance(pos, list):
            for p in pos:
                if isinstance(p, dict) and isinstance(
                        p.get("symbol"), str):
                    held[p["symbol"]] = p
        elif isinstance(pos, dict):
            held = {k: v for k, v in pos.items()
                    if isinstance(v, dict)}
        for sym in list(self.qty):
            p = held.get(sym)
            if p is None:
                self.qty[sym] = 0.0
                self.qty_units[sym] = 0
                self.avg[sym] = 0.0
                self.peak[sym] = 0.0
                continue
            units = fnum(p.get("qty", p.get("quantity")))
            if units is None or units < 0:
                continue
            units = int(units)
            self.qty_units[sym] = units
            self.qty[sym] = units / (10 ** self.qty_scale.get(sym, 6))
            cost = fnum(p.get("cost_quote_units"))
            if cost is not None and cost > 0 and self.qty[sym] > 0:
                self.avg[sym] = (cost / q) / self.qty[sym]
            elif self.qty[sym] > 0 and self.avg[sym] == 0 \
                    and self.closes[sym]:
                self.avg[sym] = self.closes[sym][-1]
            if units == 0:
                self.avg[sym] = 0.0
                self.peak[sym] = 0.0
        return True

    def apply_pending(self):
        """Settle last bar's orders into the local ledger at latest close
        (1-bar latency). Skipped for symbols the harness already synced
        is impossible to detect, so sync_account runs AFTER this and
        overwrites with truth whenever provided."""
        for sym, notional in self.pending_buy.items():
            px = self.closes[sym][-1] if self.closes[sym] else 0.0
            if px > 0 and notional > 0:
                q = notional * (1.0 - FEE_SLIP) / px
                tot = self.qty[sym] + q
                self.avg[sym] = ((self.avg[sym] * self.qty[sym] + px * q) / tot
                                 if tot > 0 else px)
                self.qty[sym] = tot
                self.cash -= notional
                self.peak[sym] = max(self.peak[sym], px)
        for sym, q in self.pending_sell.items():
            px = self.closes[sym][-1] if self.closes[sym] else 0.0
            q = min(q, self.qty[sym])
            if px > 0 and q > 0:
                self.cash += q * px * (1.0 - FEE_SLIP)
                self.qty[sym] -= q
                if self.qty[sym] <= 1e-12:
                    self.qty[sym] = 0.0
                    self.avg[sym] = 0.0
                    self.peak[sym] = 0.0
        self.pending_buy.clear()
        self.pending_sell.clear()

    # ---------- indicators / scoring ----------
    def features(self, sym):
        c = self.closes[sym]
        if len(c) < 6:
            return None
        px = c[-1]
        e36 = ema(c, 36)
        window = c[-36:]
        sd = stdev(window) or (px * 0.01)
        z = (px - e36) / sd if sd > 0 else 0.0
        prev_z = None
        if len(c) >= 9:
            e36p = ema(c[:-1], 36)
            sdp = stdev(c[-37:-1]) or sd
            prev_z = (c[-2] - e36p) / sdp if sdp > 0 else z
        e72 = ema(c, 72)
        e36_6ago = ema(c[:-6], 36) if len(c) > 12 else e36
        ret = lambda h: (px / c[-1 - h] - 1.0) if len(c) > h else 0.0
        return {
            "px": px, "z": z, "z_rising": prev_z is not None and z > prev_z,
            "rsi": rsi(c), "ret3": ret(3), "ret12": ret(12),
            "ret48": ret(48), "e36": e36, "e72": e72,
            "trend_ok": (px > 0.97 * e72) and (e36 >= 0.985 * e36_6ago),
            "recovering": px > c[-2] or (prev_z is not None and z > prev_z),
        }

    def score(self, ft, med_ret12):
        """Reversion gauge: best when z is deeply negative but turning."""
        z = ft["z"]
        if z < -3.2:
            rev = 0.4                      # falling knife, not a dip
        elif z < -0.6:
            rev = 2.2 - 0.55 * abs(z + 1.7)   # peak near z=-1.7
        elif z < 0.3:
            rev = 0.55 - 0.8 * z
        else:
            rev = max(-1.2, -0.9 * z)      # extended: no chase (capped)
        if ft["recovering"]:
            rev += 0.45
        if ft["z_rising"]:
            rev += 0.25
        r = ft["rsi"]
        if 32 <= r <= 58:
            rsi_s = 0.7
        elif 25 <= r < 32 or 58 < r <= 66:
            rsi_s = 0.25
        elif r < 25:
            rsi_s = -0.2                   # capitulation, wait
        else:
            rsi_s = -0.7                   # overbought
        rs = max(-1.0, min(1.0, (ft["ret12"] - med_ret12) * 9.0))
        mom = max(-0.6, min(0.6, ft["ret3"] * 14.0))
        # trend-confirm participation: an intact uptrend earns score even
        # at shallow pullbacks, so the book is not left in cash while the
        # basket runs (reversion still decides WHICH names lead).
        trend = 0.0
        if ft["trend_ok"]:
            trend += 0.35
            trend += max(0.0, min(0.55, ft["ret48"] * 2.2))
            if ft["px"] > ft["e36"]:
                trend += 0.2
        return rev + rsi_s + 0.8 * rs + mom + trend

    def basket_vol(self):
        vols = []
        for s in sorted(self.closes):
            c = self.closes[s]
            if len(c) >= 13:
                rets = [c[i] / c[i - 1] - 1.0 for i in range(len(c) - 12, len(c))]
                vols.append(stdev(rets))
        return median(vols)

    def exposure_target(self):
        v = self.basket_vol()
        if v <= 0.008:
            return CALM_EXPOSURE
        if v <= 0.014:
            return 0.95
        if v <= 0.020:
            return 0.82
        if v <= 0.030:
            return 0.60
        return STRESS_EXPOSURE

    def equity(self):
        if self.equity_hint > 0:
            return max(self.equity_hint, 1.0)
        eq = self.cash
        for s in self.qty:
            if self.qty[s] > 0 and self.closes[s]:
                eq += self.qty[s] * self.closes[s][-1]
        return max(eq, 1.0)

    # ---------- orders ----------
    def next_id(self, sym):
        self.oid += 1
        return "lg-%d-%s" % (self.oid, sym)

    def make_buy(self, sym, notional):
        notional = round(notional, 2)
        if notional < self.min_notional:
            return None
        units = int(round(notional * (10 ** self.quote_scale)))
        if units <= 0:
            return None
        self.pending_buy[sym] = self.pending_buy.get(sym, 0.0) + notional
        self.trades += 1
        return {"side": "buy", "client_id": self.next_id(sym), "symbol": sym,
                "notional_quote_units": str(units),
                "max_slippage_bps": SLIP_BPS}

    def make_sell(self, sym, qty):
        qty = min(qty, self.qty[sym])
        if qty <= 0 or (self.closes[sym] and qty * self.closes[sym][-1] < 10.0):
            return None
        # integer qty units as a string; a full exit sells the exact
        # held units the harness reported (no dust, never over)
        scale = 10 ** self.qty_scale.get(sym, 6)
        if qty >= 0.999 * self.qty[sym] and self.qty_units.get(sym, 0) > 0:
            units = self.qty_units[sym]
        else:
            units = int(qty * scale)
        if units <= 0:
            return None
        self.pending_sell[sym] = self.pending_sell.get(sym, 0.0) + qty
        if qty >= 0.9 * self.qty[sym]:
            self.cooldown[sym] = self.bar + 6   # no instant re-entry churn
        self.trades += 1
        return {"side": "sell", "client_id": self.next_id(sym), "symbol": sym,
                "qty": str(units),
                "max_slippage_bps": SLIP_BPS}

    # ---------- main step ----------
    def step(self, msg):
        bars = msg.get("bars")
        rows = []
        if isinstance(bars, list):
            rows = [b for b in bars if isinstance(b, dict)]
        elif isinstance(bars, dict):
            for sym, b in bars.items():
                if isinstance(b, dict):
                    rows.append(dict(b, symbol=b.get("symbol") or sym))
        seen = set()
        for b in rows:
            sym = b.get("symbol") or b.get("s")
            if isinstance(sym, str) and sym not in seen \
                    and self.ingest_bar(b):
                seen.add(sym)
        seq = msg.get("seq")
        if isinstance(seq, (int, float)) and not isinstance(seq, bool) \
                and seq < self.warmup:
            return []          # warm-up: record bars, trading closed
        if not seen:
            return []          # junk/empty batch: no state change
        self.bar += 1
        if not self.sync_account(msg):
            self.apply_pending()
        else:
            self.pending_buy.clear()
            self.pending_sell.clear()
        orders = []

        feats = {s: self.features(s) for s in sorted(self.closes)}
        feats = {s: f for s, f in feats.items() if f}
        if not feats:
            return orders
        med12 = median([f["ret12"] for f in feats.values()])
        scores = {s: self.score(f, med12) for s, f in feats.items()}
        eq = self.equity()

        # --- exits every bar: stop / trail / reversion target ---
        sold = set()
        for s in sorted(self.qty):
            if self.qty[s] <= 0 or s not in feats:
                continue
            px = feats[s]["px"]
            self.peak[s] = max(self.peak[s], px)
            gain = px / self.avg[s] - 1.0 if self.avg[s] > 0 else 0.0
            reason = None
            if gain <= STOP:
                reason = "stop"
            elif gain >= TRAIL_ARM and px <= self.peak[s] * (1.0 - TRAIL):
                reason = "trail"
            elif gain >= TARGET_GAIN or (feats[s]["z"] >= TARGET_Z and gain > 0.05):
                reason = "target"
            elif feats[s]["z"] >= 1.9:
                reason = "extended"
            if reason:
                o = self.make_sell(s, self.qty[s])
                if o:
                    orders.append(o)
                    sold.add(s)

        # --- rebalance every 3rd bar (bar 1 = initial deployment) ---
        pacer_need = (self.bar >= 24 and self.trades < 4) or \
                     (self.bar >= 42 and self.trades < 7) or \
                     (self.bar >= 57 and self.trades < 10)
        if self.bar % REBAL_EVERY != 1 and not pacer_need:
            return orders[:MAX_ORDERS]
        if self.bar > NO_BUY_AFTER:
            return orders[:MAX_ORDERS]

        held = [s for s in sorted(self.qty) if self.qty[s] > 0 and s not in sold]
        # drop held names whose gauge collapsed, freeing slots
        for s in list(held):
            if s in feats and scores[s] < -1.2 and len(orders) < MAX_ORDERS:
                o = self.make_sell(s, self.qty[s])
                if o:
                    orders.append(o)
                    sold.add(s)
                    held.remove(s)

        threshold = 0.25
        if pacer_need:
            threshold = -0.2
        cands = [s for s in feats
                 if feats[s]["trend_ok"] and scores[s] >= threshold
                 and s not in sold
                 and (self.qty[s] > 0 or self.bar >= self.cooldown.get(s, 0))]
        cands.sort(key=lambda s: (-scores[s], s))
        # hysteresis: held names keep their slot unless a challenger beats
        # the weakest held name by a clear margin (cuts churn/fees)
        picks = [s for s in held if scores.get(s, -9) >= -0.2][:MAX_POSITIONS]
        for s in cands:
            if s in picks:
                continue
            if len(picks) < MAX_POSITIONS:
                picks.append(s)
            else:
                weakest = min(picks, key=lambda x: scores.get(x, -9))
                if scores[s] > scores.get(weakest, -9) + 0.8 and weakest not in held:
                    picks.remove(weakest)
                    picks.append(s)
        picks.sort(key=lambda s: (-scores.get(s, -9), s))
        if not picks and pacer_need:
            rest = sorted((s for s in feats if s not in sold),
                          key=lambda s: (-scores[s], s))
            picks = rest[:2]
        if not picks:
            return orders[:MAX_ORDERS]

        exposure = self.exposure_target()
        # softmax-ish weights by score, capped per name
        raw = {s: math.exp(max(-1.5, min(2.5, scores[s])) * 0.55) for s in picks}
        tot = sum(raw.values())
        targets = {s: min(MAX_NAME, exposure * raw[s] / tot) for s in picks}
        # redistribute capped slack once, still respecting the cap
        slack = exposure - sum(targets.values())
        for s in picks:
            if slack <= 0:
                break
            add = min(MAX_NAME - targets[s], slack)
            if add > 0:
                targets[s] += add
                slack -= add

        cash_avail = self.cash + sum(
            self.pending_sell[s] * feats[s]["px"] * (1 - FEE_SLIP)
            for s in self.pending_sell if s in feats)
        # trim overweight held names first
        for s in picks:
            if self.qty[s] > 0 and s in feats:
                cur = self.qty[s] * feats[s]["px"] / eq
                if cur > targets[s] + 0.10 and len(orders) < MAX_ORDERS:
                    excess_qty = (cur - targets[s]) * eq / feats[s]["px"]
                    o = self.make_sell(s, excess_qty)
                    if o:
                        orders.append(o)
                        cash_avail += excess_qty * feats[s]["px"] * (1 - FEE_SLIP)
        for s in picks:
            if len(orders) >= MAX_ORDERS:
                break
            cur_val = self.qty[s] * feats[s]["px"] if s in feats else 0.0
            want = targets[s] * eq - cur_val
            if want < 0.06 * eq and self.qty[s] > 0:
                continue                      # avoid churn
            if want < self.min_notional:
                continue
            notional = min(want, cash_avail * 0.995,
                           MAX_NAME * eq - cur_val)
            if notional < self.min_notional:
                continue
            o = self.make_buy(s, notional)
            if o:
                orders.append(o)
                cash_avail -= notional
        return orders[:MAX_ORDERS]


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
        mtype = msg.get("type")
        if mtype == "done":
            break
        if mtype == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass           # a hello must never kill the loop
            continue
        if mtype == "batch":
            try:
                seq = int(msg.get("seq"))
            except (TypeError, ValueError):
                seq = bot.bar + bot.warmup
            try:
                orders = bot.step(msg)
            except Exception:
                orders = []    # still reply: protocol over strategy
            out.write(json.dumps({"type": "reply", "seq": seq,
                                  "orders": orders},
                                 separators=(",", ":"), sort_keys=True) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
