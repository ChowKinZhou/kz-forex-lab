#!/usr/bin/env python3
"""KZ-GH 24/7 scanner (zero AI usage). One pass = update candles -> run the deployed causal strategy cells on bars that
closed since the last pass -> paper-book + exits -> alert only on high-conviction signals.

  python scanner.py                 # normal pass (GitHub Actions cron or daemon.py)
  python scanner.py --no-fetch      # use data/candles as-is (offline / tests)
  python scanner.py --dry-run       # no state writes, no alerts

Guards (MYT): no new entries 00:00-08:00, Fri >= 23:00, weekend; paper positions force-closed before Sat 03:00.
If nothing is open and we are outside the live window, the pass exits in < 1 s (saves Actions minutes)."""
import argparse, json, os, sys, time, urllib.request
from datetime import datetime
HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("KZ_HOME", HERE)
sys.path.insert(0, HERE)
from kzlab import core, feeds
from kzlab.registry import generate

STATE = os.path.join(HERE, "state"); CFG = os.path.join(HERE, "config")


def jload(p, d):
    return json.load(open(p)) if os.path.exists(p) else d


def alert(text):
    """Telegram / generic webhook / GitHub issue - whichever secrets are configured. Never raises."""
    sent = []
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    try:
        if tok and chat:
            data = json.dumps({"chat_id": chat, "text": text}).encode()
            urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data, {"Content-Type": "application/json"}), timeout=15)
            sent.append("telegram")
        hook = os.environ.get("ALERT_WEBHOOK_URL")
        if hook:
            urllib.request.urlopen(urllib.request.Request(hook, json.dumps({"text": text}).encode(), {"Content-Type": "application/json"}), timeout=15)
            sent.append("webhook")
        if os.environ.get("GITHUB_TOKEN") and os.environ.get("GITHUB_REPOSITORY") and os.environ.get("ALERT_VIA_ISSUE") == "1":
            req = urllib.request.Request(f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/issues",
                                         json.dumps({"title": text.splitlines()[0][:120], "body": text, "labels": ["signal"]}).encode(),
                                         {"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"], "Accept": "application/vnd.github+json"})
            urllib.request.urlopen(req, timeout=15); sent.append("issue")
    except Exception as e:
        print("alert failed:", e)
    return sent


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument("--no-fetch", action="store_true"); ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true"); a = ap.parse_args(argv)
    os.makedirs(STATE, exist_ok=True)
    now = time.time()
    book = jload(os.path.join(STATE, "paper_book.json"), {"open": [], "closed": [], "lastScanT": 0, "cooldown": {}})
    if not a.force and not core.rule_ok(now + 60) and not book["open"]:
        print("outside live window (MYT 00-08 / Fri 23+ / weekend) and nothing open -> exit"); return 0
    if not a.no_fetch:
        basis = jload(os.path.join(CFG, "feed.json"), {}).get("basis", {})
        for sym, iid in core.SYM2ID.items():
            try:
                feeds.merge(f"{core.G}/data/candles/{iid}_m5.json", feeds.fetch_yahoo_m5(sym), basis=float(basis.get(sym, 0)))
            except Exception as e:
                print("fetch failed", sym, e)
    mk = core.Market()
    cells = jload(os.path.join(CFG, "cells.json"), {"cells": []})["cells"]
    last_T = book.get("lastScanT") or (now - 3600)
    new = []
    for c in cells:
        iid = core.SYM2ID[c["sym"]]
        for t in generate(mk, c["variant"], iid, c["tf"], c["rr"]):
            if t["T"] <= last_T or t["T"] > now or t["session"] != c["session"]:
                continue
            ot = t["T"] + 60
            if not core.rule_ok(ot):
                continue
            k = "%s|%s|%s|%s" % (t["strat"], t["iid"], t["tf"], t["dir"])
            if ot - book["cooldown"].get(k, 0) < 30 * 60:
                continue
            book["cooldown"][k] = ot
            t.update(openT=ot, cell=c, exitRule=c.get("exit", {}))
            new.append(t)
    still = []
    for t in book["open"] + new:
        r = core.simulate(mk, t, t.get("exitRule") or {})
        if r is None:
            still.append(t); continue
        t.update(R=r["R"], usd=r["R"] * t["riskUsd"], exit=r["exit"], closeT=r["closeT"])
        book["closed"].append(t)
    book["open"] = still
    book["lastScanT"] = max([last_T] + [float(s.tclose[-1]) for s in mk.m5.values() if s.n])
    msgs = []
    for t in new:
        conv = t["cell"].get("trainPf", 0) >= float(os.environ.get("ALERT_MIN_PF", "1.8"))
        line = "KZ-GH %s %s %s [%s] %s MYT entry %.5g SL %.5g TP %.5g (%sR, risk USD %.2f, cell PF %s)" % (
            "BUY" if t["dir"] == 1 else "SELL", t["sym"], t["tf"], t["strat"],
            datetime.fromtimestamp(t["openT"], core.MYT).strftime("%m-%d %H:%M"), t["entry"], t["sl"], t["tp"], t["rr"], t["riskUsd"], t["cell"].get("trainPf"))
        print(line)
        if conv:
            msgs.append(line)
    if msgs and not a.dry_run:
        print("alerted via", alert("\n".join(msgs)))
    if not a.dry_run:
        book["closed"] = book["closed"][-5000:]
        json.dump(book, open(os.path.join(STATE, "paper_book.json"), "w"), indent=1, default=float)
        json.dump({"at": datetime.now(core.MYT).isoformat(), "newSignals": len(new), "open": len(book["open"]),
                   "closedTotal": len(book["closed"])}, open(os.path.join(STATE, "last_scan.json"), "w"), indent=1)
    print("pass done: %d new, %d open, %d closed" % (len(new), len(book["open"]), len(book["closed"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
