#!/usr/bin/env python3
"""Daily multi-window review (3M / 1M / 2W / 1W) + optional weekly re-selection of strategy cells.

  python review.py              # rolling-WF backtest of the deployed rule set, writes reports/latest.md (+ dated copy)
  python review.py --reselect   # also writes config/cells.json for the coming week (Monday job)

Selection rule (frozen by Optuna on Sep-Oct 2026 data only, see EXPERIMENT_REPORT.md): every Monday pick, per
(family, symbol, TF, session) slot, the best variant over the trailing 42 days if n >= 13, PF >= 1.88, avgR >= 0.374,
families BOSFVG / SQZ / FADE, TP 1.5R, fixed exits. Drift flag when 2W PF < 1.1 or 1W net < -30 USD."""
import argparse, json, os, sys, time
from collections import defaultdict
from datetime import datetime, timedelta
HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("KZ_HOME", HERE); sys.path.insert(0, HERE)
from kzlab import core
from kzlab.registry import VARIANTS, generate

P = json.load(open(os.path.join(HERE, "config", "selection.json")))


def build_lib(mk):
    lib = {}
    for nm, (fam, fn, kw) in VARIANTS.items():
        if fam not in P["fams"]: continue
        tfs = ("M5",) if fam == "ORB" else tuple(P["tfs"])
        for tf in tfs:
            for rr in P["rrs"]:
                sig = []
                for iid in core.INST: sig += generate(mk, nm, iid, tf, rr)
                lib[(nm, tf, rr)] = core.run_trades(mk, sig)
    return lib


def select(lib, a, b):
    best = {}
    for (nm, tf, rr), trades in lib.items():
        g = defaultdict(list)
        for t in trades:
            if a <= t["openT"] < b: g[(t["sym"], t["session"])].append(t)
        for (sym, ses), v in g.items():
            n = len(v); R = sum(x["R"] for x in v)
            gw = sum(x["usd"] for x in v if x["usd"] > 0); gl = -sum(x["usd"] for x in v if x["usd"] < 0); pf = gw / gl if gl else 99
            if n >= P["min_n"] and pf >= P["min_pf"] and R / n >= P["min_avgR"]:
                slot = (VARIANTS[nm][0], sym, tf, ses)
                if slot not in best or R > best[slot]["trainR"]:
                    best[slot] = dict(variant=nm, fam=VARIANTS[nm][0], sym=sym, tf=tf, session=ses, rr=rr, trainN=n, trainR=round(R, 2), trainPf=round(pf, 2), exit={})
    return list(best.values())


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--reselect", action="store_true"); a = ap.parse_args()
    mk = core.Market(); lib = build_lib(mk)
    end = max(float(s.tclose[-1]) for s in mk.m5.values())
    start = min(float(s.t[0]) for s in mk.m5.values())
    d = datetime.fromtimestamp(start, core.MYT); d = (d + timedelta(days=(7 - d.weekday()) % 7)).replace(hour=0, minute=0, second=0, microsecond=0)
    trades = []
    while d.timestamp() < end:
        m = d.timestamp()
        if m - start >= 21 * 86400:
            sel = select(lib, max(start, m - P["lb"] * 86400), m)
            keys = {(c["variant"], c["tf"], c["rr"], c["sym"], c["session"]) for c in sel}
            for (nm, tf, rr), v in lib.items():
                trades += [t for t in v if m <= t["openT"] < m + 7 * 86400 and (nm, tf, rr, t["sym"], t["session"]) in keys]
        d += timedelta(days=7)
    E = datetime.fromtimestamp(end, core.MYT)
    L = ["# KZ-GH review %s MYT (data to %s MYT)" % (datetime.now(core.MYT).strftime("%Y-%m-%d %H:%M"), E.strftime("%Y-%m-%d %H:%M")), "",
         "Rolling walk-forward (weekly re-selection on trailing data only), KZ time rules, 30-min cooldown, max loss 7 USD.", "", core.HDR]
    flags = []
    for h, days in (("3M", 91), ("1M", 30), ("2W", 14), ("1W", 7)):
        t0 = E - timedelta(days=days)
        ys = [t for t in trades if t0.timestamp() <= t["openT"] < end]
        s = core.stats(ys, core.trading_days(t0, E)); L.append(core.fmt(h, s))
        if h == "2W" and s["trades"] >= 20 and s["pf"] < 1.1: flags.append("2W PF %s < 1.1" % s["pf"])
        if h == "1W" and s["pnl"] < -30: flags.append("1W net %s < -30" % s["pnl"])
    L += ["", "Drift flags: " + (", ".join(flags) if flags else "none")]
    if a.reselect:
        cells = select(lib, end - P["lb"] * 86400, end)
        json.dump({"selectedAt": E.isoformat(), "rule": P, "cells": cells}, open(os.path.join(HERE, "config", "cells.json"), "w"), indent=1)
        L += ["", "Re-selected %d cells for the coming week (config/cells.json)." % len(cells)]
    os.makedirs(os.path.join(HERE, "reports"), exist_ok=True)
    txt = "\n".join(L) + "\n"
    open(os.path.join(HERE, "reports", "latest.md"), "w").write(txt)
    open(os.path.join(HERE, "reports", "review_%s.md" % datetime.now(core.MYT).strftime("%Y%m%d")), "w").write(txt)
    open(os.path.join(HERE, "reports", "drift.flag"), "w").write("\n".join(flags))
    print(txt)


if __name__ == "__main__":
    main()
