#!/usr/bin/env python3
"""
V4.2_HIGH_WIN_DAYS Lightweight 0-Usage Local 24h Continuous Daemon.
Runs market_supervisor.py every 10 minutes aligned to :00/:10/:20/:30/:40/:50 MYT,
runs self_audit_engine.py on daily/weekly/biweekly/monthly schedules,
and strictly refuses any live order execution while live_enabled is false.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PKG_DIR / "config_v42.json"
STATE_DIR = PKG_DIR / "state"
LOGS_DIR = PKG_DIR / "logs"
PID_FILE = STATE_DIR / "daemon_v42.pid"
HEARTBEAT_FILE = STATE_DIR / "heartbeat.json"
LOG_FILE = LOGS_DIR / "daemon_v42.log"
MYT = timezone(timedelta(hours=8))

RUNNING = True


def _handle_stop(signum, _frame):
    global RUNNING
    RUNNING = False
    log(f"Received signal {signum}, shutting down gracefully.")


def log(msg: str) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(MYT).strftime("%Y-%m-%d %H:%M:%S MYT")
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")


def write_heartbeat(status: str, extra: dict | None = None) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    dt = datetime.now(MYT)
    hb = {
        "pid": os.getpid(),
        "status": status,
        "strategy_version": cfg.get("strategy_version"),
        "live_enabled": bool(cfg.get("live_enabled", False)),
        "account_mode": cfg.get("account_mode", "monitor_only"),
        "heartbeat_myt": dt.strftime("%Y-%m-%d %H:%M:%S MYT"),
    }
    if extra:
        hb.update(extra)
    PID_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")
    HEARTBEAT_FILE.write_text(json.dumps(hb, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_sub(script_name: str, extra_args: list[str] | None = None) -> int:
    cmd = [sys.executable, str(PKG_DIR / script_name)] + (extra_args or [])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        if out:
            log(f"{script_name}: {out}")
        if err:
            log(f"{script_name} STDERR: {err[:400]}")
        return res.returncode
    except Exception as exc:
        log(f"{script_name} EXCEPTION: {exc}")
        return 1


def next_10m_boundary(dt: datetime) -> datetime:
    """Next :00/:10/:20/:30/:40/:50 MYT boundary + 5s (wall-clock target)."""
    next_min = ((dt.minute // 10) + 1) * 10
    return dt.replace(minute=0, second=5, microsecond=0) + timedelta(minutes=next_min)


def seconds_until_next_10m(dt: datetime) -> float:
    return max(5.0, (next_10m_boundary(dt) - dt).total_seconds())


def wait_until_wallclock(target: datetime, on_tick=None, tick_every_s: float = 60.0) -> None:
    """Wait until wall-clock MYT time >= target.

    ROOT-CAUSE FIX (2026-12-25): the previous loop accumulated the *requested* sleep
    durations (`slept += step`). This box is periodically paused/forked by the host
    (kernel log: "crng reseeded due to virtual machine fork"); while paused, neither
    time.sleep() nor the monotonic clock advances, but the wall clock jumps forward on
    resume. Counting requested seconds therefore made the daemon wake late by the total
    paused duration (e.g. 10:30:08 -> next run 10:51:36, missing 10:40 and 10:50).
    Re-checking datetime.now() on every short slice makes the daemon fire within ~2s of
    the boundary after any pause, and also tolerates clock steps.
    """
    last_tick = time.time()
    while RUNNING:
        now = datetime.now(MYT)
        remaining = (target - now).total_seconds()
        if remaining <= 0:
            return
        time.sleep(min(2.0, remaining))
        if on_tick is not None and time.time() - last_tick >= tick_every_s:
            last_tick = time.time()
            try:
                on_tick()
            except Exception as exc:  # never let a heartbeat write kill the daemon
                log(f"heartbeat tick error: {exc}")


LOCK_FILE = STATE_DIR / "daemon_v42.lock"
_LOCK_FH = None


def acquire_single_instance_lock() -> bool:
    """flock-based guard so only one daemon_v42.py can run (released automatically on exit)."""
    global _LOCK_FH
    import fcntl
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _LOCK_FH = open(LOCK_FILE, "a+")
    try:
        fcntl.flock(_LOCK_FH.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    _LOCK_FH.seek(0)
    _LOCK_FH.truncate()
    _LOCK_FH.write(f"{os.getpid()}\n")
    _LOCK_FH.flush()
    return True


def main() -> None:
    if not acquire_single_instance_lock():
        log(f"another daemon_v42.py instance holds {LOCK_FILE.name}; pid={os.getpid()} exiting to avoid duplicates.")
        sys.exit(0)
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    acct_mode = str(cfg.get("account_mode", "monitor_only")).strip().lower()
    if acct_mode == "real":
        log("HARD SAFETY GUARD: account_mode=='real' is STRICTLY FORBIDDEN in daemon_v42; exiting.")
        sys.exit(2)
    if cfg.get("live_enabled", False) and acct_mode != "demo":
        log(f"SAFETY GUARD: live_enabled=true is only permitted when account_mode=='demo' (got {acct_mode!r}); exiting.")
        sys.exit(2)
    log(f"daemon_v42 started | pid={os.getpid()} | version={cfg['strategy_version']} | mode={acct_mode} | live_enabled={bool(cfg.get('live_enabled', False))}")
    write_heartbeat("starting")
    rc = run_sub("market_supervisor.py")
    write_heartbeat("running", {"last_market_rc": rc})
    ran_daily_date = ""
    ran_weekly_iso = ""
    ran_biweekly_iso = ""
    ran_monthly_ym = ""
    last_extra: dict = {"last_market_rc": rc}
    while RUNNING:
        target = next_10m_boundary(datetime.now(MYT))
        wait_until_wallclock(
            target,
            on_tick=lambda: write_heartbeat("running", {**last_extra, "waiting_for_myt": target.strftime("%Y-%m-%d %H:%M:%S MYT")}),
        )
        if not RUNNING:
            break
        now = datetime.now(MYT)
        late_s = (now - target).total_seconds()
        if late_s > 90:
            log(f"cycle late by {late_s:.0f}s vs boundary {target.strftime('%H:%M:%S')} (running catch-up cycle now)")
        rc = run_sub("market_supervisor.py")
        extra = {"last_market_rc": rc}
        day_str = now.strftime("%Y-%m-%d")
        iso_year, iso_week, iso_wd = now.isocalendar()
        iso_key = f"{iso_year}-W{iso_week:02d}"
        ym_key = now.strftime("%Y-%m")
        if now.hour == 6 and now.minute >= 5 and ran_daily_date != day_str:
            extra["last_daily_rc"] = run_sub("self_audit_engine.py", ["--mode", "daily"])
            ran_daily_date = day_str
        if iso_wd == 7 and now.hour == 8 and now.minute >= 30 and ran_weekly_iso != iso_key:
            extra["last_weekly_rc"] = run_sub("self_audit_engine.py", ["--mode", "weekly"])
            ran_weekly_iso = iso_key
        if iso_wd == 7 and (iso_week % 2 == 0) and now.hour == 8 and now.minute >= 35 and ran_biweekly_iso != iso_key:
            extra["last_biweekly_rc"] = run_sub("self_audit_engine.py", ["--mode", "biweekly"])
            ran_biweekly_iso = iso_key
        if now.day == 1 and now.hour == 8 and now.minute >= 40 and ran_monthly_ym != ym_key:
            extra["last_monthly_rc"] = run_sub("self_audit_engine.py", ["--mode", "monthly"])
            ran_monthly_ym = ym_key
        write_heartbeat("running", extra)
        last_extra = dict(extra)
    write_heartbeat("stopped")
    log("daemon_v42 stopped cleanly.")


if __name__ == "__main__":
    main()
