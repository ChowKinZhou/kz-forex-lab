"""Candle feeds. Default: Yahoo Finance chart API (free, ~1-2 min delayed, 5m bars, 60-day max history).
GOLD/NSDQ100 on Yahoo are futures (GC=F / NQ=F): price basis differs from eToro spot/cash CFDs, so a per-symbol
additive basis (config/feed.json) is applied; swap in your broker feed by implementing fetch_m5(sym) -> rows."""
import json, os, time, urllib.request
from datetime import datetime, timezone

YAHOO = {"GOLD": "GC=F", "NSDQ100": "NQ=F", "GBPJPY": "GBPJPY=X", "USDJPY": "JPY=X", "GBPUSD": "GBPUSD=X"}


def fetch_yahoo_m5(sym, rng="5d"):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{YAHOO[sym]}?interval=5m&range={rng}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 kz-gh-scanner"})
    js = json.load(urllib.request.urlopen(req, timeout=20))
    r = js["chart"]["result"][0]; q = r["indicators"]["quote"][0]
    rows = []
    now = time.time()
    for i, ts in enumerate(r.get("timestamp") or []):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c) or ts + 300 > now:      # drop the still-forming bar
            continue
        rows.append({"fromDate": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "open": o, "high": h, "low": l, "close": c})
    return rows


def merge(path, new_rows, keep_days=120, basis=0.0):
    old = json.load(open(path)) if os.path.exists(path) else []
    d = {r["fromDate"]: r for r in old}
    for r in new_rows:
        if basis:
            r = dict(r, open=r["open"] + basis, high=r["high"] + basis, low=r["low"] + basis, close=r["close"] + basis)
        d[r["fromDate"]] = r
    rows = sorted(d.values(), key=lambda r: r["fromDate"])
    if rows:
        cutoff = datetime.fromisoformat(rows[-1]["fromDate"].replace("Z", "+00:00")).timestamp() - keep_days * 86400
        rows = [r for r in rows if datetime.fromisoformat(r["fromDate"].replace("Z", "+00:00")).timestamp() >= cutoff]
    json.dump(rows, open(path, "w"))
    return len(rows)
