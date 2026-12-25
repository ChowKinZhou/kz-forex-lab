#!/usr/bin/env python3
"""
V4.2_HIGH_WIN_DAYS 24-Hour Market Supervisor.
Fetches latest D1/H4/H1/M15 bars via yfinance (with clean retries & holiday/weekend handling),
computes V4.2 regime anatomy, risk multipliers, allowed strategy families, M10 range-trail status,
broker close & macro news blackout guards, and writes:
  - state/latest_market_state.json
  - state/MARKET_STATUS.md
STRICTLY MONITORING ONLY: never places, modifies, or closes any eToro orders.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
import yfinance as yf

PKG_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PKG_DIR / "config_v42.json"
STATE_DIR = PKG_DIR / "state"
MYT = timezone(timedelta(hours=8))


def now_myt() -> datetime:
    return datetime.now(MYT)


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    h, l, c = df["High"].astype(float), df["Low"].astype(float), df["Close"].astype(float)
    prev_c = c.shift(1)
    tr = pd.concat([(h - l).abs(), (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def compute_adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    h, l = df["High"].astype(float), df["Low"].astype(float)
    up = h.diff()
    dn = -l.diff()
    plus_dm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    atr = compute_atr(df, period).replace(0.0, np.nan)
    plus_di = 100.0 * plus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean() / atr
    minus_di = 100.0 * minus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean() / atr
    dx = (100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)).fillna(0.0)
    return dx.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def compute_choppiness(df: pd.DataFrame, period: int = 14) -> pd.Series:
    h, l, c = df["High"].astype(float), df["Low"].astype(float), df["Close"].astype(float)
    prev_c = c.shift(1)
    tr = pd.concat([(h - l).abs(), (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    sum_tr = tr.rolling(period, min_periods=period).sum()
    hh = h.rolling(period, min_periods=period).max()
    ll = l.rolling(period, min_periods=period).min()
    rng = (hh - ll).replace(0.0, np.nan)
    ratio = (sum_tr / rng).clip(lower=1e-9)
    return 100.0 * np.log10(ratio) / np.log10(float(period))


def compute_efficiency_ratio(df: pd.DataFrame, period: int = 14) -> pd.Series:
    c = df["Close"].astype(float)
    direction = (c - c.shift(period)).abs()
    volatility = c.diff().abs().rolling(period, min_periods=period).sum().replace(0.0, np.nan)
    return (direction / volatility).clip(0.0, 1.0)


def compute_trend_dir(df: pd.DataFrame, fast: int = 20, slow: int = 50) -> int:
    if len(df) < slow + 2:
        return 0
    c = df["Close"].astype(float)
    ema_f = c.ewm(span=fast, adjust=False).mean()
    ema_s = c.ewm(span=slow, adjust=False).mean()
    diff = float(ema_f.iloc[-1] - ema_s.iloc[-1])
    slope = float(ema_f.iloc[-1] - ema_f.iloc[-4])
    if diff > 0 and slope > 0:
        return 1
    if diff < 0 and slope < 0:
        return -1
    return 0


def resample_ohlc(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    if df.empty:
        return df
    return pd.DataFrame({
        "Open": df["Open"].resample(rule).first(),
        "High": df["High"].resample(rule).max(),
        "Low": df["Low"].resample(rule).min(),
        "Close": df["Close"].resample(rule).last(),
    }).dropna()


def fetch_history(ticker: str, period: str, interval: str, retries: int = 3) -> pd.DataFrame:
    for attempt in range(retries):
        try:
            df = yf.Ticker(ticker).history(period=period, interval=interval, auto_adjust=False)
            if df is not None and not df.empty:
                if df.index.tz is None:
                    df.index = df.index.tz_localize(timezone.utc)
                else:
                    df.index = df.index.tz_convert(timezone.utc)
                cols = [c for c in ["Open", "High", "Low", "Close"] if c in df.columns]
                return df[cols].dropna()
        except Exception:
            pass
        time.sleep(0.8 * (attempt + 1))
    return pd.DataFrame()


def check_broker_and_session(dt_myt: datetime, sym_cfg: Dict[str, Any], cfg: Dict[str, Any]) -> Tuple[bool, bool, str]:
    wd = dt_myt.weekday()
    hm = dt_myt.strftime("%H:%M")
    if wd == 6:
        return True, True, "周末休市 (周日)"
    if wd == 5 and hm >= "03:00":
        return True, True, "周末休市 (周六03:00 MYT后)"
    if wd == 5 and hm < "03:00":
        return False, True, "周六03:00强平窗口(禁开新仓)"
    if wd == 4 and hm >= cfg["session_rules"]["fri_no_new_entry_myt"]:
        return False, True, "周五23:00 MYT后禁开新仓"
    bc = sym_cfg.get("broker_close_myt")
    if bc and bc["start"] <= hm < bc["end"]:
        return True, True, f"券商休市 ({bc['start']}-{bc['end']} MYT)"
    return False, False, ""


def check_news_blackout(dt_utc: datetime, cfg: Dict[str, Any]) -> Tuple[bool, List[Dict[str, Any]]]:
    rules = cfg.get("news_blackout_rules", {})
    if not rules.get("enabled", True):
        return False, []
    cal_path = PKG_DIR / rules.get("calendar_file", "news_calendar.json")
    cal = load_json(cal_path, default=None)
    if not cal or "events" not in cal:
        return False, []
    before_m = int(rules.get("blackout_before_min", 30))
    after_m = int(rules.get("blackout_after_min", 30))
    active_events, upcoming = [], []
    for ev in cal.get("events", []):
        try:
            ev_utc = datetime.fromisoformat(ev["utc_time"].replace("Z", "+00:00"))
        except Exception:
            continue
        delta_min = (dt_utc - ev_utc).total_seconds() / 60.0
        ev_info = {
            "id": ev.get("id"),
            "currency": ev.get("currency"),
            "type": ev.get("type"),
            "title": ev.get("title"),
            "myt_time": ev_utc.astimezone(MYT).strftime("%Y-%m-%d %H:%M MYT"),
            "delta_min": round(delta_min, 1),
        }
        if -before_m <= delta_min <= after_m:
            active_events.append(ev_info)
        elif -1440 * 21 <= delta_min < -before_m:
            upcoming.append(ev_info)
    upcoming.sort(key=lambda x: abs(x["delta_min"]))
    return len(active_events) > 0, (active_events if active_events else upcoming[:3])


def classify_session(dt_myt: datetime) -> Tuple[int, str]:
    h = dt_myt.hour
    if 0 <= h < 8:
        return 0, "午夜/亚盘 (00-08 MYT)"
    if 8 <= h < 14:
        return 1, "亚欧衔接 (08-14 MYT)"
    if 14 <= h < 20:
        return 2, "欧盘核心 (14-20 MYT)"
    return 3, "欧美重叠/美盘 (20-24 MYT)"


def v2_route_base(vreg: int, treg: int, sess: int) -> float:
    if sess == 0:
        return 0.85 if treg != 2 else 0.0
    if vreg >= 2:
        return 1.50 if treg == 2 else 1.25
    if vreg == 1:
        if sess == 1:
            return 0.95
        if treg == 2:
            return 0.90
        if sess == 3:
            return 0.75
        return 0.0
    if sess == 1 and treg == 2:
        return 0.60
    return 0.0


def anatomy_label(treg: int, vreg: int, h4_adx: float, h1_chop: float, m15_er: float, is_stale: bool) -> str:
    if is_stale:
        return "休市/节假日静态快照"
    if h4_adx >= 28.0 and vreg >= 2 and m15_er < 0.25:
        return "高波强趋势+小周期插针洗盘(高危逆势)"
    if treg == 2 and vreg >= 2:
        return "高波强单边趋势"
    if treg == 2:
        return "温和单边趋势"
    if h1_chop >= 60.0 and vreg >= 2:
        return "高波剧烈锯齿震荡"
    if h1_chop >= 60.0 or treg == 0:
        return "窄幅/拉锯震荡盘"
    if vreg == 0:
        return "低波死水盘"
    return "过渡结构盘"


def analyze_symbol(sym: str, sym_cfg: Dict[str, Any], cfg: Dict[str, Any], dt_myt: datetime, dt_utc: datetime, news_blackout: bool) -> Dict[str, Any]:
    ticker = sym_cfg["yahoo_ticker"]
    digits = int(sym_cfg["digits"])
    df_d1 = fetch_history(ticker, period="120d", interval="1d")
    df_h1 = fetch_history(ticker, period="60d", interval="1h")
    df_m15 = fetch_history(ticker, period="5d", interval="15m")

    if df_h1.empty or len(df_h1) < 30:
        return {
            "symbol": sym,
            "etoro_instrument_id": sym_cfg["etoro_instrument_id"],
            "yahoo_ticker": ticker,
            "group": sym_cfg["group"],
            "status": "DATA_UNAVAILABLE",
            "market_open": False,
            "entry_permitted_now": False,
            "reason": "行情拉取为空(可能休市或数据源暂时无响应)",
        }

    df_h4 = resample_ohlc(df_h1, "4h")
    last_bar_utc = df_m15.index[-1].to_pydatetime() if not df_m15.empty else df_h1.index[-1].to_pydatetime()
    last_bar_myt = last_bar_utc.astimezone(MYT)
    stale_hours = round((dt_utc - last_bar_utc).total_seconds() / 3600.0, 2)
    is_stale = stale_hours > 3.5
    last_close = round(float(df_m15["Close"].iloc[-1] if not df_m15.empty else df_h1["Close"].iloc[-1]), digits)

    d1_dir = compute_trend_dir(df_d1, 20, 50)
    h4_dir = compute_trend_dir(df_h4, 20, 50)
    h1_dir = compute_trend_dir(df_h1, 20, 50)

    h4_adx_s = compute_adx(df_h4, 14)
    h1_adx_s = compute_adx(df_h1, 14)
    h1_atr_s = compute_atr(df_h1, 14)
    h1_chop_s = compute_choppiness(df_h1, 14)
    m15_er_s = compute_efficiency_ratio(df_m15, 14) if len(df_m15) >= 20 else pd.Series([0.3])

    h4_adx = round(float(h4_adx_s.iloc[-1]) if not np.isnan(h4_adx_s.iloc[-1]) else 20.0, 2)
    h1_adx = round(float(h1_adx_s.iloc[-1]) if not np.isnan(h1_adx_s.iloc[-1]) else 20.0, 2)
    h1_chop = round(float(h1_chop_s.iloc[-1]) if not np.isnan(h1_chop_s.iloc[-1]) else 50.0, 2)
    m15_er = round(float(m15_er_s.iloc[-1]) if not np.isnan(m15_er_s.iloc[-1]) else 0.30, 3)

    atr_window = h1_atr_s.dropna().tail(200)
    cur_atr = float(atr_window.iloc[-1]) if len(atr_window) else 0.0
    h1_atrp = round(float((atr_window <= cur_atr).mean() * 100.0) if len(atr_window) else 50.0, 1)

    if h1_adx >= 25.0 and h1_chop < 55.0:
        treg = 2
    elif h1_adx >= 18.0 and h1_chop < 60.0:
        treg = 1
    else:
        treg = 0

    if h1_atrp >= 85.0:
        vreg = 3
    elif h1_atrp >= 65.0:
        vreg = 2
    elif h1_atrp >= 30.0:
        vreg = 1
    else:
        vreg = 0

    sess_id, sess_label = classify_session(dt_myt)
    base_mult = v2_route_base(vreg, treg, sess_id)

    v4_rules = cfg["v4_supervisor_rules"]
    macro_strong = (h4_adx >= v4_rules["surg_macro_block"]["h4_adx_min"] and h1_atrp >= v4_rules["surg_macro_block"]["h1_atrp_min"])

    notes: List[str] = []
    if sess_id == 0:
        allowed_families = ["MEAN_REV(M15_WIDE_MR_BB)"] if treg != 2 else []
        notes.append("午夜强趋势禁用M15_WIDE_MR_BB" if treg == 2 else "午夜档MidTrim=0.60x(逆H4拦截)")
    else:
        allowed_families = []
        if base_mult > 0.0:
            allowed_families = ["BREAKOUT", "MEAN_REV", "TREND_PB"]
            if macro_strong:
                notes.append("SurgMacro启动:逆D1的BREAKOUT拦截,顺D1的MEAN_REV缩至0.50x")
            if h4_dir != 0 and h1_dir == 0:
                notes.append("H4/H1错配:MEAN_REV缩至0.45x")
            if h4_dir == 0 and h1_dir == 0:
                notes.append("无MTF共振:TREND_PB缩至0.65x")
        else:
            notes.append("低波/非优势时段base_mult=0(暂不开仓)")

    m10_cfg = cfg["m10_exit_rules"]
    is_midnight_m10 = dt_myt.hour in m10_cfg["apply_only_in"]["or_midnight_myt_hours"]
    m10_range_trail_active = bool(
        (treg == m10_cfg["apply_only_in"]["treg_equals"]) or
        (h1_chop >= float(m10_cfg["apply_only_in"]["or_h1_chop_gte"])) or
        is_midnight_m10
    )

    broker_close_active, session_blocked, close_reason = check_broker_and_session(dt_myt, sym_cfg, cfg)
    market_open = (not is_stale) and (not broker_close_active)
    if is_stale and not close_reason:
        close_reason = f"行情静止{stale_hours:.1f}h(节假日/休市)"

    entry_permitted = bool(market_open and (not session_blocked) and (not news_blackout) and base_mult > 0.0 and len(allowed_families) > 0)
    eff_mult = base_mult
    if sess_id == 0 and eff_mult > 0:
        eff_mult *= v4_rules["midnight_trim"]["scale_mult"]
    eff_mult = round(float(min(max(eff_mult, 0.0), v4_rules["risk_sizing"]["rm_clamp_max"])), 3)

    dir_txt = {1: "UP", -1: "DN", 0: "FLAT"}
    return {
        "symbol": sym,
        "etoro_instrument_id": sym_cfg["etoro_instrument_id"],
        "yahoo_ticker": ticker,
        "group": sym_cfg["group"],
        "subgroup": sym_cfg["subgroup"],
        "status": "OPEN" if market_open else "CLOSED_OR_HOLIDAY",
        "market_open": market_open,
        "last_price": last_close,
        "last_bar_myt": last_bar_myt.strftime("%Y-%m-%d %H:%M MYT"),
        "stale_hours": stale_hours,
        "indicators": {
            "d1_dir": dir_txt[d1_dir],
            "h4_dir": dir_txt[h4_dir],
            "h1_dir": dir_txt[h1_dir],
            "h4_adx": h4_adx,
            "h1_adx": h1_adx,
            "h1_atrp": h1_atrp,
            "h1_chop": h1_chop,
            "m15_er": m15_er,
            "treg": treg,
            "vreg": vreg,
        },
        "anatomy": anatomy_label(treg, vreg, h4_adx, h1_chop, m15_er, is_stale),
        "macro_strong": macro_strong,
        "session_id": sess_id,
        "session_label": sess_label,
        "base_route_mult": round(base_mult, 3),
        "effective_mult_preview": eff_mult,
        "allowed_families": allowed_families,
        "m10_range_trail_active": m10_range_trail_active,
        "m10_mode": "M10震荡移动止盈(BE+0.75R/Trail+0.85R-0.60R)" if m10_range_trail_active else "趋势放手(原定SL/TP)",
        "broker_close_active": broker_close_active,
        "news_blackout_active": news_blackout,
        "entry_permitted_now": entry_permitted,
        "block_reason": close_reason if not entry_permitted else "",
        "v42_notes": notes,
    }


def render_markdown(state: Dict[str, Any]) -> str:
    bt = chr(96)
    lines = [
        "# V4.2_HIGH_WIN_DAYS 24小时市场实时监控状态",
        "",
        f"- **更新时间 (MYT)**：{state['updated_at_myt']}",
        f"- **运行模式**：{bt}{state['account_mode']}{bt}（{bt}live_enabled={str(state['live_enabled']).lower()}{bt}，**严禁触发任何 eToro 实盘/Demo 下单**）",
        f"- **当前时段**：{state['session_label']}",
        f"- **宏观大新闻避险 (±30m)**：{'🔴 触发避险禁入' if state['news_blackout_active'] else '🟢 正常无避险'}",
        f"- **活跃开市品种**：{state['summary']['open_symbols']}/{state['summary']['total_symbols']} 个；当前允许新开信号：{state['summary']['entry_permitted_symbols']} 个；M10震荡移动止盈激活：{state['summary']['m10_active_symbols']} 个",
        "",
        "| 品种 | 报价 (最后K线 MYT) | 状态 | 行情解剖 | D1/H4/H1 | H4 ADX / H1 ATRp / Chop / M15 ER | V4.2乘数 | M10退场模式 |",
        "|---|---:|---|---|---|---:|---:|---|",
    ]
    for s in state["symbols"]:
        if s.get("status") == "DATA_UNAVAILABLE":
            lines.append(f"| {s['symbol']} | N/A | ⚪ 无数据 | {s.get('reason','')} | — | — | 0.00 | — |")
            continue
        ind = s["indicators"]
        st_icon = "🟢 开市" if s["market_open"] else "⏸️ 休市"
        dirs = f"{ind['d1_dir']}/{ind['h4_dir']}/{ind['h1_dir']}"
        metrics = f"{ind['h4_adx']:.1f} / {ind['h1_atrp']:.0f}% / {ind['h1_chop']:.1f} / {ind['m15_er']:.2f}"
        m10_short = "🟡 M10追踪" if s["m10_range_trail_active"] else "🟢 趋势放手"
        lines.append(f"| **{s['symbol']}** | {s['last_price']} ({s['last_bar_myt'][5:16]}) | {st_icon} | {s['anatomy']} | {dirs} | {metrics} | {s['effective_mult_preview']:.2f}x | {m10_short} |")

    if state["news_events"]:
        lines.extend(["", "## 近期高影响宏观事件 (USD/EUR/GBP ±30m 避险)"])
        for ev in state["news_events"]:
            lines.append(f"- **{ev['myt_time']}** [{ev['currency']} {ev['type']}] {ev['title']}")

    lines.extend([
        "",
        "## V4.2 冻结规则摘要",
        f"- 启用子策略 ({len(state['active_strategies'])} 个)：{bt}{', '.join(state['active_strategies'])}{bt}",
        f"- 已剔除死重子策略：{bt}{', '.join(state['demoted_strategies'])}{bt}",
        f"- M10 移动止盈仅在震荡/锯齿/午夜档启用（{bt}+0.75R{bt} 保本、{bt}+0.85R{bt} 启动 {bt}0.60R{bt} 追踪）；趋势单完全放手。",
        "",
    ])
    return "\n".join(lines)


def run_once(quiet: bool = False) -> Dict[str, Any]:
    cfg = load_json(CONFIG_PATH)
    assert cfg is not None, f"Missing config: {CONFIG_PATH}"
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    dt_myt = now_myt()
    dt_utc = dt_myt.astimezone(timezone.utc)
    sess_id, sess_label = classify_session(dt_myt)
    news_blackout, news_events = check_news_blackout(dt_utc, cfg)

    sym_results: List[Dict[str, Any]] = []
    for sym, sym_cfg in cfg["symbols"].items():
        sym_results.append(analyze_symbol(sym, sym_cfg, cfg, dt_myt, dt_utc, news_blackout))

    open_cnt = sum(1 for s in sym_results if s.get("market_open"))
    perm_cnt = sum(1 for s in sym_results if s.get("entry_permitted_now"))
    m10_cnt = sum(1 for s in sym_results if s.get("m10_range_trail_active"))

    state = {
        "strategy_version": cfg["strategy_version"],
        "live_enabled": bool(cfg["live_enabled"]),
        "account_mode": cfg["account_mode"],
        "updated_at_myt": dt_myt.strftime("%Y-%m-%d %H:%M:%S MYT"),
        "updated_at_utc": dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "session_id": sess_id,
        "session_label": sess_label,
        "news_blackout_active": news_blackout,
        "news_events": news_events,
        "active_strategies": [s["name"] for s in cfg["active_strategies"]],
        "demoted_strategies": [s["name"] for s in cfg["demoted_strategies"]],
        "summary": {
            "total_symbols": len(sym_results),
            "open_symbols": open_cnt,
            "closed_or_holiday_symbols": len(sym_results) - open_cnt,
            "entry_permitted_symbols": perm_cnt,
            "m10_active_symbols": m10_cnt,
        },
        "symbols": sym_results,
    }

    (STATE_DIR / "latest_market_state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (STATE_DIR / "MARKET_STATUS.md").write_text(render_markdown(state), encoding="utf-8")

    if not quiet:
        print(f"[{state['updated_at_myt']}] V4.2 market_supervisor OK | mode={state['account_mode']} live={state['live_enabled']} | open={open_cnt}/{len(sym_results)} permitted={perm_cnt} m10_active={m10_cnt} news_blackout={news_blackout}")
    return state


def main() -> None:
    ap = argparse.ArgumentParser(description="V4.2_HIGH_WIN_DAYS 24h Market Supervisor")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    run_once(quiet=args.quiet)


if __name__ == "__main__":
    main()
