#!/usr/bin/env python3
"""
V4.2_HIGH_WIN_DAYS Self-Audit & Evolution Engine.
Supports:
  --mode daily | weekly | biweekly | monthly
  --verify-1y [--preset test_a_pass|test_b_reject|self_check] [--candidate-json FILE] [--incumbent-json FILE] [--output-json FILE]

IRON RULE: No strategy, parameter, or exit change may ever be promoted without
actually executing the full 1-year historical M5 bar-by-bar replay + 4 OOS windows
(FULL_12M, OOS_3M, OOS_1M, OOS_2W, OOS_1W) against the incumbent.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PKG_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PKG_DIR / "config_v42.json"
STATE_DIR = PKG_DIR / "state"
REPORTS_DIR = PKG_DIR / "reports"
HISTORY_DIR = PKG_DIR / "config_history"
MYT = timezone(timedelta(hours=8))

DEFAULT_LOCAL_DATASET = Path("/workspace/forex-bot-gh/lab/regime_v3_sniper_20261225/enriched_unified.pkl")
DEFAULT_LOCAL_ENGINE_DIR = Path("/workspace/forex-bot-gh/lab/regime_v4_losing_day_opt_20261225")

_CACHED_REPLAY_DATA: Optional[Tuple[Any, Any]] = None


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


def default_incumbent_spec_from_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    m10 = cfg.get("m10_exit_rules", {})
    demoted = [s["name"] for s in cfg.get("demoted_strategies", [])]
    return {
        "name": cfg.get("strategy_version", "V4.2_HIGH_WIN_DAYS"),
        "m10_params": {
            "be_trig_r": float(m10.get("be_trig_r", 0.75)),
            "be_lock_r": float(m10.get("be_lock_r", 0.05)),
            "trail_trig_r": float(m10.get("trail_trig_r", 0.85)),
            "trail_dist_r": float(m10.get("trail_dist_r", 0.60)),
        },
        "drop_strats": demoted,
        "sim_kwargs": {},
    }


def _resolve_local_backtest_paths(cfg: Optional[Dict[str, Any]] = None) -> Tuple[Path, Path]:
    gate = (cfg or {}).get("governance", {}).get("promotion_gate_5_windows", {})
    ds = Path(gate.get("local_dataset_path", str(DEFAULT_LOCAL_DATASET)))
    eng = Path(gate.get("local_engine_dir", str(DEFAULT_LOCAL_ENGINE_DIR)))
    return ds, eng


def run_full_1y_backtest_gate(
    candidate_spec: Dict[str, Any],
    incumbent_spec: Optional[Dict[str, Any]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    REAL executable 1-year + 4-window OOS backtest gate.
    Runs zero-lookahead M5 bar-by-bar replay for BOTH incumbent and candidate across:
      1. FULL_12M (2025-12-15..2026-12-23, $200 start): cand.end_eq > inc.end_eq AND cand.max_dd_pct <= inc.max_dd_pct + 1.0 AND cand.pos_months >= 12
      2. OOS_3M   (fresh $200 + causal warmup): cand.total_net > inc.total_net AND cand.n_trades >= 20
      3. OOS_1M   (fresh $200 + causal warmup): cand.total_net > inc.total_net AND cand.n_trades >= 20
      4. OOS_2W   (fresh $200 + causal warmup): cand.total_net > inc.total_net AND cand.n_trades >= 20
      5. OOS_1W   (fresh $200 + causal warmup): cand.total_net > inc.total_net
    If local dataset is absent (e.g. GitHub Actions), explicitly blocks promotion.
    NEVER modifies config_v42.json.
    """
    global _CACHED_REPLAY_DATA
    t0 = time.time()
    dt_myt = datetime.now(MYT)
    if cfg is None:
        cfg = load_json(CONFIG_PATH, default={}) or {}
    if incumbent_spec is None:
        incumbent_spec = default_incumbent_spec_from_config(cfg)

    ds_path, eng_dir = _resolve_local_backtest_paths(cfg)
    engine_file = eng_dir / "v42_common.py"
    if not ds_path.exists() or not engine_file.exists():
        return {
            "approved": False,
            "promotion_blocked": True,
            "reason": "local_1y_backtest_required",
            "detail": f"Local 1Y dataset ({ds_path}) or engine ({engine_file}) absent; auto-promotion blocked.",
            "incumbent_name": incumbent_spec.get("name", "INCUMBENT"),
            "candidate_name": candidate_spec.get("name", "CANDIDATE"),
            "failing_windows": ["FULL_12M", "OOS_3M", "OOS_1M", "OOS_2W", "OOS_1W"],
            "checks": [],
            "config_modified": False,
            "verified_at_myt": dt_myt.strftime("%Y-%m-%d %H:%M:%S MYT"),
            "elapsed_sec": round(time.time() - t0, 3),
        }

    eng_str = str(eng_dir)
    if eng_str not in sys.path:
        sys.path.insert(0, eng_str)
    from v42_common import (  # type: ignore
        HIGH_WR_STRATS,
        W_1M_S,
        W_1W_S,
        W_2W_S,
        W_3M_S,
        W_END,
        W_FULL_S,
        b4_mask,
        extended_metrics,
        prepare_replay_dataset,
        run_on_base,
        sim_v42,
    )

    if _CACHED_REPLAY_DATA is None:
        _CACHED_REPLAY_DATA = prepare_replay_dataset()
    uni_base, sym_packs = _CACHED_REPLAY_DATA

    def _build_pool(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
        m10_params = spec.get("m10_params")
        if m10_params:
            replayed = run_on_base(uni_base, sym_packs, m10_params, b4_mask)
        else:
            replayed = uni_base
        base_strats = set(spec.get("base_strats", HIGH_WR_STRATS))
        return [t for t in replayed if t["strat"] in base_strats]

    def _run_spec_windows(spec: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        pool = _build_pool(spec)
        drop_strats = set(spec.get("drop_strats", [])) or None
        drop_syms = set(spec.get("drop_syms", [])) or None
        extra_kw = dict(spec.get("sim_kwargs", {}) or {})
        windows = [
            ("FULL_12M", W_FULL_S, W_END, False),
            ("OOS_3M", W_3M_S, W_END, True),
            ("OOS_1M", W_1M_S, W_END, True),
            ("OOS_2W", W_2W_S, W_END, True),
            ("OOS_1W", W_1W_S, W_END, True),
        ]
        out: Dict[str, Dict[str, Any]] = {}
        for wname, ws, we, use_warm in windows:
            r = sim_v42(
                pool,
                ws,
                we,
                200.0,
                warmup_history_trades=(pool if use_warm else None),
                drop_strats=drop_strats,
                drop_syms=drop_syms,
                **extra_kw,
            )
            out[wname] = extended_metrics(r["taken"], r["sigs"], ws, we, 200.0)
        return out

    inc_res = _run_spec_windows(incumbent_spec)
    cand_res = _run_spec_windows(candidate_spec)

    gate_cfg = cfg.get("governance", {}).get("promotion_gate_5_windows", {})
    full_rules = gate_cfg.get("full_12m_rules", {})
    dd_tol = float(full_rules.get("max_dd_tolerance_pct", 1.0))
    min_pos_mo = int(full_rules.get("min_profitable_months", 12))
    oos_rules = gate_cfg.get("oos_rules", {})

    checks: List[Dict[str, Any]] = []
    failing_windows: List[str] = []

    # 1. FULL_12M gate
    ci, ii = cand_res["FULL_12M"], inc_res["FULL_12M"]
    eq_ok = float(ci["end_eq"]) > float(ii["end_eq"])
    dd_ok = float(ci["max_dd_pct"]) <= float(ii["max_dd_pct"]) + dd_tol
    mo_ok = int(ci["pos_months"]) >= min_pos_mo
    full_pass = eq_ok and dd_ok and mo_ok
    if not full_pass:
        failing_windows.append("FULL_12M")
    checks.append({
        "window": "FULL_12M",
        "passed": full_pass,
        "cand_end_eq": round(float(ci["end_eq"]), 2),
        "inc_end_eq": round(float(ii["end_eq"]), 2),
        "cand_net": round(float(ci["total_net"]), 2),
        "inc_net": round(float(ii["total_net"]), 2),
        "cand_dd_pct": round(float(ci["max_dd_pct"]), 2),
        "inc_dd_pct": round(float(ii["max_dd_pct"]), 2),
        "cand_pos_months": int(ci["pos_months"]),
        "cand_total_months": int(ci["total_months"]),
        "cand_n_trades": int(ci["n_trades"]),
        "inc_n_trades": int(ii["n_trades"]),
        "subchecks": {"beat_equity": eq_ok, "dd_within_tol": dd_ok, "min_profitable_months": mo_ok},
    })

    # 2..5 OOS gates
    for wname, default_min_n in [("OOS_3M", 20), ("OOS_1M", 20), ("OOS_2W", 20), ("OOS_1W", 1)]:
        c_m, i_m = cand_res[wname], inc_res[wname]
        min_n = int(oos_rules.get(wname, {}).get("min_sample_trades", default_min_n))
        net_ok = float(c_m["total_net"]) > float(i_m["total_net"])
        n_ok = int(c_m["n_trades"]) >= min_n
        w_pass = net_ok and n_ok
        if not w_pass:
            failing_windows.append(wname)
        checks.append({
            "window": wname,
            "passed": w_pass,
            "cand_end_eq": round(float(c_m["end_eq"]), 2),
            "inc_end_eq": round(float(i_m["end_eq"]), 2),
            "cand_net": round(float(c_m["total_net"]), 2),
            "inc_net": round(float(i_m["total_net"]), 2),
            "cand_dd_pct": round(float(c_m["max_dd_pct"]), 2),
            "inc_dd_pct": round(float(i_m["max_dd_pct"]), 2),
            "cand_n_trades": int(c_m["n_trades"]),
            "inc_n_trades": int(i_m["n_trades"]),
            "min_n_required": min_n,
            "subchecks": {"beat_net": net_ok, "min_sample_ok": n_ok},
        })

    approved = len(failing_windows) == 0
    return {
        "approved": approved,
        "promotion_blocked": False,
        "zero_lookahead": True,
        "incumbent_name": incumbent_spec.get("name", "INCUMBENT"),
        "candidate_name": candidate_spec.get("name", "CANDIDATE"),
        "failing_windows": failing_windows,
        "reason": "ALL_5_WINDOWS_PASSED_REAL_1Y_REPLAY" if approved else f"REJECTED_FAILING_WINDOWS:{failing_windows}",
        "checks": checks,
        "config_modified": False,
        "verified_at_myt": dt_myt.strftime("%Y-%m-%d %H:%M:%S MYT"),
        "elapsed_sec": round(time.time() - t0, 2),
    }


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
    ds_path, eng_dir = _resolve_local_backtest_paths(cfg)
    local_ready = ds_path.exists() and (eng_dir / "v42_common.py").exists()
    if not candidate:
        return {
            "has_candidate": False,
            "passed": False,
            "promotion_blocked": not local_ready,
            "local_1y_dataset_present": local_ready,
            "reason": "本期无待审新候选策略，维持 V4.2_HIGH_WIN_DAYS" if local_ready else "local_1y_backtest_required (云端环境无本地1年M5数据，禁止自动上线任何策略改动)",
        }
    if not local_ready:
        return {
            "has_candidate": True,
            "candidate_name": candidate.get("name", "UNNAMED"),
            "passed": False,
            "promotion_blocked": True,
            "local_1y_dataset_present": False,
            "reason": "local_1y_backtest_required",
            "detail": "GitHub Actions / remote runner lacks local 1-year M5 dataset; auto-promotion is strictly blocked.",
        }
    # Local dataset exists -> execute real 1-year + 4-window OOS replay gate
    cand_spec = candidate.get("candidate_spec", candidate)
    gate_res = run_full_1y_backtest_gate(cand_spec, incumbent_spec=default_incumbent_spec_from_config(cfg), cfg=cfg)
    return {
        "has_candidate": True,
        "candidate_name": gate_res["candidate_name"],
        "passed": bool(gate_res["approved"]),
        "promotion_blocked": bool(gate_res["promotion_blocked"]),
        "local_1y_dataset_present": True,
        "zero_lookahead": bool(gate_res.get("zero_lookahead", False)),
        "failing_windows": gate_res["failing_windows"],
        "checks": gate_res["checks"],
        "reason": gate_res["reason"],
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
        "## 二、子策略淘汰与实跑1年+四窗口上线铁门槛",
        f"- 近 2 周滚动淘汰触发（样本 >= 20 且均值 < 0R）：**{len(ta['demotion_candidates'])} 个**" + ("" if not ta["demotion_candidates"] else f" -> {bt}{ta['demotion_candidates']}{bt}"),
        f"- 实跑 1 年历史 + 3M/1M/2W/1W 五窗口门禁：{bt}{pg['reason']}{bt}（{bt}promotion_blocked={str(pg.get('promotion_blocked', False)).lower()}{bt}）",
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
    print(f"[{payload['generated_at_myt']}] self_audit_engine ({mode}) OK | strategy_changed={strategy_changed} promotion_blocked={pg.get('promotion_blocked', False)} snapshot={snap_name}")
    return payload


def _preset_specs(preset: str, cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    v42_spec = default_incumbent_spec_from_config(cfg)
    v4_b4_spec = {
        "name": "V4_HIGHWR_B4",
        "m10_params": {"be_trig_r": 1.00, "be_lock_r": 0.05, "trail_trig_r": 1.00, "trail_dist_r": 0.80},
        "drop_strats": [],
        "sim_kwargs": {},
    }
    if preset == "test_a_pass":
        return v42_spec, v4_b4_spec
    if preset == "test_b_reject":
        return v4_b4_spec, v42_spec
    if preset == "self_check":
        return v42_spec, v42_spec
    raise ValueError(f"Unknown preset: {preset}")


def main() -> None:
    ap = argparse.ArgumentParser(description="V4.2_HIGH_WIN_DAYS Self-Audit & Mandatory 1Y Backtest Gate Engine")
    ap.add_argument("--mode", choices=["daily", "weekly", "biweekly", "monthly"], default=None)
    ap.add_argument("--verify-1y", action="store_true", help="Run real 1-year + 4-window OOS backtest promotion gate")
    ap.add_argument("--preset", choices=["test_a_pass", "test_b_reject", "self_check"], default="self_check")
    ap.add_argument("--candidate-json", type=str, default=None)
    ap.add_argument("--incumbent-json", type=str, default=None)
    ap.add_argument("--output-json", type=str, default=None)
    args = ap.parse_args()

    if args.verify_1y:
        cfg = load_json(CONFIG_PATH, default={}) or {}
        if args.candidate_json:
            cand = load_json(Path(args.candidate_json))
            inc = load_json(Path(args.incumbent_json)) if args.incumbent_json else default_incumbent_spec_from_config(cfg)
        else:
            cand, inc = _preset_specs(args.preset, cfg)
        res = run_full_1y_backtest_gate(cand, inc, cfg)
        txt = json.dumps(res, ensure_ascii=False, indent=2)
        if args.output_json:
            Path(args.output_json).write_text(txt + "\n", encoding="utf-8")
        print(txt)
        return

    if not args.mode:
        ap.error("Either --mode or --verify-1y is required")
    run_audit(args.mode)


if __name__ == "__main__":
    main()
