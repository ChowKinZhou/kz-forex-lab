#!/usr/bin/env python3
"""
V4.2_HIGH_WIN_DAYS Live Signal & M10 Exit Evaluator for eToro DEMO (virtual ledger; starting capital from state/config).
STRICT SAFETY & ISOLATION:
  - DEMO ONLY: hard-coded assertion rejects account_mode == 'real' everywhere.
  - NEVER touches /workspace/forex-bot/, /workspace/trading-bot/, or demo_r68.
  - ONLY manages positionIds recorded in /workspace/forex-bot-gh/v42_supervisor/state/demo_v42_state.json.
  - Frozen V4.2_HIGH_WIN_DAYS rules: 10 symbols, 14 active strategies (excl. H1_TREND_RSI2 & ORB),
    SurgMacro, MidTrim (00:00-08:00 MYT shadow-only), MTF_BOOST, PortH20, SymPause, DD12/25,
    GroupCap=3, S3_FAST sizing read from config_v42.json (5.5% dynamic equity risk, 20x leverage, $50 min margin, 30% / $4000 cap),
    TP >= 1.5R, 30m same-setup cooldown, M10 Range/Chop/Midnight trailing (+0.75R BE +0.05R,
    +0.85R trail 0.60R; Trend hands-off), news blackout +/-30m, GOLD/NSDQ 06:00-07:00 MYT,
    Fri >= 23:00 MYT no new entries, Sat 03:00 MYT flatten all V4.2 positions.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import math
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import yfinance as yf
from canonical_session import (
    CONTRACT_ID as CANONICAL_CONTRACT_ID,
    EU_INDEX_SYMBOLS,
    canonical_filter_df,
    is_eu_index_session_myt,
    load_etoro_m5_df,
    merge_etoro_m5_archive,
)

PKG_DIR = Path(__file__).resolve().parent
G_DIR = Path("/workspace/forex-bot-gh")
CONFIG_PATH = PKG_DIR / "config_v42.json"
STATE_PATH = PKG_DIR / "state" / "demo_v42_state.json"
MARKET_STATE_PATH = PKG_DIR / "state" / "latest_market_state.json"
SHADOW_LOG_PATH = PKG_DIR / "logs" / "v42_demo_shadow.jsonl"
EXEC_LOG_PATH = PKG_DIR / "logs" / "v42_demo_exec.jsonl"
PLAN_CSV_PATH = G_DIR / "lab" / "weekly_profit_20261219" / "best_plan_R68B_E29_1.csv"

FORBIDDEN_PATHS = ("/workspace/forex-bot/", "/workspace/trading-bot/")
MYT = timezone(timedelta(hours=8))
UTC = timezone.utc

# Global market holidays where liquidity is dead / CFD spreads are extreme (MM-DD in MYT)
GLOBAL_HOLIDAY_MMDD = {"12-25", "01-01"}

DROP_SH50 = {("NSDQ100", 21)}
EXIT_TP_MULT = {
    "R15": 1.5, "R15E": 1.5, "R20": 2.0, "R20BE": 2.0, "R25": 2.5, "R30TR": 3.0,
}
SAT_FLAT_LEAD_MIN = 10  # emit Sat 03:00 MYT flatten starting at Sat 02:50 MYT
FRESH_SIGNAL_WINDOW_MIN = 20
MAX_BAR_STALE_MIN = 25

_MODS = None


def _assert_demo_only(cfg: Dict[str, Any], st: Dict[str, Any]) -> None:
    c_mode = str(cfg.get("account_mode", "")).strip().lower()
    s_mode = str(st.get("account_mode", "")).strip().lower()
    if c_mode == "real" or s_mode == "real":
        raise RuntimeError("HARD BLOCK: V4.2 demo runner strictly forbids real account!")
    if s_mode != "demo":
        raise RuntimeError(f"HARD BLOCK: demo_v42_state.json must have account_mode=='demo', got {s_mode!r}")
    if not st.get("hard_demo_only", False):
        raise RuntimeError("HARD BLOCK: hard_demo_only must be True in demo_v42_state.json")


def now_myt() -> datetime:
    return datetime.now(MYT)


def fmt_myt(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), MYT).strftime("%Y-%m-%d %H:%M:%S MYT")


def jload(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def jdump(obj: Any, path: Path) -> None:
    sp = str(path.resolve())
    for fp in FORBIDDEN_PATHS:
        if sp.startswith(fp):
            raise RuntimeError(f"ISOLATION VIOLATION: refusing to write {sp}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def append_jsonl(path: Path, rec: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_state() -> Dict[str, Any]:
    st = jload(STATE_PATH)
    if st is None:
        _cfg0 = jload(CONFIG_PATH, {}) or {}
        _start_cap = float(_cfg0.get("starting_capital_usd", _cfg0.get("v4_supervisor_rules", {}).get("risk_sizing", {}).get("start_capital_usd", 500.0)))
        st = {
            "strategy_version": "V4.2_HIGH_WIN_DAYS",
            "account_mode": "demo",
            "hard_demo_only": True,
            "live_enabled": True,
            "starting_capital_usd": _start_cap,
            "equity_usd": _start_cap,
            "peak_equity_usd": _start_cap,
            "max_drawdown_pct": 0.0,
            "open_positions": {},
            "closed_trades": [],
            "cooldowns": {},
            "symbol_pause_state": {},
            "created_at_myt": now_myt().strftime("%Y-%m-%d %H:%M:%S MYT"),
            "updated_at_myt": now_myt().strftime("%Y-%m-%d %H:%M:%S MYT"),
        }
        jdump(st, STATE_PATH)
    return st


def _load_research_mods():
    global _MODS
    if _MODS is not None:
        return _MODS
    sys.path.insert(0, str(G_DIR / "lab" / "research"))
    sys.path.insert(0, str(G_DIR / "lab" / "weekly_profit_20261219"))
    import engine as E
    import strategies_lib as SL
    import round17_widened_sl_and_tfs as R17
    import round20_expand27_scan as R20
    import round23_strict_highrisk_scan as R23
    import round34_r30p3_strict_multitf_portfolios as R34
    import round68b_is_orthog_from_50 as R68B
    R20.patch_engine27()
    R68B._init68()
    _MODS = (E, SL, R17, R20, R23, R34)
    return _MODS


def _fetch_one_m5(sym: str, ticker: str) -> Tuple[str, pd.DataFrame]:
    for attempt in range(2):
        try:
            df = yf.Ticker(ticker).history(period="5d", interval="5m", auto_adjust=False)
            if df is not None and len(df) > 0:
                df = df[["Open", "High", "Low", "Close"]].dropna()
                if df.index.tz is None:
                    df.index = df.index.tz_localize("UTC")
                else:
                    df.index = df.index.tz_convert("UTC")
                return sym, df
        except Exception:
            time.sleep(0.5 * (attempt + 1))
    return sym, pd.DataFrame()


def fetch_all_m5(
    cfg: Dict[str, Any],
    etoro_candles_path: Optional[str] = None,
) -> Tuple[Dict[str, pd.DataFrame], Dict[str, str]]:
    """Fetch M5 bars preferring eToro real candles (archived locally), with Yahoo fallback.
    ALWAYS applies Canonical Session Contract (S1 Mon>=08:00 MYT + S2 GER40/FRA40 16:00-00:30 MYT)."""
    if etoro_candles_path:
        p = Path(etoro_candles_path)
        if p.exists():
            merge_etoro_m5_archive(jload(p, {}))
    syms = cfg["symbols"]
    now_ts = time.time()
    out: Dict[str, pd.DataFrame] = {}
    feed_used: Dict[str, str] = {}
    need_yahoo: List[Tuple[str, str, int]] = []
    for sym, sc in syms.items():
        iid = int(sc["etoro_instrument_id"])
        edf = load_etoro_m5_df(iid=iid, sym=sym)
        if len(edf) >= 35:
            age_min = (now_ts - float(edf.index[-1].timestamp())) / 60.0
            if age_min <= MAX_BAR_STALE_MIN:
                out[sym] = edf
                feed_used[sym] = "etoro_archive"
                continue
        need_yahoo.append((sym, sc["yahoo_ticker"], iid))
        if len(edf) >= 35:
            out[sym] = edf
            feed_used[sym] = "etoro_archive_stale"
    if need_yahoo:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            futs = {ex.submit(_fetch_one_m5, sym, tkr): (sym, iid) for sym, tkr, iid in need_yahoo}
            for f in concurrent.futures.as_completed(futs):
                sym, iid = futs[f]
                _, ydf = f.result()
                if ydf is not None and len(ydf) > 0:
                    ydf_c = canonical_filter_df(ydf, sym=sym, iid=iid)
                    if len(ydf_c) >= 35:
                        # Use Yahoo only if fresher than stale eToro archive
                        if sym not in out or float(ydf_c.index[-1].timestamp()) > float(out[sym].index[-1].timestamp()):
                            out[sym] = ydf_c
                            feed_used[sym] = "yahoo_canon_fallback"
                elif sym not in out:
                    out[sym] = pd.DataFrame()
                    feed_used[sym] = "none"
    return out, feed_used


def _index_epoch_seconds(idx: pd.DatetimeIndex) -> np.ndarray:
    """Epoch seconds from a DatetimeIndex, independent of its resolution.

    pandas 3.x builds tz-aware indexes as datetime64[us] (pandas 2.x used [ns]);
    the previous `view("int64") // 10**9` therefore produced seconds/1000, which
    collapsed every M10/M15/M30/H1 resample into 1-2 bars and broke all higher-TF
    signals and the M10 trailing-exit window.
    """
    idx = pd.DatetimeIndex(idx)
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    else:
        idx = idx.tz_convert("UTC")
    return idx.as_unit("s").asi8.astype(np.float64)


def _df_to_m5_dict(df: pd.DataFrame) -> Optional[Dict[str, np.ndarray]]:
    if df is None or len(df) < 35:
        return None
    t = _index_epoch_seconds(df.index)
    o = df["Open"].to_numpy(dtype=np.float64)
    h = df["High"].to_numpy(dtype=np.float64)
    l = df["Low"].to_numpy(dtype=np.float64)
    c = df["Close"].to_numpy(dtype=np.float64)
    v = np.ones(len(t), dtype=np.float64)
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}


def _resample_dict(m5: Dict[str, np.ndarray], sec: int) -> Dict[str, np.ndarray]:
    t = m5["t"]
    buckets = (t // sec).astype(np.int64) * sec
    uniq, idx = np.unique(buckets, return_index=True)
    n = len(uniq)
    o = np.empty(n, dtype=np.float64)
    h = np.empty(n, dtype=np.float64)
    l = np.empty(n, dtype=np.float64)
    c = np.empty(n, dtype=np.float64)
    v = np.ones(n, dtype=np.float64)
    for k in range(n):
        a = idx[k]
        b = idx[k + 1] if k + 1 < n else len(t)
        o[k] = m5["o"][a]
        h[k] = np.max(m5["h"][a:b])
        l[k] = np.min(m5["l"][a:b])
        c[k] = m5["c"][b - 1]
    return {"t": uniq.astype(np.float64), "o": o, "h": h, "l": l, "c": c, "v": v}


def _add_bar_features(d: Dict[str, np.ndarray], tf: str) -> Dict[str, np.ndarray]:
    E = _load_research_mods()[0]
    t = d["t"]
    myt_sec = t + 8 * 3600.0
    d_day = (myt_sec // 86400.0).astype(np.int64)
    wd = (d_day + 3) % 7
    hm = (myt_sec % 86400.0) / 60.0
    ok = (wd < 5) & (hm >= 480.0) & (~((wd == 4) & (hm >= 1380.0)))
    return {
        "t": t, "o": d["o"], "h": d["h"], "l": d["l"], "c": d["c"], "v": d["v"],
        "tf": tf, "ok": ok, "sat": E.sat_close_vec(t),
    }


def build_live_market(m5_dfs: Dict[str, pd.DataFrame], cfg: Dict[str, Any]):
    E = _load_research_mods()[0]
    mk = E.Market()
    mk.m5 = {}
    mk.m15 = {}
    mk._cache = {}
    for sym, sc in cfg["symbols"].items():
        iid = int(sc["etoro_instrument_id"])
        df = m5_dfs.get(sym)
        m5 = _df_to_m5_dict(df)
        if m5 is None:
            continue
        mk.m5[iid] = m5
        m15 = _resample_dict(m5, 900)
        mk.m15[iid] = m15
        mk._cache[(iid, "M5")] = _add_bar_features(m5, "M5")
        mk._cache[(iid, "M10")] = _add_bar_features(_resample_dict(m5, 600), "M10")
        mk._cache[(iid, "M15")] = _add_bar_features(m15, "M15")
        mk._cache[(iid, "M30")] = _add_bar_features(_resample_dict(m5, 1800), "M30")
        mk._cache[(iid, "H1")] = _add_bar_features(_resample_dict(m5, 3600), "H1")
    return mk


def load_v42_cells(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    active_names = {s["name"] for s in cfg["active_strategies"]}
    demoted_names = {s["name"] for s in cfg.get("demoted_strategies", [])}
    fam_by_name = {s["name"]: s["family"] for s in cfg["active_strategies"]}
    src_by_name = {s["name"]: s["source"] for s in cfg["active_strategies"]}
    cells: List[Dict[str, Any]] = []
    if not PLAN_CSV_PATH.exists():
        return cells
    with PLAN_CSV_PATH.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            sname = row["strat"]
            if sname in demoted_names or sname not in active_names:
                continue
            if row["sym"] not in cfg["symbols"]:
                continue
            row["param"] = json.loads(row["param"])
            row["family"] = fam_by_name.get(sname, "MEAN_REV")
            row["source"] = src_by_name.get(sname, "R68B")
            cells.append(row)
    return cells


def _dir_align(dir_label: str, trade_dir: int) -> int:
    if dir_label == "UP":
        return 1 if trade_dir == 1 else -1
    if dir_label == "DN":
        return 1 if trade_dir == -1 else -1
    return 0


def compute_v42_rmult(
    fam: str,
    source: str,
    strat: str,
    trade_dir: int,
    sym_state: Dict[str, Any],
    cfg: Dict[str, Any],
) -> Tuple[float, str]:
    ind = sym_state.get("indicators") or {}
    treg = int(ind.get("treg", 0))
    vreg = int(ind.get("vreg", 1))
    sess = int(sym_state.get("session_id", 1))
    h4_adx = float(ind.get("h4_adx", 15.0))
    atrp = float(ind.get("h1_atrp", 50.0))
    d1_align = _dir_align(str(ind.get("d1_dir", "FLAT")), trade_dir)
    h4_align = _dir_align(str(ind.get("h4_dir", "FLAT")), trade_dir)
    h1_align = _dir_align(str(ind.get("h1_dir", "FLAT")), trade_dir)

    # v2_route_base
    if source == "MIDNIGHT":
        if strat == "M15_WIDE_MR_BB":
            base = 0.85 if treg != 2 else 0.0
        else:
            base = 0.0
    else:
        if vreg >= 2:
            base = 1.50 if treg == 2 else 1.25
        elif vreg == 1:
            if sess == 1:
                base = 0.95
            elif treg == 2:
                base = 0.90
            elif sess == 3:
                base = 0.75
            else:
                base = 0.0
        else:
            base = 0.60 if (sess == 1 and treg == 2) else 0.0

    if base <= 0.0:
        return 0.0, "base_zero"

    rules = cfg["v4_supervisor_rules"]
    clamp_min = float(rules["risk_sizing"]["rm_clamp_min"])
    clamp_max = float(rules["risk_sizing"]["rm_clamp_max"])
    reason = ""

    if source == "MIDNIGHT":
        if h4_align == -1:
            return 0.0, "block_mid_counter_h4"
        rm = base * float(rules["midnight_trim"]["scale_mult"])
        return float(min(max(rm, clamp_min), clamp_max)), "mid_trim"

    # MTF_BOOST (exact V3/V4 formula)
    mb = rules["mtf_boost"]
    rm = base
    if h1_align == 1 and treg >= 1:
        rm *= float(mb["h1_state_aligned_mult"])
    if h1_align == 1 and h4_align == 1:
        rm *= float(mb["h1_h4_both_aligned_mult"])
    elif h1_align == 1:
        rm *= float(mb["h1_only_aligned_mult"])
    elif h1_align == -1:
        rm *= float(mb["h1_counter_mult"])

    # SurgMacro (exact V4 formula)
    sb = rules["surg_macro_block"]
    ss = rules["surg_macro_scale"]
    macro_strong = (h4_adx >= float(sb["h4_adx_min"]) and atrp >= float(sb["h1_atrp_min"]))
    if fam == sb["block_family"] and d1_align == int(sb["when_d1_align"]) and macro_strong:
        return 0.0, "block_brk_counter_d1_macro"
    if fam == "MEAN_REV" and h4_align == 1 and h1_align == 0:
        rm *= float(ss["mr_h4h1_mismatch_mult"])
        reason += "+mr_h4h1_mismatch"
    elif fam == "MEAN_REV" and d1_align == 1 and macro_strong:
        rm *= float(ss["mr_macro_strong_d1_aligned_mult"])
        reason += "+mr_macro_strong"
    if fam == "TREND_PB" and h4_align == 0 and h1_align <= 0:
        rm *= float(ss["tpb_no_mtf_mult"])
        reason += "+tpb_no_mtf"

    return float(min(max(rm, clamp_min), clamp_max)), (reason.lstrip("+") or "ok")


def _refresh_market_state(cfg: Dict[str, Any]) -> Dict[str, Any]:
    ms = jload(MARKET_STATE_PATH)
    need_refresh = True
    if ms and ms.get("updated_at_utc"):
        try:
            ts_u = datetime.fromisoformat(ms["updated_at_utc"].replace("Z", "+00:00"))
            age_min = (datetime.now(UTC) - ts_u).total_seconds() / 60.0
            if age_min <= 4.5:
                need_refresh = False
        except Exception:
            need_refresh = True
    if need_refresh:
        sys.path.insert(0, str(PKG_DIR))
        import market_supervisor
        ms = market_supervisor.run_once()
    return ms or {}


def _is_sat_force_flat(dt_myt: datetime) -> bool:
    # Saturday 02:50 MYT onwards (before 03:00 MYT deadline)
    return dt_myt.weekday() == 5 and (dt_myt.hour * 60 + dt_myt.minute) >= (3 * 60 - SAT_FLAT_LEAD_MIN)


def _is_fri_no_entry(dt_myt: datetime) -> bool:
    return dt_myt.weekday() == 4 and dt_myt.hour >= 23


def _is_weekend(dt_myt: datetime) -> bool:
    return dt_myt.weekday() >= 5


def _is_midnight_window(dt_myt: datetime) -> bool:
    return 0 <= dt_myt.hour < 8


def _in_broker_close(sym_cfg: Dict[str, Any], dt_myt: datetime) -> bool:
    bc = sym_cfg.get("broker_close_myt")
    if not bc:
        return False
    sh, sm = [int(x) for x in bc["start"].split(":")]
    eh, em = [int(x) for x in bc["end"].split(":")]
    cur = dt_myt.hour * 60 + dt_myt.minute
    return (sh * 60 + sm) <= cur < (eh * 60 + em)


def _evaluate_open_positions(
    st: Dict[str, Any],
    cfg: Dict[str, Any],
    m5_dfs: Dict[str, pd.DataFrame],
    sym_state_map: Dict[str, Dict[str, Any]],
    dt_myt: datetime,
) -> List[Dict[str, Any]]:
    actions: List[Dict[str, Any]] = []
    now_ts = dt_myt.timestamp()
    m10_cfg = cfg["m10_exit_rules"]
    be_trig = float(m10_cfg["be_trig_r"])
    be_lock = float(m10_cfg["be_lock_r"])
    tr_trig = float(m10_cfg["trail_trig_r"])
    tr_dist = float(m10_cfg["trail_dist_r"])
    mid_hours = set(m10_cfg["apply_only_in"]["or_midnight_myt_hours"])
    chop_th = float(m10_cfg["apply_only_in"]["or_h1_chop_gte"])
    sat_flat = _is_sat_force_flat(dt_myt)

    for pid_str, pos in st.get("open_positions", {}).items():
        pid = int(pos["positionId"])
        sym = pos["symbol"]
        sym_cfg = cfg["symbols"].get(sym, {})
        digits = int(sym_cfg.get("digits", 5))
        if _in_broker_close(sym_cfg, dt_myt):
            continue

        # 1. Saturday 03:00 MYT mandatory flatten
        if sat_flat:
            actions.append({
                "type": "close",
                "account": "demo",
                "positionId": pid,
                "symbol": sym,
                "reason": "sat_0300_force_flat",
                "prepare_close_payload": {"account": "demo", "positionId": pid},
            })
            continue

        # 2. Time-stop check
        open_ts = float(pos["open_ts"])
        hold_h = float(pos.get("hold_h", 48.0))
        if hold_h > 0 and (now_ts - open_ts) >= hold_h * 3600.0:
            actions.append({
                "type": "close",
                "account": "demo",
                "positionId": pid,
                "symbol": sym,
                "reason": f"time_stop_{hold_h:.1f}h",
                "prepare_close_payload": {"account": "demo", "positionId": pid},
            })
            continue

        # 3. M10 Range / Chop / Midnight trailing SL check (Trend trades hands-off!)
        s_st = sym_state_map.get(sym, {})
        ind = s_st.get("indicators") or {}
        treg = int(ind.get("treg", 1))
        h1_chop = float(ind.get("h1_chop", 50.0))
        m10_applies = (treg == 0) or (h1_chop >= chop_th) or (dt_myt.hour in mid_hours)
        if not m10_applies:
            continue

        df = m5_dfs.get(sym)
        if df is None or len(df) == 0:
            continue
        since_df = df[_index_epoch_seconds(df.index) >= int(open_ts)]
        if len(since_df) == 0:
            continue

        buy = pos["direction"] == "buy"
        entry = float(pos["open_rate"])
        sl_dist = float(pos["sl_distance"])
        cur_sl = float(pos["sl_rate"])
        if sl_dist <= 1e-12:
            continue

        if buy:
            hi = float(since_df["High"].max())
            mfe_r = (hi - entry) / sl_dist
        else:
            lo = float(since_df["Low"].min())
            mfe_r = (entry - lo) / sl_dist

        cand_sl = None
        cand_r = None
        if mfe_r >= tr_trig:
            cand_r = max(be_lock, mfe_r - tr_dist)
            cand_sl = entry + cand_r * sl_dist if buy else entry - cand_r * sl_dist
        elif mfe_r >= be_trig:
            cand_r = be_lock
            cand_sl = entry + be_lock * sl_dist if buy else entry - be_lock * sl_dist

        if cand_sl is not None:
            cand_sl = round(cand_sl, digits)
            tick = 10 ** (-digits)
            improved = (cand_sl > cur_sl + tick) if buy else (cand_sl < cur_sl - tick)
            if improved:
                actions.append({
                    "type": "modify_sl",
                    "account": "demo",
                    "positionId": pid,
                    "symbol": sym,
                    "direction": pos["direction"],
                    "current_sl_rate": cur_sl,
                    "new_sl_rate": cand_sl,
                    "new_sl_r": round(float(cand_r), 3),
                    "mfe_r": round(float(mfe_r), 3),
                    "reason": "m10_range_chop_midnight_trail",
                })
    return actions


def _compute_portfolio_sizing(
    st: Dict[str, Any],
    cfg: Dict[str, Any],
    rm: float,
    entry: float,
    sl_dist: float,
) -> Tuple[Optional[float], Dict[str, Any]]:
    rules = cfg["v4_supervisor_rules"]
    rs = rules["risk_sizing"]
    eq = float(st.get("equity_usd", st.get("starting_capital_usd", 500.0)))
    peak = max(eq, float(st.get("peak_equity_usd", eq)))
    locked = sum(float(p.get("amount_usd", 0.0)) for p in st.get("open_positions", {}).values())
    cash = max(0.0, eq - locked)
    if eq < 50.0:
        return None, {"skip": "equity_below_50"}

    dd_now = (peak - eq) / peak if peak > 0 else 0.0
    dd_cfg = rules["dd_throttle"]
    if dd_now >= float(dd_cfg["tier2_dd_pct"]):
        dmult = float(dd_cfg["tier2_mult"])
    elif dd_now >= float(dd_cfg["tier1_dd_pct"]):
        dmult = float(dd_cfg["tier1_mult"])
    else:
        dmult = 1.0

    ph_cfg = rules["port_health"]
    closed = st.get("closed_trades", [])
    ph_win = int(ph_cfg["window_trades"])
    hmult = 1.0
    if len(closed) >= ph_win:
        recent_r = [float(x.get("r_mult", 0.0)) for x in closed[-ph_win:]]
        if float(np.mean(recent_r)) < float(ph_cfg["neg_expectancy_r_th"]):
            hmult = float(ph_cfg["scale_mult"])

    sl_pct = sl_dist / max(entry, 1e-9)
    if sl_pct <= 1e-6:
        return None, {"skip": "sl_pct_zero"}

    lev = float(rs["leverage"])
    min_m = float(rs["min_margin_usd"])
    max_frac = float(rs["max_single_margin_frac"])
    max_abs = float(rs["max_margin_abs_usd"])
    risk_pct = float(rs["dynamic_equity_risk_pct"])

    target_risk = eq * risk_pct * rm * dmult * hmult
    m = target_risk / (lev * sl_pct)
    if m < min_m:
        if min_m * lev * sl_pct > eq * 0.09:
            return None, {"skip": "min_margin_risk_exceeds_9pct_eq"}
        m = min_m
    m = min(m, max(min_m, eq * max_frac), max(0.0, eq * 0.92 - locked), cash, max_abs)
    if m < min_m:
        return None, {"skip": "insufficient_free_margin", "cash": round(cash, 2), "locked": round(locked, 2)}
    m = float(int(m))
    est_risk = round(m * lev * sl_pct, 2)
    return m, {
        "equity_usd": round(eq, 2),
        "dd_pct": round(dd_now * 100.0, 2),
        "dmult": dmult,
        "hmult": hmult,
        "rm": round(rm, 3),
        "est_risk_usd": est_risk,
    }


def run_scan(cfg: Dict[str, Any], st: Dict[str, Any], etoro_candles_path: Optional[str] = None) -> Dict[str, Any]:
    _assert_demo_only(cfg, st)
    t0 = time.time()
    dt_myt = now_myt()
    now_ts = dt_myt.timestamp()
    mmdd = dt_myt.strftime("%m-%d")
    is_holiday = mmdd in GLOBAL_HOLIDAY_MMDD
    is_weekend = _is_weekend(dt_myt)
    is_fri_late = _is_fri_no_entry(dt_myt)
    is_midnight = _is_midnight_window(dt_myt)

    ms = _refresh_market_state(cfg)
    news_blackout = bool(ms.get("news_blackout_active", False))
    sym_state_map = {s["symbol"]: s for s in ms.get("symbols", [])}

    m5_dfs, feed_used = fetch_all_m5(cfg, etoro_candles_path=etoro_candles_path)
    market_open_symbols: List[str] = []
    stale_symbols: Dict[str, float] = {}
    for sym in cfg["symbols"]:
        df = m5_dfs.get(sym)
        if df is not None and len(df) > 0:
            last_ts = float(df.index[-1].timestamp())
            age_min = (now_ts - last_ts) / 60.0
            if age_min <= MAX_BAR_STALE_MIN:
                market_open_symbols.append(sym)
            else:
                stale_symbols[sym] = round(age_min, 1)
        else:
            stale_symbols[sym] = -1.0

    # Step A: Evaluate existing V4.2 open positions (M10 trail / time-stop / Sat 03:00 flat)
    pos_actions = _evaluate_open_positions(st, cfg, m5_dfs, sym_state_map, dt_myt)

    # Step B: Check global entry blocks
    entry_block_reason: Optional[str] = None
    if is_holiday:
        entry_block_reason = f"global_holiday_{mmdd}"
    elif is_weekend:
        entry_block_reason = "weekend_closed"
    elif is_fri_late:
        entry_block_reason = "fri_after_2300_myt"
    elif news_blackout:
        entry_block_reason = "macro_news_blackout_30m"
    elif is_midnight:
        entry_block_reason = "midnight_0000_0800_shadow_only"
    elif not market_open_symbols:
        entry_block_reason = "all_markets_closed_or_stale"

    entry_actions: List[Dict[str, Any]] = []
    shadow_signals: List[Dict[str, Any]] = []
    candidates_checked = 0

    # Only scan new signals if not hard-closed (allow shadow logging during 00:00-08:00 MYT)
    can_scan_signals = (not is_holiday) and (not is_weekend) and (not is_fri_late) and bool(market_open_symbols)
    if can_scan_signals:
        E, SL, R17, R20, R23, R34 = _load_research_mods()
        mk = build_live_market(m5_dfs, cfg)
        cells = load_v42_cells(cfg)
        since_ts = now_ts - FRESH_SIGNAL_WINDOW_MIN * 60.0
        raw_sigs: List[Dict[str, Any]] = []

        for c in cells:
            sym = c["sym"]
            if sym not in market_open_symbols:
                continue
            sym_cfg = cfg["symbols"][sym]
            if _in_broker_close(sym_cfg, dt_myt):
                continue
            if sym in EU_INDEX_SYMBOLS and not is_eu_index_session_myt(dt_myt):
                continue
            iid = int(sym_cfg["etoro_instrument_id"])
            if iid not in mk.m5:
                continue
            sname = c["strat"]
            if sname not in R34.ALL_STRATS:
                continue
            tf = c["tf"]
            ex = c["exit"]
            p = c["param"]
            sl_mode = c["sl_mode"]
            sl_mult = float(c["sl_mult"])
            min_rk = float(c["min_risk"])
            hold_h = float(c["hold_h"])
            _, cat, fn, _, is_cross = R34.ALL_STRATS[sname]
            B = mk.bars(iid, tf)
            if len(B["t"]) < 35:
                continue
            atrv = SL.atr(B, 14)
            L, S, slL, slS = fn(B, p, mk=mk, iid=iid, tf=tf) if is_cross else fn(B, p)
            if sl_mode == "SL1" and hold_h == 0.0 and min_rk == 0.0:
                ts_bars = 72 if cat == "swing" else {"M5": 24, "M10": 20, "M15": 24, "M30": 20, "H1": 24}.get(tf, 24)
                eff_hold_h = (R17.TFM_EXT[tf] * ts_bars) / 60.0
                tr = R23.build_trades_wide_strict(mk, iid, tf, L, S, slL, slS, atrv, sl_mult=1.0, min_risk_usd=0.0, hold_hours=eff_hold_h)
            else:
                eff_hold_h = hold_h
                tr = R23.build_trades_wide_strict(mk, iid, tf, L, S, slL, slS, atrv, sl_mult=sl_mult, min_risk_usd=min_rk, hold_hours=eff_hold_h)
            if tr is None:
                continue
            tp_mult = max(float(cfg["v4_supervisor_rules"]["risk_sizing"]["min_tp_rr"]), EXIT_TP_MULT.get(ex, 1.5))
            for i in range(len(tr["openT"])):
                ot = float(tr["openT"][i])
                if ot < since_ts or ot > now_ts + 60.0:
                    continue
                ot_hr = int(((int(ot) + 8 * 3600) // 3600) % 24)
                if (sym, ot_hr) in DROP_SH50:
                    continue
                d = int(tr["dir"][i])
                entry = float(tr["entry"][i])
                sl = float(tr["sl"][i])
                dist = float(tr["dist"][i])
                tp = entry + d * tp_mult * dist
                digits = int(sym_cfg["digits"])
                s_st = sym_state_map.get(sym, {})
                rm, v4_rsn = compute_v42_rmult(c["family"], c["source"], sname, d, s_st, cfg)
                candidates_checked += 1
                if rm <= 0.0:
                    continue
                raw_sigs.append({
                    "symbol": sym,
                    "instrumentId": iid,
                    "group": sym_cfg["group"],
                    "strategy": sname,
                    "family": c["family"],
                    "source": c["source"],
                    "tf": tf,
                    "exit_rule": ex,
                    "direction": "buy" if d == 1 else "sell",
                    "etoro_direction": "buy" if d == 1 else "sellShort",
                    "openT": ot,
                    "signal_myt": fmt_myt(ot),
                    "entry_ref": round(entry, digits),
                    "sl_rate": round(sl, digits),
                    "tp_rate": round(tp, digits),
                    "sl_distance": round(dist, digits),
                    "rr": tp_mult,
                    "hold_h": round(eff_hold_h, 2),
                    "rm": rm,
                    "v4_reason": v4_rsn,
                })

        raw_sigs.sort(key=lambda x: (x["openT"], -x["rm"]))
        cooldown_sec = int(cfg["v4_supervisor_rules"]["risk_sizing"]["setup_cooldown_min"]) * 60
        max_per_grp = int(cfg["v4_supervisor_rules"]["group_cap"]["max_per_group"])
        cooldowns = st.get("cooldowns", {})
        paused_map = st.get("symbol_pause_state", {})
        open_by_grp: Dict[str, int] = {}
        for p in st.get("open_positions", {}).values():
            g = p.get("group", "USD")
            open_by_grp[g] = open_by_grp.get(g, 0) + 1

        for sig in raw_sigs:
            if is_midnight or news_blackout:
                shadow_signals.append(sig)
                append_jsonl(SHADOW_LOG_PATH, {"logged_myt": fmt_myt(now_ts), **sig})
                continue
            sym = sig["symbol"]
            if paused_map.get(sym, {}).get("paused", False):
                continue
            cd_key = f"{sym}|{sig['strategy']}|{sig['tf']}|{sig['direction']}"
            last_cd = float(cooldowns.get(cd_key, 0.0))
            if (now_ts - last_cd) < cooldown_sec:
                continue
            grp = sig["group"]
            if open_by_grp.get(grp, 0) >= max_per_grp:
                continue
            margin, sz_meta = _compute_portfolio_sizing(st, cfg, sig["rm"], sig["entry_ref"], sig["sl_distance"])
            if margin is None:
                continue
            open_by_grp[grp] = open_by_grp.get(grp, 0) + 1
            oid = f"V42D-{dt_myt.strftime('%m%d%H%M')}-{sym}-{sig['tf']}-{uuid.uuid4().hex[:6]}"
            entry_actions.append({
                "type": "open",
                "account": "demo",
                "order_id": oid,
                "symbol": sym,
                "instrumentId": sig["instrumentId"],
                "group": grp,
                "strategy": sig["strategy"],
                "family": sig["family"],
                "tf": sig["tf"],
                "direction": sig["direction"],
                "signal_myt": sig["signal_myt"],
                "entry_ref": sig["entry_ref"],
                "sl_rate": sig["sl_rate"],
                "tp_rate": sig["tp_rate"],
                "sl_distance": sig["sl_distance"],
                "rr": sig["rr"],
                "hold_h": sig["hold_h"],
                "amount_usd": margin,
                "leverage": int(cfg["v4_supervisor_rules"]["risk_sizing"]["leverage"]),
                "sizing_meta": sz_meta,
                "prepare_trade_payload": {
                    "account": "demo",
                    "instrumentId": sig["instrumentId"],
                    "direction": sig["etoro_direction"],
                    "orderType": "mkt",
                    "amount": margin,
                    "leverage": int(cfg["v4_supervisor_rules"]["risk_sizing"]["leverage"]),
                    "stopLossRate": sig["sl_rate"],
                    "takeProfitRate": sig["tp_rate"],
                },
            })

    all_actions = pos_actions + entry_actions
    status = "holiday_closed" if is_holiday else ("weekend_closed" if is_weekend else ("markets_closed" if not market_open_symbols else "ok"))
    elapsed_s = round(time.time() - t0, 2)
    return {
        "strategy_version": cfg["strategy_version"],
        "account_mode": "demo",
        "live_enabled": bool(cfg.get("live_enabled", False)),
        "scan_myt": dt_myt.strftime("%Y-%m-%d %H:%M:%S MYT"),
        "elapsed_sec": elapsed_s,
        "status": status,
        "canonical_session_contract": CANONICAL_CONTRACT_ID,
        "candle_feed_used": feed_used,
        "entry_block_reason": entry_block_reason,
        "news_blackout_active": news_blackout,
        "market_open_symbols": sorted(market_open_symbols),
        "stale_or_closed_symbols": stale_symbols,
        "v42_open_positions_count": len(st.get("open_positions", {})),
        "v42_equity_usd": round(float(st.get("equity_usd", st.get("starting_capital_usd", 500.0))), 2),
        "candidates_checked": candidates_checked,
        "shadow_signals_count": len(shadow_signals),
        "actions": all_actions,
    }


def _update_symbol_pause(st: Dict[str, Any], cfg: Dict[str, Any], sym: str, r_mult: float, close_ts: float) -> None:
    sp_cfg = cfg["v4_supervisor_rules"]["sym_pause"]
    ps = st.setdefault("symbol_pause_state", {}).setdefault(sym, {"history_r": [], "paused": False, "paused_at_ts": 0.0})
    hist = ps["history_r"]
    hist.append(round(float(r_mult), 4))
    if len(hist) > 120:
        del hist[:-120]
    if not ps["paused"]:
        w = int(sp_cfg["window_trades"])
        if len(hist) >= w and float(np.mean(hist[-w:])) < float(sp_cfg["pause_mean_r_th"]):
            ps["paused"] = True
            ps["paused_at_ts"] = close_ts
    else:
        rw = int(sp_cfg["resume_window_trades"])
        min_h = float(sp_cfg["min_pause_hours"])
        if (close_ts - float(ps["paused_at_ts"])) >= min_h * 3600.0 and len(hist) >= rw:
            if float(np.mean(hist[-rw:])) > float(sp_cfg["resume_mean_r_th"]):
                ps["paused"] = False


def cmd_record_open(args, cfg: Dict[str, Any], st: Dict[str, Any]) -> Dict[str, Any]:
    _assert_demo_only(cfg, st)
    ts = float(args.open_ts) if args.open_ts else time.time()
    pid_str = str(int(args.position_id))
    rec = {
        "positionId": int(args.position_id),
        "order_id": args.order_id or f"V42D-{pid_str}",
        "account_mode": "demo",
        "symbol": args.symbol,
        "instrumentId": int(args.instrument_id),
        "group": args.group or cfg["symbols"].get(args.symbol, {}).get("group", "USD"),
        "strategy": args.strategy,
        "family": args.family,
        "tf": args.tf,
        "direction": args.direction,
        "open_rate": float(args.open_rate),
        "sl_rate": float(args.sl_rate),
        "tp_rate": float(args.tp_rate),
        "sl_distance": float(args.sl_distance),
        "sl_r": -1.0,
        "amount_usd": float(args.amount_usd),
        "leverage": int(args.leverage),
        "hold_h": float(args.hold_h),
        "open_ts": ts,
        "open_myt": fmt_myt(ts),
    }
    st.setdefault("open_positions", {})[pid_str] = rec
    cd_key = f"{args.symbol}|{args.strategy}|{args.tf}|{args.direction}"
    st.setdefault("cooldowns", {})[cd_key] = ts
    st["updated_at_myt"] = now_myt().strftime("%Y-%m-%d %H:%M:%S MYT")
    jdump(st, STATE_PATH)
    append_jsonl(EXEC_LOG_PATH, {"event": "record_open", "myt": st["updated_at_myt"], **rec})
    return {"ok": True, "event": "record_open", "positionId": int(args.position_id), "open_count": len(st["open_positions"])}


def cmd_record_modify(args, cfg: Dict[str, Any], st: Dict[str, Any]) -> Dict[str, Any]:
    _assert_demo_only(cfg, st)
    pid_str = str(int(args.position_id))
    pos = st.get("open_positions", {}).get(pid_str)
    if pos is None:
        raise KeyError(f"positionId {pid_str} is not owned by V4.2 demo_v42_state.json")
    pos["sl_rate"] = float(args.sl_rate)
    if args.tp_rate is not None:
        pos["tp_rate"] = float(args.tp_rate)
    if args.sl_r is not None:
        pos["sl_r"] = float(args.sl_r)
    pos["last_modify_myt"] = now_myt().strftime("%Y-%m-%d %H:%M:%S MYT")
    pos["last_modify_reason"] = args.reason
    st["updated_at_myt"] = pos["last_modify_myt"]
    jdump(st, STATE_PATH)
    append_jsonl(EXEC_LOG_PATH, {"event": "record_modify", "myt": st["updated_at_myt"], "positionId": int(args.position_id), "sl_rate": pos["sl_rate"], "reason": args.reason})
    return {"ok": True, "event": "record_modify", "positionId": int(args.position_id), "sl_rate": pos["sl_rate"]}


def cmd_record_close(args, cfg: Dict[str, Any], st: Dict[str, Any]) -> Dict[str, Any]:
    _assert_demo_only(cfg, st)
    pid_str = str(int(args.position_id))
    pos = st.get("open_positions", {}).pop(pid_str, None)
    if pos is None:
        raise KeyError(f"positionId {pid_str} is not owned by V4.2 demo_v42_state.json")
    ts = float(args.close_ts) if args.close_ts else time.time()
    pnl = float(args.pnl_usd)
    if args.r_mult is not None:
        rm = float(args.r_mult)
    else:
        dist = float(pos["sl_distance"])
        entry = float(pos["open_rate"])
        buy = pos["direction"] == "buy"
        rm = ((float(args.close_rate) - entry) / dist if buy else (entry - float(args.close_rate)) / dist) if dist > 1e-12 else 0.0
    eq = round(float(st.get("equity_usd", st.get("starting_capital_usd", 500.0))) + pnl, 4)
    peak = max(eq, float(st.get("peak_equity_usd", st.get("starting_capital_usd", 500.0))))
    dd_pct = round(((peak - eq) / peak * 100.0) if peak > 0 else 0.0, 2)
    st["equity_usd"] = round(eq, 2)
    st["peak_equity_usd"] = round(peak, 2)
    st["max_drawdown_pct"] = max(float(st.get("max_drawdown_pct", 0.0)), dd_pct)
    closed_rec = {
        **pos,
        "close_rate": float(args.close_rate),
        "close_ts": ts,
        "close_myt": fmt_myt(ts),
        "pnl_usd": round(pnl, 2),
        "r_mult": round(rm, 4),
        "reason": args.reason,
        "equity_after_usd": st["equity_usd"],
    }
    st.setdefault("closed_trades", []).append(closed_rec)
    _update_symbol_pause(st, cfg, pos["symbol"], rm, ts)
    st["updated_at_myt"] = now_myt().strftime("%Y-%m-%d %H:%M:%S MYT")
    jdump(st, STATE_PATH)
    append_jsonl(EXEC_LOG_PATH, {"event": "record_close", "myt": st["updated_at_myt"], **closed_rec})
    return {"ok": True, "event": "record_close", "positionId": int(args.position_id), "pnl_usd": round(pnl, 2), "equity_usd": st["equity_usd"]}


def main() -> None:
    ap = argparse.ArgumentParser(description="V4.2_HIGH_WIN_DAYS eToro DEMO Runner (strictly demo-only)")
    ap.add_argument("--action", required=True, choices=["scan", "status", "archive-etoro", "record-open", "record-modify", "record-close"])
    ap.add_argument("--position-id", type=int)
    ap.add_argument("--order-id", default="")
    ap.add_argument("--symbol", default="")
    ap.add_argument("--instrument-id", type=int)
    ap.add_argument("--group", default="")
    ap.add_argument("--strategy", default="")
    ap.add_argument("--family", default="MEAN_REV")
    ap.add_argument("--tf", default="M15")
    ap.add_argument("--direction", choices=["buy", "sell"], default="buy")
    ap.add_argument("--open-rate", type=float)
    ap.add_argument("--close-rate", type=float)
    ap.add_argument("--sl-rate", type=float)
    ap.add_argument("--tp-rate", type=float)
    ap.add_argument("--sl-distance", type=float)
    ap.add_argument("--sl-r", type=float)
    ap.add_argument("--amount-usd", type=float, default=50.0)
    ap.add_argument("--leverage", type=int, default=20)
    ap.add_argument("--hold-h", type=float, default=48.0)
    ap.add_argument("--pnl-usd", type=float)
    ap.add_argument("--r-mult", type=float)
    ap.add_argument("--reason", default="manual")
    ap.add_argument("--open-ts", type=float)
    ap.add_argument("--close-ts", type=float)
    ap.add_argument("--etoro-candles", default="")
    args = ap.parse_args()

    cfg = jload(CONFIG_PATH)
    st = load_state()
    _assert_demo_only(cfg, st)

    if args.action == "scan":
        res = run_scan(cfg, st, etoro_candles_path=(args.etoro_candles or None))
    elif args.action == "archive-etoro":
        if not args.etoro_candles:
            raise ValueError("--etoro-candles path is required for archive-etoro")
        res = {"ok": True, "archived_counts": merge_etoro_m5_archive(jload(Path(args.etoro_candles), {}))}
    elif args.action == "status":
        res = {
            "strategy_version": st["strategy_version"],
            "account_mode": st["account_mode"],
            "live_enabled": st["live_enabled"],
            "equity_usd": st["equity_usd"],
            "peak_equity_usd": st["peak_equity_usd"],
            "max_drawdown_pct": st["max_drawdown_pct"],
            "open_positions_count": len(st["open_positions"]),
            "closed_trades_count": len(st["closed_trades"]),
            "updated_at_myt": st["updated_at_myt"],
        }
    elif args.action == "record-open":
        res = cmd_record_open(args, cfg, st)
    elif args.action == "record-modify":
        res = cmd_record_modify(args, cfg, st)
    elif args.action == "record-close":
        res = cmd_record_close(args, cfg, st)
    else:
        raise ValueError(f"Unknown action: {args.action}")

    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
