"""Causal lab core for KZ GitHub experiment (isolated in /workspace/forex-bot-gh).
All features are computed strictly causally: a value at bar i uses only bars <= i, and every bar is
"known" only at its CLOSE time (start + tf). Swing pivots of wing L are confirmed L bars later.
"""
from __future__ import annotations
import json, bisect, math
from collections import defaultdict, Counter
from datetime import datetime, timedelta, timezone
import numpy as np

import os
G = os.environ.get("KZ_HOME", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MYT = timezone(timedelta(hours=8))
INST = {
    18: {"sym": "GOLD", "pip": 0.10, "spread": 0.20, "slipMin": 0.40, "fs": 0.5},
    28: {"sym": "NSDQ100", "pip": 1.0, "spread": 1.84, "slipMin": 1.5, "fs": 5.0},
    11: {"sym": "GBPJPY", "pip": 0.01, "spread": 0.0104, "slipMin": 0.0, "fs": 0.005},
    5: {"sym": "USDJPY", "pip": 0.01, "spread": 0.0032, "slipMin": 0.0, "fs": 0.005},
    2: {"sym": "GBPUSD", "pip": 0.0001, "spread": 0.000065, "slipMin": 0.0, "fs": 0.00005},
}
SYM2ID = {v["sym"]: k for k, v in INST.items()}
TFM = {"M5": 5, "M10": 10, "M15": 15, "M30": 30, "H1": 60}
TIME_STOP_BARS = {"M5": 24, "M10": 20, "M15": 24, "M30": 20, "H1": 24}
MARGIN, LEV, MAXLOSS = 50.0, 20, 7.0
END = datetime(2026, 12, 8, 17, 30, tzinfo=MYT)
WINDOWS = {"3M": END - timedelta(days=91), "1M": END - timedelta(days=30), "2W": END - timedelta(days=14), "1W": END - timedelta(days=7)}
TRAIN_END = datetime(2026, 11, 1, tzinfo=MYT).timestamp()   # train: Sep 1 - Oct 31 MYT ; OOS: Nov 1 - Dec 8


def parse(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


class Series:
    def __init__(self, t, o, h, l, c, tf):
        self.t, self.o, self.h, self.l, self.c, self.tf = t, o, h, l, c, tf
        self.tclose = t + TFM[tf] * 60
        self.n = len(t)
        self._feat = {}


def load_m5(iid):
    rows = json.load(open(f"{G}/data/candles/{iid}_m5.json"))
    t = np.array([parse(r["fromDate"]) for r in rows]); o = np.array([r["open"] for r in rows], float)
    h = np.array([r["high"] for r in rows], float); l = np.array([r["low"] for r in rows], float); c = np.array([r["close"] for r in rows], float)
    return Series(t, o, h, l, c, "M5")


def aggregate(m5, tf):
    if tf == "M5":
        return m5
    sec = TFM[tf] * 60
    b = (m5.t // sec) * sec
    idx = np.flatnonzero(np.r_[True, b[1:] != b[:-1]])
    ends = np.r_[idx[1:], len(b)]
    o = m5.o[idx]; c = m5.c[ends - 1]
    h = np.maximum.reduceat(m5.h, idx); l = np.minimum.reduceat(m5.l, idx)
    return Series(b[idx].astype(float), o, h, l, c, tf)


# ---------------------------------------------------------------- causal indicators
def ema(x, n):
    a = 2 / (n + 1); out = np.empty_like(x); out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def atr(s, n=14):
    pc = np.r_[s.c[0], s.c[:-1]]
    tr = np.maximum(s.h - s.l, np.maximum(abs(s.h - pc), abs(s.l - pc)))
    out = np.empty_like(tr); out[0] = tr[0]; a = 1 / n
    for i in range(1, len(tr)):
        out[i] = a * tr[i] + (1 - a) * out[i - 1]
    return out


def raw_pivots(s, L):
    """Same pivot definition as smartmoneyconcepts.swing_highs_lows (centered window of 2L bars), BEFORE its
    non-causal cleanup. Returns (is_high, is_low) at the PIVOT bar index (needs L future bars -> not causal yet)."""
    import pandas as pd
    H = pd.Series(s.h); Lw = pd.Series(s.l); w = 2 * L
    ish = (H == H.shift(-(w // 2)).rolling(w).max()).values
    isl = (Lw == Lw.shift(-(w // 2)).rolling(w).min()).values
    return ish, isl


def causal_swings(s, L):
    """For each bar i: level/index of the latest swing high/low CONFIRMED by the close of bar i (pivot j confirmed at
    j+L, i.e. only if j+L <= i). Also BOS trend state and 'unswept' flags. 100% causal."""
    key = ("sw", L)
    if key in s._feat:
        return s._feat[key]
    ish, isl = raw_pivots(s, L)
    n = s.n
    shl = np.full(n, np.nan); shi = np.full(n, -1); sll = np.full(n, np.nan); sli = np.full(n, -1)
    trend = np.zeros(n); hi_swept = np.zeros(n, bool); lo_swept = np.zeros(n, bool)
    cur_h = np.nan; cur_hi = -1; cur_l = np.nan; cur_li = -1; tr = 0; hs = False; ls = False
    for i in range(n):
        j = i - L
        if j >= 0:
            if ish[j]:
                cur_h, cur_hi, hs = s.h[j], j, False
            if isl[j]:
                cur_l, cur_li, ls = s.l[j], j, False
        shl[i], shi[i], sll[i], sli[i] = cur_h, cur_hi, cur_l, cur_li
        hi_swept[i], lo_swept[i] = hs, ls          # swept BEFORE bar i
        if not np.isnan(cur_h) and s.c[i] > cur_h and not hs:
            tr = 1
        if not np.isnan(cur_l) and s.c[i] < cur_l and not ls:
            tr = -1
        if not np.isnan(cur_h) and s.h[i] > cur_h:
            hs = True
        if not np.isnan(cur_l) and s.l[i] < cur_l:
            ls = True
        trend[i] = tr      # BOS trend AFTER bar i closed (known at close of i)
    out = dict(shl=shl, shi=shi, sll=sll, sli=sli, trend=trend, hs=hi_swept, ls=lo_swept)
    s._feat[key] = out
    return out


def causal_fvg(s):
    """FVG with the smartmoneyconcepts definition, re-indexed to the bar where it becomes KNOWN (the 3rd candle).
    bull at k: low[k] > high[k-2] and candle k-1 bullish. zone [high[k-2], low[k]]."""
    n = s.n
    bull = np.zeros(n, bool); bear = np.zeros(n, bool); top = np.full(n, np.nan); bot = np.full(n, np.nan)
    for k in range(2, n):
        if s.l[k] > s.h[k - 2] and s.c[k - 1] > s.o[k - 1]:
            bull[k] = True; top[k] = s.l[k]; bot[k] = s.h[k - 2]
        elif s.h[k] < s.l[k - 2] and s.c[k - 1] < s.o[k - 1]:
            bear[k] = True; top[k] = s.l[k - 2]; bot[k] = s.h[k]
    return bull, bear, top, bot


def myt_hm(ts):
    return ((ts + 8 * 3600) % 86400) / 60.0


def session_of(ts):
    hm = myt_hm(ts)
    if 7 * 60 <= hm < 16 * 60: return "asia"
    if 16 * 60 <= hm < 21 * 60: return "london"
    if 21 * 60 <= hm < 23 * 60: return "ny"
    return "overnight"


def rule_ok(ts):
    """KZ time rules for a LIVE entry at ts: no 00:00-08:00 MYT, no Fri>=23:00, no Sat/Sun (06-07 inside ban)."""
    d = datetime.fromtimestamp(ts, MYT); hm = d.hour * 60 + d.minute
    if hm < 8 * 60: return False
    if d.weekday() == 4 and hm >= 23 * 60: return False
    if d.weekday() >= 5: return False
    return True


def sat_close(ts):
    d = datetime.fromtimestamp(ts, MYT)
    sat = (d + timedelta(days=(5 - d.weekday()) % 7)).replace(hour=3, minute=0, second=0, microsecond=0)
    if sat.timestamp() <= ts:
        sat += timedelta(days=7)
    return sat.timestamp()


class Market:
    def __init__(self):
        self.m5 = {iid: load_m5(iid) for iid in INST}
        self.tfs = {}
        for iid in INST:
            for tf in TFM:
                self.tfs[(iid, tf)] = aggregate(self.m5[iid], tf)

    def px(self, iid, ts):
        s = self.m5[iid]; i = bisect.bisect_right(s.tclose, ts) - 1
        return s.c[max(i, 0)]

    def risk_usd(self, iid, entry, dist, ts, margin=MARGIN):
        m = INST[iid]; sp = m["spread"]; slip = max(0.5 * sp + m["pip"], m["slipMin"]); fs = m["fs"]
        exp = margin * LEV; d = dist + slip + fs
        if iid == 11: return d * (exp / self.px(2, ts)) / self.px(5, ts)
        if iid == 5: return d * exp / self.px(5, ts)
        return d * exp / entry


def make_trade(mk, strat, iid, tf, direction, i, s, sl_struct, rr, atrv, extra=None):
    """Signal at close of bar i. Entry = close (+spread for buys). SL beyond structure + 0.1 ATR, min distance
    1 ATR + spread + slip (KZ build_order rule). TP = rr * dist. None if risk > $7 (incl. slip + fill slip)."""
    m = INST[iid]; sp = m["spread"]; slip = max(0.5 * sp + m["pip"], m["slipMin"])
    T = s.tclose[i]; c = s.c[i]
    entry = c + sp if direction == 1 else c
    buf = 0.1 * atrv; mind = 1.0 * atrv + sp + slip
    if direction == 1:
        sl = min(sl_struct - buf, entry - mind); dist = entry - sl; tp = entry + rr * dist
    else:
        sl = max(sl_struct + sp + buf, entry + mind); dist = sl - entry; tp = entry - rr * dist
    if dist <= 0: return None
    risk = mk.risk_usd(iid, entry, dist, T)
    if risk > MAXLOSS: return None
    t = dict(strat=strat, iid=iid, sym=m["sym"], tf=tf, dir=direction, T=T, entry=entry, sl=sl, tp=tp, rr=rr, riskUsd=risk,
             session=session_of(T), atr=atrv)
    if extra: t.update(extra)
    return t


def simulate(mk, t, exit_rule=None):
    """M5-path exits. exit_rule: be (R trigger), lock, trail_start, trail_dist, early_sl (R), early_sl_bars, ts_mult.
    SL before TP on the same bar (conservative); stop moves apply from the next bar. Shorts on ask."""
    er = exit_rule or {}
    s = mk.m5[t["iid"]]; sp = INST[t["iid"]]["spread"]; buy = t["dir"] == 1
    e, sl0, tp = t["entry"], t["sl"], t["tp"]; risk = abs(e - sl0)
    T = t["T"]; lim = T + 60 * TFM[t["tf"]] * TIME_STOP_BARS[t["tf"]] * er.get("ts_mult", 1.0)
    fc = sat_close(T)
    i = bisect.bisect_left(s.t, T)
    sl = sl0; mfe = 0.0; nb = 0
    be, lock, tst, tdist = er.get("be"), er.get("lock", 0.05), er.get("trail_start"), er.get("trail_dist", 1.0)
    esl, eslb = er.get("early_sl"), er.get("early_sl_bars", 6)
    for j in range(i, s.n):
        end = s.t[j] + 300
        hi = s.h[j] + (0 if buy else sp); lo = s.l[j] + (0 if buy else sp)
        if buy:
            if lo <= sl:
                R = (sl - e) / risk; return dict(R=R, exit="SL" if sl == sl0 else ("BE" if R < 0.5 else "TRAIL"), closeT=end, mfe=mfe)
            if hi >= tp: return dict(R=(tp - e) / risk, exit="TP", closeT=end, mfe=mfe)
        else:
            if hi >= sl:
                R = (e - sl) / risk; return dict(R=R, exit="SL" if sl == sl0 else ("BE" if R < 0.5 else "TRAIL"), closeT=end, mfe=mfe)
            if lo <= tp: return dict(R=(e - tp) / risk, exit="TP", closeT=end, mfe=mfe)
        nb += 1
        mfe = max(mfe, ((hi - e) if buy else (e - lo)) / risk)
        rnow = ((s.c[j] - e) if buy else (e - s.c[j] - sp)) / risk
        if be is not None and mfe >= be:
            nsl = e + lock * risk if buy else e - lock * risk
            sl = max(sl, nsl) if buy else min(sl, nsl)
        if tst is not None and mfe >= tst:
            nsl = e + (mfe - tdist) * risk if buy else e - (mfe - tdist) * risk
            sl = max(sl, nsl) if buy else min(sl, nsl)
        if esl is not None and nb >= eslb and mfe < 0.3 and rnow <= -esl:
            return dict(R=rnow, exit="ESL", closeT=end, mfe=mfe)
        if end >= lim or end >= fc:
            return dict(R=max(-1.0, rnow), exit="TIME", closeT=end, mfe=mfe)
    return None


def run_trades(mk, sigs, exit_rule=None, cooldown_min=30, rule_filter=True):
    """KZ live rules (time rules + 30-min cooldown per strat/iid/tf/dir), then exits."""
    out = []; last = {}
    for t in sorted(sigs, key=lambda x: x["T"]):
        ot = t["T"] + 60
        if rule_filter and not rule_ok(ot):
            continue
        k = (t["strat"], t["iid"], t["tf"], t["dir"])
        if k in last and ot - last[k] < cooldown_min * 60:
            continue
        er = exit_rule(t) if callable(exit_rule) else exit_rule
        r = simulate(mk, t, er)
        if r is None:
            continue
        last[k] = ot
        out.append(dict(t, openT=ot, R=r["R"], usd=r["R"] * t["riskUsd"], exit=r["exit"], closeT=r["closeT"], mfe=r["mfe"]))
    return out


def trading_days(t0, t1):
    d, n = t0, 0
    while d < t1:
        n += d.astimezone(MYT).weekday() < 5
        d += timedelta(days=1)
    return max(n, 1)


def stats(xs, days=None):
    n = len(xs)
    if not n:
        return {"trades": 0, "tradesPerDay": 0, "winRate": 0, "pf": 0, "avgR": 0, "pnl": 0, "maxDD": 0}
    w = sum(1 for t in xs if t["usd"] > 0)
    gw = sum(t["usd"] for t in xs if t["usd"] > 0); gl = -sum(t["usd"] for t in xs if t["usd"] < 0)
    eq = peak = dd = 0.0
    for t in sorted(xs, key=lambda t: t["closeT"]):
        eq += t["usd"]; peak = max(peak, eq); dd = max(dd, peak - eq)
    return {"trades": n, "tradesPerDay": round(n / days, 1) if days else None, "winRate": round(100 * w / n, 1),
            "pf": round(gw / gl, 2) if gl else 99.0, "avgR": round(sum(t["R"] for t in xs) / n, 3),
            "pnl": round(gw - gl, 2), "maxDD": round(dd, 2)}


def windows(xs, key="openT"):
    out = {}
    for h, t0 in WINDOWS.items():
        ys = [t for t in xs if t0.timestamp() <= t[key] < END.timestamp()]
        out[h] = stats(ys, trading_days(t0, END))
    ys = [t for t in xs if TRAIN_END <= t[key] < END.timestamp()]
    out["OOS"] = stats(ys, trading_days(datetime.fromtimestamp(TRAIN_END, MYT), END))
    ys = [t for t in xs if t[key] < TRAIN_END]
    out["TRAIN"] = stats(ys, trading_days(datetime(2026, 9, 1, tzinfo=MYT), datetime.fromtimestamp(TRAIN_END, MYT)))
    return out


def account200(xs, start=200.0, margin=MARGIN):
    """$200 compounding cash/margin sim: no max positions, no daily stop; margin = equity/4 clamped $50-70
    (risk scaled with margin, capped so loss <= $7); skip when free cash < margin."""
    events = sorted(xs, key=lambda t: t["openT"]); open_ = []; cash = start; peak = start; dd = 0; skipped = 0; taken = 0
    def eqv():
        return cash + sum(x["_m"] for x in open_)
    for t in events:
        for o in sorted([o for o in open_ if o["closeT"] <= t["openT"]], key=lambda o: o["closeT"]):
            open_.remove(o); cash += o["_m"] + o["usd"] * o["_m"] / margin
            e = eqv(); peak = max(peak, e); dd = max(dd, peak - e)
        m = min(70.0, max(50.0, eqv() / 4))
        if t["riskUsd"] * m / margin > MAXLOSS:
            m = max(margin, MAXLOSS / t["riskUsd"] * margin)
        if cash < m:
            skipped += 1; continue
        cash -= m; o = dict(t); o["_m"] = m; open_.append(o); taken += 1
    for o in sorted(open_, key=lambda o: o["closeT"]):
        open_.remove(o); cash += o["_m"] + o["usd"] * o["_m"] / margin
        e = eqv(); peak = max(peak, e); dd = max(dd, peak - e)
    return {"end": round(cash, 2), "retPct": round(100 * (cash - start) / start, 1), "maxDD": round(dd, 2), "taken": taken, "skippedCash": skipped}


def fmt(nm, s):
    return "| %s | %d | %s | %s%% | %s | %+.3f | %+.2f | %.2f |" % (nm, s['trades'], s['tradesPerDay'], s['winRate'], s['pf'], s['avgR'], s['pnl'], s['maxDD'])

HDR = "| variant | trades | /day | WR | PF | avgR | net USD | maxDD USD |\n|---|---|---|---|---|---|---|---|"
