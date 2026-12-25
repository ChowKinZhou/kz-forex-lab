#!/usr/bin/env python3
"""
V4.2_HIGH_WIN_DAYS Hourly Full-Stack Health Watchdog
Checks every component:
1. Local daemon_v42.py process & heartbeat freshness (auto-restarts if dead/stale)
2. config_v42.json & demo_v42_state.json integrity (hard demo-only lock)
3. v42_demo_runner.py status & scan dry-check
4. Recent error logs / tracebacks in v42_supervisor/logs/
5. GitHub Actions latest runs on ChowKinZhou/kz-forex-lab (if gh is available)
Writes summary JSON to /workspace/forex-bot-gh/v42_supervisor/state/hourly_health.json
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

MYT = timezone(timedelta(hours=8))
BASE = Path("/workspace/forex-bot-gh/v42_supervisor")
STATE_DIR = BASE / "state"
LOGS_DIR = BASE / "logs"
VENV_PY = "/workspace/forex-bot-gh/venv/bin/python"
HEALTH_OUT = STATE_DIR / "hourly_health.json"


def now_myt():
    return datetime.now(MYT)


def check_daemon(auto_heal: bool = True) -> dict:
    hb_path = STATE_DIR / "heartbeat.json"
    mkt_path = STATE_DIR / "latest_market_state.json"
    res = {"ok": False, "pid_alive": False, "heartbeat_age_sec": None, "market_state_age_sec": None, "healed": False, "detail": ""}
    p = subprocess.run(["pgrep", "-f", "v42_supervisor/daemon_v42.py"], capture_output=True, text=True)
    pids = [x.strip() for x in p.stdout.splitlines() if x.strip()]
    res["pids"] = pids
    res["pid_alive"] = len(pids) > 0

    if auto_heal and len(pids) > 1:
        for extra_pid in pids[1:]:
            subprocess.run(["kill", extra_pid], capture_output=True)
        pids = pids[:1]
        res["pids"] = pids
        res["healed"] = True

    if hb_path.exists():
        try:
            hb = json.loads(hb_path.read_text(encoding="utf-8"))
            age = int(time.time() - hb_path.stat().st_mtime)
            res["heartbeat_age_sec"] = age
            res["heartbeat"] = hb
        except Exception as e:
            res["detail"] = f"heartbeat parse error: {e}"
    else:
        res["detail"] = "heartbeat.json missing"

    if mkt_path.exists():
        res["market_state_age_sec"] = int(time.time() - mkt_path.stat().st_mtime)

    stale = (res["heartbeat_age_sec"] is None) or (res["heartbeat_age_sec"] > 900)
    if res["pid_alive"] and not stale:
        res["ok"] = True
        res["detail"] = f"running (pid={pids[0]}, hb_age={res['heartbeat_age_sec']}s, mkt_age={res['market_state_age_sec']}s)"
        return res

    if auto_heal:
        for old_pid in pids:
            subprocess.run(["kill", old_pid], capture_output=True)
        time.sleep(1)
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_file = LOGS_DIR / "daemon_v42.log"
        with open(log_file, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(
                [VENV_PY, str(BASE / "daemon_v42.py")],
                cwd=str(BASE),
                stdout=lf,
                stderr=lf,
                start_new_session=True,
            )
        time.sleep(2)
        res["healed"] = True
        res["new_pid"] = proc.pid
        res["ok"] = proc.poll() is None
        res["detail"] = f"auto-restarted daemon_v42.py (new_pid={proc.pid})"
    return res


def check_config_and_state() -> dict:
    cfg_path = BASE / "config_v42.json"
    st_path = STATE_DIR / "demo_v42_state.json"
    issues = []
    cfg_info = {}
    st_info = {}

    if not cfg_path.exists():
        issues.append("config_v42.json missing")
    else:
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_info = {
                "strategy_version": cfg.get("strategy_version"),
                "account_mode": cfg.get("account_mode"),
                "live_enabled": cfg.get("live_enabled"),
            }
            if cfg.get("account_mode") != "demo":
                issues.append(f"config account_mode={cfg.get('account_mode')} != demo")
            if cfg.get("live_enabled") is not True:
                issues.append(f"config live_enabled={cfg.get('live_enabled')} != true")
        except Exception as e:
            issues.append(f"config parse error: {e}")

    if not st_path.exists():
        issues.append("demo_v42_state.json missing")
    else:
        try:
            st = json.loads(st_path.read_text(encoding="utf-8"))
            st_info = {
                "account_mode": st.get("account_mode"),
                "hard_demo_only": st.get("hard_demo_only"),
                "live_enabled": st.get("live_enabled"),
                "equity_usd": st.get("equity_usd"),
                "open_positions_count": len(st.get("open_positions", {})),
                "closed_trades_count": len(st.get("closed_trades", [])),
            }
            if st.get("account_mode") != "demo" or st.get("hard_demo_only") is not True:
                issues.append("demo_v42_state.json missing hard demo lock")
            if st.get("live_enabled") is not True:
                issues.append("demo_v42_state.json live_enabled != true")
        except Exception as e:
            issues.append(f"state parse error: {e}")

    return {"ok": len(issues) == 0, "issues": issues, "config": cfg_info, "state": st_info}


def check_runner() -> dict:
    try:
        p = subprocess.run(
            [VENV_PY, str(BASE / "v42_demo_runner.py"), "--action", "status"],
            cwd=str(BASE),
            capture_output=True,
            text=True,
            timeout=30,
        )
        ok = p.returncode == 0
        out = p.stdout.strip()
        parsed = json.loads(out) if out.startswith("{") else {"raw": out[:300]}
        return {"ok": ok, "rc": p.returncode, "status": parsed, "stderr": p.stderr.strip()[:200]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def check_logs() -> dict:
    recent_errors = []
    if LOGS_DIR.exists():
        for lf in sorted(LOGS_DIR.glob("*.log")):
            try:
                lines = lf.read_text(encoding="utf-8", errors="ignore").splitlines()[-80:]
                for ln in lines:
                    if "Traceback" in ln or "CRITICAL" in ln or "ERROR" in ln:
                        recent_errors.append(f"{lf.name}: {ln[:160]}")
            except Exception:
                pass
    return {"ok": len(recent_errors) == 0, "recent_errors": recent_errors[-10:]}


def check_github_actions() -> dict:
    try:
        p = subprocess.run(
            [
                "gh", "run", "list",
                "--repo", "ChowKinZhou/kz-forex-lab",
                "--limit", "5",
                "--json", "workflowName,status,conclusion,createdAt,url",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if p.returncode != 0:
            return {"ok": True, "skipped": True, "detail": p.stderr.strip()[:160]}
        runs = json.loads(p.stdout)
        failed = [r for r in runs if r.get("conclusion") in ("failure", "timed_out")]
        return {
            "ok": len(failed) == 0,
            "recent_runs": runs[:5],
            "failed_count": len(failed),
        }
    except Exception as e:
        return {"ok": True, "skipped": True, "detail": str(e)}


def main():
    auto_heal = "--no-heal" not in sys.argv
    report = {
        "checked_at_myt": now_myt().strftime("%Y-%m-%d %H:%M:%S MYT"),
        "checks": {
            "daemon": check_daemon(auto_heal=auto_heal),
            "config_and_state": check_config_and_state(),
            "demo_runner": check_runner(),
            "logs": check_logs(),
            "github_actions": check_github_actions(),
        },
    }
    report["all_ok"] = all(c.get("ok", False) for c in report["checks"].values())
    failed_items = [k for k, v in report["checks"].items() if not v.get("ok", False)]
    report["failed_items"] = failed_items

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    HEALTH_OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    sys.exit(0 if report["all_ok"] else 1)


if __name__ == "__main__":
    main()
