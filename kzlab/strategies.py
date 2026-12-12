"""Causal signal generators. Every signal is decided at the CLOSE of bar i using bars <= i only.
HTF context is taken from the last HTF bar whose close time <= signal time."""
from __future__ import annotations
import bisect
import numpy as np
from . import core
from .core import INST, TFM

HTF_OF = {"M5": "M15", "M10": "H1", "M15": "H1", "M30": "H1"}


class Ctx:
    def __init__(self, mk, iid, tf):
        self.mk, self.iid, self.tf = mk, iid, tf
        self.s = mk.tfs[(iid, tf)]
        s = self.s
        f = s._feat
        if "atr" not in f:
            f["atr"] = core.atr(s); f["e20"] = core.ema(s.c, 20); f["e50"] = core.ema(s.c, 50)
        self.atr, self.e20, self.e50 = f["atr"], f["e20"], f["e50"]
        self.H = mk.tfs[(iid, HTF_OF.get(tf, "H1"))]
        hf = self.H._feat
        if "e20" not in hf:
            hf["atr"] = core.atr(self.H); hf["e20"] = core.ema(self.H.c, 20); hf["e50"] = core.ema(self.H.c, 50)
        self.hsw = core.causal_swings(self.H, 3)

    def htf_idx(self, T):
        return bisect.bisect_right(self.H.tclose, T) - 1

    def htf_bias(self, T, mode):
        """+1/-1/0. 'bos' = HTF BOS trend; 'ema' = HTF EMA20 vs EMA50 + close; 'both'."""
        k = self.htf_idx(T)
        if k < 60: return 0
        b1 = int(self.hsw["trend"][k])
        hf = self.H._feat
        b2 = 1 if (hf["e20"][k] > hf["e50"][k] and self.H.c[k] > hf["e20"][k]) else (-1 if (hf["e20"][k] < hf["e50"][k] and self.H.c[k] < hf["e20"][k]) else 0)
        if mode == "bos": return b1
        if mode == "ema": return b2
        if mode == "both": return b1 if b1 == b2 else 0
        return 0


def _bias_ok(d, bias, mode):
    if mode == "none": return True
    if mode == "notagainst": return bias != -d
    return bias == d


