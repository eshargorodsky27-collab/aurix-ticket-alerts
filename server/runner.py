#!/usr/bin/env python3
"""Aurix always-on runner: replaces the GitHub Actions + Cloudflare-cron setup on our own server.

- Runs every feed on its own schedule (local flips every 15 min, 24/7 by default).
- Price errors run as an always-on loop that checks every 30 seconds.
- Never runs two copies of the same job; a stuck job is killed at its timeout.
- Pulls code updates from GitHub every 10 minutes without touching saved state.
- Sends a heartbeat to the Cloudflare bot every minute. While heartbeats arrive, Cloudflare stops
  starting the GitHub copies; if the server goes quiet for 20 min, GitHub takes over again and
  #bot-logs gets an alert.
- Backs up all state files once a day (keeps 14 days).
"""
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BASE = os.environ.get("AURIX_HOME", "/opt/aurix")
CODE = os.path.join(BASE, "code")   # git clone (read-only for jobs)
RUN = os.path.join(BASE, "run")     # where jobs run and keep their state
BACKUPS = os.path.join(BASE, "backups")
LOGS = os.path.join(BASE, "logs")
ET = ZoneInfo("America/New_York")
STATE_FILES = ("state", "comps_cache", "_geo")  # any .json with these in its name is state, never overwritten
LF_EVERY = int(os.environ.get("LOCALFLIPS_EVERY_MIN", "15"))
TICK = 15                      # seconds between checks for due jobs
ALWAYS_ON = {"price-errors"}   # long loops that shouldn't hold up code updates


def daytime(t):  # 8 AM - 10 PM Eastern
    return 8 <= t.hour < 22


# name, command, every N minutes, run-if(now_et) or None, timeout seconds
JOBS = [
    ("localflips", ["localflips.py"], LF_EVERY, None, 13 * 60),
    ("alerts", ["alerts.py"], 15, None, 10 * 60),
    # price errors run as a loop that checks every 30s for 30 min, then exits so new code is picked up;
    # the runner starts the next loop within 15s
    ("price-errors", ["deals.py", "--loop"], 1, None, 40 * 60),
    ("hotdeals", ["hotdeals.py"], 60, None, 15 * 60),
    ("travel", ["travel.py"], 60, None, 15 * 60),
    ("restocks", ["restocks.py"], 60, daytime, 20 * 60),
    ("clearance", ["clearance.py"], 24 * 60, lambda t: t.hour >= 8, 40 * 60),
    ("drops", ["drops.py", "all"], 48 * 60, lambda t: t.hour >= 9, 40 * 60),
    ("flip", ["tm_flip.py", "--raw"], 7 * 24 * 60 // 2, lambda t: t.weekday() in (0, 3) and t.hour >= 10, 40 * 60),
    ("recap", ["recap.py"], 7 * 24 * 60, lambda t: t.weekday() == 6 and t.hour >= 19, 10 * 60),
]


def log(*a):
    print(datetime.now(ET).strftime("%m-%d %H:%M:%S"), *a, flush=True)


def sync_code():
    """git pull, then copy code + config into RUN, leaving state files alone."""
    try:
        subprocess.run(["git", "-C", CODE, "pull", "--ff-only", "-q"], timeout=120, check=False)
    except Exception as e:
        log("[warn] git pull:", e)
        return
    for name in os.listdir(CODE):
        src = os.path.join(CODE, name)
        if not os.path.isfile(src) or not name.endswith((".py", ".json")):
            continue
        if name.endswith(".json") and any(k in name for k in STATE_FILES) and os.path.exists(os.path.join(RUN, name)):
            continue  # live state stays on the server
        shutil.copy2(src, os.path.join(RUN, name))


def backup():
    os.makedirs(BACKUPS, exist_ok=True)
    path = os.path.join(BACKUPS, datetime.now(ET).strftime("state-%Y%m%d.tgz"))
    if os.path.exists(path):
        return
    with tarfile.open(path, "w:gz") as t:
        for n in os.listdir(RUN):
            if n.endswith(".json") and any(k in n for k in STATE_FILES):
                t.add(os.path.join(RUN, n), arcname=n)
    for old in sorted(os.listdir(BACKUPS))[:-14]:
        os.remove(os.path.join(BACKUPS, old))
    log("[info] backup saved", path)


def heartbeat(status):
    sys.path.insert(0, RUN)
    try:
        from apify_util import worker_call
        worker_call("/heartbeat", {"jobs": status, "localflips_every": LF_EVERY}, timeout=15)
    except Exception as e:
        log("[warn] heartbeat:", e)


def main():
    os.makedirs(RUN, exist_ok=True)
    os.makedirs(LOGS, exist_ok=True)
    sync_code()
    last_run = json.load(open(os.path.join(RUN, "runner_state.json"))) if os.path.exists(os.path.join(RUN, "runner_state.json")) else {}
    running = {}  # name -> (Popen, started, timeout)
    status = {}
    last_sync = time.time()
    last_hb = 0
    while True:
        now = time.time()
        et = datetime.now(ET)
        # finish / kill
        for name, (p, started, limit) in list(running.items()):
            if p.poll() is not None:
                status[name] = {"ok": p.returncode == 0, "at": int(now), "secs": int(now - started)}
                log(f"[done] {name} exit={p.returncode} in {int(now - started)}s")
                del running[name]
            elif now - started > limit:
                p.kill()
                status[name] = {"ok": False, "at": int(now), "secs": int(now - started), "killed": True}
                log(f"[kill] {name} ran past {limit}s")
                del running[name]
        # start what's due
        for name, cmd, every, cond, limit in JOBS:
            if name in running or now - last_run.get(name, 0) < every * 60 - 30:
                continue
            if cond and not cond(et):
                continue
            out = open(os.path.join(LOGS, f"{name}.log"), "a")
            out.write(f"\n===== {et:%Y-%m-%d %H:%M} =====\n")
            out.flush()
            p = subprocess.Popen([sys.executable] + cmd, cwd=RUN, stdout=out, stderr=subprocess.STDOUT, env=os.environ.copy())
            running[name] = (p, now, limit)
            last_run[name] = now
            log(f"[start] {name}")
        json.dump(last_run, open(os.path.join(RUN, "runner_state.json"), "w"))
        if now - last_sync > 600 and not (set(running) - ALWAYS_ON):
            sync_code()
            last_sync = now
        if et.hour == 4:
            backup()
        if now - last_hb >= 60:
            heartbeat({**status, "_running": list(running)})
            last_hb = now
        time.sleep(TICK)


if __name__ == "__main__":
    main()
