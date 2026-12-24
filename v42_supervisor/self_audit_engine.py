#!/usr/bin/env python3
"""
V4.2_HIGH_WIN_DAYS Self-Audit & Evolution Engine.
Supports --mode daily | weekly | biweekly | monthly.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

PKG_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PKG_DIR / "config_v42.json"
STATE_DIR = PKG_DIR / "state"
REPORTS_DIR = PKG_DIR / "reports"
HISTORY_DIR = PKG_DIR / "config_history"
MYT = timezone(timedelta(hours=8))


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def archive_config_snapshot(cfg_path: Path, dt_myt: datetime) -> str:
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    raw = cfg_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()[:12]
    for existing in sorted(HISTORY_DIR.glob("config_v42_*.json")):
        if hashlib.sha256(existing.read_bytes()).hexdigest()[:12] == digest:
            return existing.name
    fname = f"config_v42_{dt_myt.strftime('%Y%m%d_%H%M%S')}_{digest}.json"
    shutil.copy2(cfg_path, HISTORY_DIR / fname)
    return fname


def audit_trades(trades: List[Dict[str, Any]], cfg: Dict[str, Any], dt_myt: datetime) -> Dict[str, Any]:
    v4_rules = cfg["v4_supervisor_rules"]
    gov = cfg["governance"]
    if not trades:
        return {
            "total_closed": 0,
            "net_pnl_usd": 0.0,
            "win_rate_pct": None,
            "avg_slippage_r": 0.0,
            "port_h20_mean_r": None,
            "port_h20_throttle_active": False,
            "dd_pct": 0.0,
            "dd_throttle_mult": 1.0,
            "m10_audit": {"triggered_count": 0, "protected_count": 0, "sold_early_count": 0, "net_r_delta": 0.0},
            "demotion_candidates": [],
            "losing_days_count": 0,
        }

    net_pnl = sum(float(t.get("pnl_usd", 0.0)) for t in trades)
    wins = sum(1 for t in trades if float(t.get("pnl_usd", 0.0)) > 0)
    wr = round(100.0 * wins / len(trades), 2)
    slips = [float(t.get("slippage_r", 0.0)) for t in trades]
    avg_slip = round(sum(slips) / len(slips), 4) if slips else 0.0

    win_n = int(v4_rules["port_health"]["window_trades"])
    last_n = trades[-win_n:]
    port_h20_mean = round(sum(float(t.get("r_net", 0.0)) for t in last_n) / len(last_n), 4)
    port_h20_active = len(last_n) >= win_n and port_h20_mean < float(v4_rules["port_health"]["neg_expectancy_r_th"])

    eq = float(v4_rules["risk_sizing"]["start_capital_usd"])
    peak = eq
    max_dd = 0.0
    for t in trades:
        eq += float(t.get("pnl_usd", 0.0))
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
    cur_dd = (peak - eq) / peak if peak > 0 else 0.0
    dd_mult = 1.0
    if cur_dd >= float(v4_rules["dd_throttle"]["tier2_dd_pct"]):
        dd_mult = float(v4_rules["dd_throttle"]["tier2_mult"])
    elif cur_dd >= float(v4_rules["dd_throttle"]["tier1_dd_pct"]):
        dd_mult = float(v4_rules["dd_throttle"]["tier1_mult"])

    m10_trades = [t for t in trades if t.get("m10_exit_triggered")]
    protected = sum(1 for t in m10_trades if float(t.get("m10_delta_r", 0.0)) >= 0)
    sold_early = len(m10_trades) - protected
    m10_net_r = round(sum(float(t.get("m10_delta_r", 0.0)) for t in m10_trades), 3)

    cutoff_ts = (dt_myt - timedelta(days=14)).timestamp()
    by_strat: Dict[str, List[float]] = defaultdict(list)
    daily_pnl: Dict[str, float] = defaultdict(float)
    for t in trades:
        ts = float(t.get("close_ts", 0.0))
        day_key = t.get("close_day_myt") or datetime.fromtimestamp(ts, tz=MYT).strftime("%Y-%m-%d")
        daily_pnl[day_key] += float(t.get("pnl_usd", 0.0))
        if ts >= cutoff_ts:
            by_strat[str(t.get("strategy", "UNKNOWN"))].append(float(t.get("r_net", 0.0)))

    min_n = int(gov["demotion_rule"]["min_sample_trades"])
    max_r = float(gov["demotion_rule"]["max_mean_r_for_demotion"])
    demote_cands = []
    for st, rs in by_strat.items():
        if len(rs) >= min_n:
            mr = sum(rs) / len(rs)
            if mr < max_r:
                demote_cands.append({"strategy": st, "n_trades": len(rs), "mean_r": round(mr, 4)})

    return {
        "total_closed": len(trades),
        "net_pnl_usd": round(net_pnl, 2),
        "win_rate_pct": wr,
        "avg_slippage_r": avg_slip,
        "port_h20_mean_r": port_h20_mean,
        "port_h20_throttle_active": port_h20_active,
        "dd_pct": round(cur_dd * 100.0, 2),
        "max_dd_pct": round(max_dd * 100.0, 2),
        "dd_throttle_mult": dd_mult,
        "m10_audit": {"triggered_count": len(m10_trades), "protected_count": protected, "sold_early_count": sold_early, "net_r_delta": m10_net_r},
        "demotion_candidates": demote_cands,
        "losing_days_count": sum(1 for v in daily_pnl.values() if v < 0),
    }


def evaluate_promotion_gate(candidate: Optional[Dict[str, Any]], cfg: Dict[str, Any]) -> Dict[str, Any]:
    if not candidate:
        return {"has_candidate": False, "passed": False, "reason": "本期无待审新候选策略，维持 V4.2_HIGH_WIN_DAYS"}
    gate = cfg["governance"]["promotion_gate_4_windows"]
    inc = cfg["incumbent_benchmarks"]
    req_wins = gate["required_windows"]
    min_n = int(gate["min_sample_trades_per_window"])
    checks = []
    all_pass = bool(candidate.get("zero_lookahead", False))
    for w in req_wins:
        c_w = candidate.get("windows", {}).get(w, {})
        i_w = inc.get(w, {})
        n_ok = int(c_w.get("n_trades", 0)) >= min_n
        net_ok = float(c_w.get("total_net", -1e9)) > float(i_w.get("total_net", 1e9))
        passed = n_ok and net_ok
        if not passed:
            all_pass = False
        checks.append({"window": w, "cand_net": c_w.get("total_net"), "inc_net": i_w.get("total_net"), "cand_n": c_w.get("n_trades"), "passed": passed})
    return {
        "has_candidate": True,
        "candidate_name": candidate.get("name", "UNNAMED"),
        "zero_lookahead": bool(candidate.get("zero_lookahead", False)),
        "passed": all_pass,
        "checks": checks,
        "reason": "四窗口全部跑赢基准且零未来函数，满足上线门槛" if all_pass else "未满足四窗口全胜或样本/零未来函数门槛，拒绝替换",
    }


def render_report_md(mode: str, payload: Dict[str, Any]) -> str:
    bt = chr(96)
    mode_cn = {"daily": "每日收盘自审", "weekly": "每周自动周审", "biweekly": "双周滚动OOS体检", "monthly": "月度大审与换挡评估"}[mode]
    ta = payload["trade_audit"]
    pg = payload["promotion_gate"]
    ms = payload.get("market_snapshot_summary", {})
    inc = payload["incumbent_benchmarks"]
    lines = [
        f"# V4.2_HIGH_WIN_DAYS {mode_cn}报告",
        "",
        f"- **生成时间 (MYT)**：{payload['generated_at_myt']}",
        f"- **运行模式**：{bt}{payload['account_mode']}{bt}（{bt}live_enabled={str(payload['live_enabled']).lower()}{bt}）",
        f"- **策略组合是否变更 ({bt}strategy_changed{bt})**：{bt}{str(payload['strategy_changed']).lower()}{bt}（周日通知仅在变更时触发）",
        f"- **配置归档快照**：{bt}config_history/{payload['config_snapshot']}{bt}",
        "",
        "## 一、成交与风控审计",
    ]
    if ta["total_closed"] == 0:
        lines.append(f"- 当前处于 **纯监控模式（{bt}monitor_only{bt}）**，本周期实盘/Demo 已平仓单为 {bt}0{bt} 笔，无仓位变动。")
    else:
        lines.extend([
            f"- 已平仓笔数：**{ta['total_closed']} 笔**，净盈亏：**${ta['net_pnl_usd']:+.2f}**，胜率：**{ta['win_rate_pct']}%**，亏损日：{ta['losing_days_count']} 天。",
            f"- 平均滑点偏差：{bt}{ta['avg_slippage_r']:+.4f}R{bt}。",
            f"- {bt}PortH20{bt} 滚动期望：{bt}{ta['port_h20_mean_r']}{bt}（缩仓触发：{bt}{ta['port_h20_throttle_active']}{bt}）；当前回撤：{bt}{ta['dd_pct']}%{bt}（降速乘数：{bt}{ta['dd_throttle_mult']}x{bt}）。",
            f"- **M10 震荡移动止盈审计**：触发 {bt}{ta['m10_audit']['triggered_count']}{bt} 次（锁对 {bt}{ta['m10_audit']['protected_count']}{bt} / 卖飞 {bt}{ta['m10_audit']['sold_early_count']}{bt}，净 R 贡献 {bt}{ta['m10_audit']['net_r_delta']:+.3f}R{bt}）。",
        ])
    lines.extend([
        "",
        "## 二、子策略淘汰与四窗口上线门禁",
        f"- 近 2 周滚动淘汰触发（样本 >= 20 且均值 < 0R）：**{len(ta['demotion_candidates'])} 个**" + ("" if not ta["demotion_candidates"] else f" -> {bt}{ta['demotion_candidates']}{bt}"),
        f"- 新策略/参数四窗口门禁（3M/1M/2W/1W 全胜基准）：{bt}{pg['reason']}{bt}",
        "",
        "## 三、当前市场快照与资金换挡状态",
        f"- 最新市场监控时间：{ms.get('updated_at_myt', 'N/A')}（开市品种 {ms.get('open_symbols', 0)}/{ms.get('total_symbols', 10)}，M10 激活 {ms.get('m10_active_symbols', 0)}）",
        f"- 资金档位：{bt}{payload['capital_tier_status']}{bt}",
        "",
        f"## 四、当前在跑基准成绩（{bt}V4.2_HIGH_WIN_DAYS{bt}，14 策略）",
        f"- 全年 12M：期末 ${inc['FULL_12M']['end_eq']} · 回撤 {inc['FULL_12M']['max_dd_pct']}% · 胜率 {inc['FULL_12M']['wr']}% · 周胜 {inc['FULL_12M']['pos_weeks']}/{inc['FULL_12M']['pos_weeks']+inc['FULL_12M']['neg_weeks']} · 月胜 {inc['FULL_12M']['pos_months']}/{inc['FULL_12M']['total_months']}",
        f"- 纯样本外四窗：3M +${inc['OOS_3M']['total_net']} (DD {inc['OOS_3M']['max_dd_pct']}%) · 1M +${inc['OOS_1M']['total_net']} · 2W +${inc['OOS_2W']['total_net']} · 1W +${inc['OOS_1W']['total_net']}",
        "",
    ])
    return "\n".join(lines)


def run_audit(mode: str) -> Dict[str, Any]:
    cfg = load_json(CONFIG_PATH)
    assert cfg is not None, f"Missing config: {CONFIG_PATH}"
    dt_myt = datetime.now(MYT)
    snap_name = archive_config_snapshot(CONFIG_PATH, dt_myt)
    trades = load_json(STATE_DIR / "closed_trades.json", default=[]) or []
    candidate = load_json(STATE_DIR / "candidate_eval.json", default=None)
    mkt_state = load_json(STATE_DIR / "latest_market_state.json", default={}) or {}

    ta = audit_trades(trades, cfg, dt_myt)
    pg = evaluate_promotion_gate(candidate, cfg)
    strategy_changed = bool(len(ta["demotion_candidates"]) > 0 or pg["passed"])

    start_cap = float(cfg["v4_supervisor_rules"]["risk_sizing"]["start_capital_usd"])
    cur_eq = start_cap + float(ta["net_pnl_usd"])
    if cur_eq >= float(cfg["capital_tier_rules"]["tier2_growth_cap"]["equity_trigger_usd"]):
        tier_status = f"当前净值 ${cur_eq:.2f} >= $1,000，进入连续 4 周达标观察（达标后评估切 V4_SUPERVISOR_CORE）"
    else:
        tier_status = f"当前虚拟/参考净值 ${cur_eq:.2f}（$200-$800 起步档，继续锁定 V4.2_HIGH_WIN_DAYS）"

    payload = {
        "mode": mode,
        "strategy_version": cfg["strategy_version"],
        "live_enabled": bool(cfg["live_enabled"]),
        "account_mode": cfg["account_mode"],
        "generated_at_myt": dt_myt.strftime("%Y-%m-%d %H:%M:%S MYT"),
        "strategy_changed": strategy_changed,
        "notify_sunday": bool(mode == "weekly" and strategy_changed and cfg["governance"]["notify_sunday_only_if_strategy_changed"]),
        "config_snapshot": snap_name,
        "trade_audit": ta,
        "promotion_gate": pg,
        "capital_tier_status": tier_status,
        "market_snapshot_summary": {"updated_at_myt": mkt_state.get("updated_at_myt", "N/A"), **(mkt_state.get("summary", {}))},
        "incumbent_benchmarks": cfg["incumbent_benchmarks"],
    }

    out_dir = REPORTS_DIR / mode
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "latest.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out_dir / "latest.md").write_text(render_report_md(mode, payload), encoding="utf-8")
    print(f"[{payload['generated_at_myt']}] self_audit_engine ({mode}) OK | strategy_changed={strategy_changed} snapshot={snap_name}")
    return payload


def main() -> None:
    ap = argparse.ArgumentParser(description="V4.2_HIGH_WIN_DAYS Self-Audit Engine")
    ap.add_argument("--mode", choices=["daily", "weekly", "biweekly", "monthly"], required=True)
    args = ap.parse_args()
    run_audit(args.mode)


if __name__ == "__main__":
    main()
