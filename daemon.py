#!/usr/bin/env python3
"""24/7 low-latency runner (zero AI usage). Runs a scanner pass right after every M5 bar close (+DELAY s) instead of
waiting for GitHub's 5-15 min cron jitter; sleeps in between. Optionally pushes state to the GitHub repo every
PUSH_MIN minutes so Actions / you can see the paper book.

  nohup python daemon.py > daemon.log 2>&1 &          # on the box or any tiny VPS
  python daemon.py --once                             # single pass (smoke test)

Per-second monitoring needs a streaming broker feed (e.g. a broker websocket); the free Yahoo feed only updates
5m bars with ~1-2 min delay, so the daemon defaults to a 5-minute bar-close cadence with a 60 s heartbeat."""
import argparse, os, subprocess, sys, time, traceback
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import scanner


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--once", action="store_true")
    ap.add_argument("--delay", type=int, default=int(os.environ.get("DELAY", "75")))
    ap.add_argument("--push-min", type=int, default=int(os.environ.get("PUSH_MIN", "0")))
    a = ap.parse_args()
    last_push = 0
    while True:
        try:
            scanner.main([])
        except Exception:
            traceback.print_exc()
        if a.once:
            return
        if a.push_min and time.time() - last_push > a.push_min * 60:
            subprocess.run("git add state && git commit -qm 'daemon: paper book' && git push -q", shell=True, cwd=HERE)
            last_push = time.time()
        now = time.time(); nxt = (now // 300 + 1) * 300 + a.delay
        while time.time() < nxt:
            time.sleep(min(60, max(1, nxt - time.time())))


if __name__ == "__main__":
    main()