def _sess_levels(s):
    """Causal Asia range (08:00-15:00 MYT, same day, available from 15:00) and previous MYT-day high/low."""
    n = s.n
    day = ((s.t + 8 * 3600) // 86400).astype(np.int64)
    hm = core.myt_hm(s.t)
    ah = np.full(n, np.nan); al = np.full(n, np.nan); pdh = np.full(n, np.nan); pdl = np.full(n, np.nan)
    cur_d = None; dh = -np.inf; dl = np.inf; prev = (np.nan, np.nan); a_h = -np.inf; a_l = np.inf
    for i in range(n):
        if day[i] != cur_d:
            if cur_d is not None: prev = (dh, dl)
            cur_d = day[i]; dh = -np.inf; dl = np.inf; a_h = -np.inf; a_l = np.inf
        pdh[i], pdl[i] = prev
        if hm[i] >= 15 * 60 and a_h > -np.inf:
            ah[i], al[i] = a_h, a_l
        if 8 * 60 <= hm[i] < 15 * 60:
            a_h = max(a_h, s.h[i]); a_l = min(a_l, s.l[i])
        dh = max(dh, s.h[i]); dl = min(dl, s.l[i])
    return ah, al, pdh, pdl


def sweep(mk, iid, tf, L=3, wick=0.5, bias="none", levels=("swing",), rr=1.5, maxdepth=1.5, tag="SWEEP"):
    """Liquidity sweep + rejection: bar wicks through an unswept liquidity level and closes back inside."""
    cx = Ctx(mk, iid, tf); s = cx.s; sw = core.causal_swings(s, L)
    if "sl" not in s._feat: s._feat["sl"] = _sess_levels(s)
    ah, al, pdh, pdl = s._feat["sl"]
    out = []
    for i in range(60, s.n):
        a = cx.atr[i]; rng = s.h[i] - s.l[i]
        if rng <= 0 or a <= 0: continue
        cand = []
        hiL = []; loL = []
        if "swing" in levels:
            if not np.isnan(sw["shl"][i]) and not sw["hs"][i]: hiL.append(sw["shl"][i])
            if not np.isnan(sw["sll"][i]) and not sw["ls"][i]: loL.append(sw["sll"][i])
        if "asia" in levels and not np.isnan(ah[i]):
            hiL.append(ah[i]); loL.append(al[i])
        if "pd" in levels and not np.isnan(pdh[i]):
            hiL.append(pdh[i]); loL.append(pdl[i])
        for X in hiL:
            if s.h[i] > X and s.c[i] < X and (s.h[i] - max(s.o[i], s.c[i])) >= wick * rng and s.h[i] - X <= maxdepth * a and s.h[i-1] <= X:
                cand.append((-1, s.h[i])); break
        for X in loL:
            if s.l[i] < X and s.c[i] > X and (min(s.o[i], s.c[i]) - s.l[i]) >= wick * rng and X - s.l[i] <= maxdepth * a and s.l[i-1] >= X:
                cand.append((1, s.l[i])); break
        for d, ext in cand:
            if not _bias_ok(d, cx.htf_bias(s.tclose[i], "bos" if bias != "none" else "none"), bias): continue
            t = core.make_trade(mk, tag, iid, tf, d, i, s, ext, rr, a)
            if t: out.append(t)
    return out


def bos_fvg(mk, iid, tf, L=3, max_age=12, bias="none", rr=1.5, tag="BOSFVG"):
    """BOS in trend direction, then first pullback into a fresh FVG formed after the BOS, rejection close."""
    cx = Ctx(mk, iid, tf); s = cx.s; sw = core.causal_swings(s, L)
    if "fvg" not in s._feat: s._feat["fvg"] = core.causal_fvg(s)
    bull, bear, top, bot = s._feat["fvg"]
    out = []; act = None   # (dir, k, top, bot)
    for i in range(60, s.n):
        tr = sw["trend"][i - 1]
        if act is not None:
            d, k, tp_, bt_ = act
            if d != tr or i - k > max_age: act = None
            elif d == 1 and s.c[i] < bt_: act = None
            elif d == -1 and s.c[i] > tp_: act = None
            elif d == 1 and s.l[i] <= tp_ and s.c[i] > tp_ and s.c[i] > s.o[i]:
                if _bias_ok(1, cx.htf_bias(s.tclose[i], "bos"), bias):
                    t = core.make_trade(mk, tag, iid, tf, 1, i, s, min(bt_, s.l[i]), rr, cx.atr[i])
                    if t: out.append(t)
                act = None
            elif d == -1 and s.h[i] >= bt_ and s.c[i] < bt_ and s.c[i] < s.o[i]:
                if _bias_ok(-1, cx.htf_bias(s.tclose[i], "bos"), bias):
                    t = core.make_trade(mk, tag, iid, tf, -1, i, s, max(tp_, s.h[i]), rr, cx.atr[i])
                    if t: out.append(t)
                act = None
        # register new FVG known at close of i (in trend direction), used from bar i+1
        if bull[i] and sw["trend"][i] == 1: act = (1, i, top[i], bot[i])
        elif bear[i] and sw["trend"][i] == -1: act = (-1, i, top[i], bot[i])
    return out


def ema_pb(mk, iid, tf, touch=0.3, bias="both", rr=1.5, tag="EMAPB"):
    """MTF trend pullback: HTF bias, pullback to EMA20 within 3 bars, trigger close > prior high above EMA20."""
    cx = Ctx(mk, iid, tf); s = cx.s; out = []
    for i in range(60, s.n):
        a = cx.atr[i]; e = cx.e20[i]
        b = cx.htf_bias(s.tclose[i], bias if bias != "none" else "ema")
        if b == 0: continue
        if b == 1 and cx.e20[i] > cx.e50[i] and min(s.l[i-2:i+1]) <= e + touch * a and s.c[i] > s.h[i-1] and s.c[i] > e + 0.1 * a and s.h[i]-s.l[i] < 2 * a:
            t = core.make_trade(mk, tag, iid, tf, 1, i, s, min(s.l[i-4:i+1]), rr, a)
            if t: out.append(t)
        if b == -1 and cx.e20[i] < cx.e50[i] and max(s.h[i-2:i+1]) >= e - touch * a and s.c[i] < s.l[i-1] and s.c[i] < e - 0.1 * a and s.h[i]-s.l[i] < 2 * a:
            t = core.make_trade(mk, tag, iid, tf, -1, i, s, max(s.h[i-4:i+1]), rr, a)
            if t: out.append(t)
    return out


def orb(mk, iid, tf="M5", bias="none", rr=1.5, tag="ORB", opens=((15, 0), (21, 30)), orm=30, until=150):
    """Session open-range breakout (London 15:00 / NY 21:30 MYT): first close beyond the opening range after it
    formed, within 'until' minutes; SL = opposite side of the range (or 1 ATR min). One trade per side per session."""
    cx = Ctx(mk, iid, tf); s = cx.s; out = []
    hm = core.myt_hm(s.t); day = ((s.t + 8 * 3600) // 86400).astype(np.int64)
    for (oh, om) in opens:
        o0 = oh * 60 + om
        cur = None; rh = -np.inf; rl = np.inf; done = set()
        for i in range(60, s.n):
            if day[i] != cur:
                cur = day[i]; rh = -np.inf; rl = np.inf; done = set()
            m = hm[i]
            if o0 <= m < o0 + orm:
                rh = max(rh, s.h[i]); rl = min(rl, s.l[i]); continue
            if not (o0 + orm <= m < o0 + until) or rh == -np.inf: continue
            a = cx.atr[i]
            if s.c[i] > rh and 1 not in done and _bias_ok(1, cx.htf_bias(s.tclose[i], "ema"), bias):
                done.add(1); t = core.make_trade(mk, tag, iid, tf, 1, i, s, max(rl, s.c[i] - 2.5 * a), rr, a)
                if t: out.append(t)
            if s.c[i] < rl and -1 not in done and _bias_ok(-1, cx.htf_bias(s.tclose[i], "ema"), bias):
                done.add(-1); t = core.make_trade(mk, tag, iid, tf, -1, i, s, min(rh, s.c[i] + 2.5 * a), rr, a)
                if t: out.append(t)
    return out


def squeeze(mk, iid, tf, nsq=6, bias="notagainst", rr=1.5, tag="SQZ"):
    """Volatility squeeze (BB20/2 inside KC20/1.5ATR for >= nsq bars) -> release close beyond the band."""
    cx = Ctx(mk, iid, tf); s = cx.s; out = []
    import pandas as pd
    c = pd.Series(s.c); ma = c.rolling(20).mean().values; sd = c.rolling(20).std(ddof=0).values
    ub, lb = ma + 2 * sd, ma - 2 * sd; ku, kl = ma + 1.5 * cx.atr, ma - 1.5 * cx.atr
    sq = (ub < ku) & (lb > kl); run = 0
    for i in range(60, s.n):
        prev = run
        run = run + 1 if sq[i] else 0
        if sq[i] or prev < nsq: continue
        a = cx.atr[i]; b = cx.htf_bias(s.tclose[i], "ema")
        if s.c[i] > ub[i] and s.c[i] > s.o[i] and _bias_ok(1, b, bias):
            t = core.make_trade(mk, tag, iid, tf, 1, i, s, min(s.l[i-nsq:i+1]), rr, a)
            if t: out.append(t)
        elif s.c[i] < lb[i] and s.c[i] < s.o[i] and _bias_ok(-1, b, bias):
            t = core.make_trade(mk, tag, iid, tf, -1, i, s, max(s.h[i-nsq:i+1]), rr, a)
            if t: out.append(t)
    return out


def range_fade(mk, iid, tf, rr=1.5, tag="FADE", hours=(8, 15), k=2.0, flat=0.15):
    """Asian-hours mean reversion: bar pierces BB(20,k) and closes back inside with a rejection wick while the
    HTF is flat (|EMA20-EMA50| < flat*HTF ATR)."""
    cx = Ctx(mk, iid, tf); s = cx.s; out = []
    import pandas as pd
    c = pd.Series(s.c); ma = c.rolling(20).mean().values; sd = c.rolling(20).std(ddof=0).values
    ub, lb = ma + k * sd, ma - k * sd; hm = core.myt_hm(s.t); hf = cx.H._feat
    for i in range(60, s.n):
        if not (hours[0] * 60 <= hm[i] < hours[1] * 60): continue
        kk = cx.htf_idx(s.tclose[i])
        if kk < 60 or abs(hf["e20"][kk] - hf["e50"][kk]) > flat * hf["atr"][kk] * 4: continue
        a = cx.atr[i]; rng = s.h[i] - s.l[i]
        if rng <= 0: continue
        if s.l[i] < lb[i] and s.c[i] > lb[i] and (min(s.o[i], s.c[i]) - s.l[i]) >= 0.4 * rng:
            t = core.make_trade(mk, tag, iid, tf, 1, i, s, s.l[i], rr, a)
            if t: out.append(t)
        elif s.h[i] > ub[i] and s.c[i] < ub[i] and (s.h[i] - max(s.o[i], s.c[i])) >= 0.4 * rng:
            t = core.make_trade(mk, tag, iid, tf, -1, i, s, s.h[i], rr, a)
            if t: out.append(t)
    return out
