#!/usr/bin/env python3
"""
Canonical Session Contract & eToro M5 Archive for V4.2_HIGH_WIN_DAYS.
Single source of truth shared by Live Demo Runner, eToro Archive, and Research/eToro Backtests.

Rules (zero-overfit structural alignment):
  S1: Drop Sat >= 06:00 MYT, Sunday, and Monday < 08:00 MYT (eliminates eToro Sunday
      synthetic flat ticks and aligns Monday indicator warmup across feeds).
  S2: For European indices (GER40, FRA40), keep canonical European cash + US overlap
      session 16:00-00:30 MYT (hm >= 960 or hm <= 30).
  S3: Strictly deduplicate and sort timestamps ascending.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

MYT = timezone(timedelta(hours=8))
EU_INDEX_SYMBOLS = {"GER40", "FRA40"}
EU_INDEX_IIDS = {31, 32}
CONTRACT_ID = "S1_MON_0800+S2_EU_1600_0030"
DEFAULT_ARCHIVE_DIR = Path("/workspace/forex-bot-gh/v42_supervisor/state/etoro_m5_archive")


def is_eu_index_session_myt(dt_myt: datetime) -> bool:
    hm = dt_myt.hour * 60 + dt_myt.minute
    return hm >= 16 * 60 or hm <= 30


def keep_myt_dt(dt_myt: datetime, sym: str = "", iid: Optional[int] = None) -> bool:
    wd = dt_myt.weekday()
    if wd == 6:
        return False
    if wd == 5 and dt_myt.hour >= 6:
        return False
    if wd == 0 and dt_myt.hour < 8:
        return False
    if (sym in EU_INDEX_SYMBOLS) or (iid in EU_INDEX_IIDS):
        if not is_eu_index_session_myt(dt_myt):
            return False
    return True


def canonical_filter_df(df: pd.DataFrame, sym: str = "", iid: Optional[int] = None) -> pd.DataFrame:
    """Filter an OHLC DataFrame (tz-aware UTC index) to the canonical session contract."""
    if df is None or len(df) == 0:
        return pd.DataFrame()
    out = df[["Open", "High", "Low", "Close"]].dropna().copy()
    if out.index.tz is None:
        out.index = out.index.tz_localize("UTC")
    else:
        out.index = out.index.tz_convert("UTC")
    out = out[~out.index.duplicated(keep="last")].sort_index()
    idx_myt = out.index.tz_convert(MYT)
    wd = idx_myt.weekday
    hr = idx_myt.hour
    hm = hr * 60 + idx_myt.minute
    mask = (wd != 6) & ~((wd == 5) & (hr >= 6)) & ~((wd == 0) & (hr < 8))
    if (sym in EU_INDEX_SYMBOLS) or (iid in EU_INDEX_IIDS):
        mask = mask & ((hm >= 16 * 60) | (hm <= 30))
    return out.loc[mask]


def merge_etoro_m5_archive(payload: Dict[str, Any], archive_dir: Path = DEFAULT_ARCHIVE_DIR) -> Dict[str, int]:
    """Merge eToro M5 candle dict ({str(iid): [candle,...]}) into persistent local archive."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    counts: Dict[str, int] = {}
    src = payload.get("combined_m5", payload) if isinstance(payload, dict) else {}
    for k, arr in src.items():
        if not isinstance(arr, list) or not arr:
            continue
        try:
            iid = int(k)
        except ValueError:
            continue
        fp = archive_dir / f"{iid}_m5.json"
        existing: Dict[str, Dict[str, Any]] = {}
        if fp.exists():
            try:
                for x in json.loads(fp.read_text(encoding="utf-8")):
                    if isinstance(x, dict) and "fromDate" in x:
                        existing[x["fromDate"]] = x
            except Exception:
                pass
        for x in arr:
            if isinstance(x, dict) and "fromDate" in x and "close" in x:
                existing[x["fromDate"]] = {
                    "fromDate": x["fromDate"],
                    "open": float(x["open"]),
                    "high": float(x["high"]),
                    "low": float(x["low"]),
                    "close": float(x["close"]),
                }
        merged = [existing[ts] for ts in sorted(existing.keys())]
        tmp = fp.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(merged), encoding="utf-8")
        tmp.replace(fp)
        counts[str(iid)] = len(merged)
    return counts


def load_etoro_m5_df(
    iid: int,
    sym: str = "",
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    lookback_days: int = 10,
) -> pd.DataFrame:
    """Load recent eToro M5 bars from local archive as a UTC-indexed OHLC DataFrame."""
    fp = archive_dir / f"{iid}_m5.json"
    if not fp.exists():
        return pd.DataFrame()
    try:
        arr = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:
        return pd.DataFrame()
    if not arr:
        return pd.DataFrame()
    # Slice tail for fast live scan
    tail = arr[-max(lookback_days * 300, 1500):]
    idx = pd.to_datetime([x["fromDate"] for x in tail], utc=True)
    df = pd.DataFrame(
        {
            "Open": [float(x["open"]) for x in tail],
            "High": [float(x["high"]) for x in tail],
            "Low": [float(x["low"]) for x in tail],
            "Close": [float(x["close"]) for x in tail],
        },
        index=idx,
    )
    return canonical_filter_df(df, sym=sym, iid=iid)
